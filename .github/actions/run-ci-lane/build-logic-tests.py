#!/usr/bin/env python3
"""Test current build logic using an authenticated original standalone toolkit."""

import argparse
import contextlib
import os
from pathlib import Path
import re
import importlib.util
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ci.products.inventory import load_canonical_json_bytes, read_regular_file_bytes, require_exact_keys
from ci.products.tooling import verified_tooling_capture


_INIT = """def jar = System.getProperty('codexAgent.verifiedTestTooling')
gradle.projectsEvaluated {
    gradle.rootProject.allprojects { project ->
        project.tasks.withType(org.gradle.api.tasks.testing.Test).configureEach { test ->
            test.systemProperty('codexAgent.releaseToolingJar', jar)
            test.classpath = test.classpath + project.files(jar)
            // Test workers keep Gradle's 512m default heap; only the fork count is bounded here.
            test.maxParallelForks = Math.min(test.maxParallelForks, 2)
        }
    }
}
"""
_PATHS = {"evidence", "publicKey", "javaExecutable", "keyring", "keysDirectory"}
# Bounded memory for the outer build. The savings come from at most two workers (two test forks) and
# from no root daemon staying resident (step 6 runs --no-daemon). The daemon heap is 768m (Gradle's
# default is 512m) because Kotlin compilation runs in the separate 2 GiB Kotlin daemon shared with fixtures.
_GRADLE_JVM_ARGS = "-Dorg.gradle.jvmargs=-Xmx768m -XX:MaxMetaspaceSize=512m -Dfile.encoding=UTF-8"
_MAX_WORKERS = "--max-workers=2"
_MONITOR_INTERVAL_SECONDS = 60
_OOM = re.compile(r"out of memory|oom-kill|oom_reaper|invoked oom-killer|killed process", re.IGNORECASE)


def _capture(argv, timeout=20) -> str:
    # Popen directly so the sampler never shares the runner's patched or blocking launch path.
    try:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, text=True)
    except OSError as error:
        return f"<{argv[0]} unavailable: {error}>"
    try:
        return process.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return f"<{argv[0]} timed out>"


class _MemoryMonitor:
    """Print host memory, the largest processes and new kernel OOM lines into the job log."""

    def __init__(self, interval=_MONITOR_INTERVAL_SECONDS, emit=None):
        self._interval = interval
        self._emit = emit or (lambda text: print(text, file=sys.stderr, flush=True))
        self._stop = threading.Event()
        self._seen = set()
        self._thread = threading.Thread(target=self._loop, name="build-logic-memory-monitor", daemon=True)

    def sample(self, label: str) -> None:
        # Plain prefixed lines, not a log group: Gradle output interleaves from the other process.
        lines = [f"{label} {time.strftime('%H:%M:%S')}", *_capture(["free", "-m"]).splitlines()]
        try:
            lines.extend("pressure " + line for line in Path("/proc/pressure/memory").read_text().splitlines())
        except OSError:
            pass
        # Largest resident processes (RSS KiB) by executable name only: full command lines could
        # carry -P/-D values into the job log.
        lines.extend(line[:200] for line in
                     _capture(["ps", "-eo", "pid,rss,etimes,comm", "--sort=-rss"]).splitlines()[:9])
        oom = [line for line in _capture(["sudo", "-n", "dmesg", "-T"]).splitlines()
               if _OOM.search(line) and line not in self._seen]
        self._seen.update(oom)
        lines.append(f"kernel OOM lines: {len(oom) or 'none'} new")
        lines.extend(oom)
        self._emit("\n".join("[memory-monitor] " + line for line in lines))

    def _safe_sample(self, label: str) -> None:
        try:
            self.sample(label)
        except Exception as error:  # Diagnostics must never change the build outcome.
            self._emit(f"[memory-monitor] {label} sample failed: {error!r}")

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            self._safe_sample("periodic")

    def __enter__(self):
        self._safe_sample("start")
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=self._interval + 30)
        self._safe_sample("end")
        return False


# Maven Central and the plugin portal throttle hosted runners (S44: HTTP 429 for kotlin-test-junit in both
# suites). A test run that failed only on such a refused fetch is repeated: it publishes nothing but test
# results, so a repeat changes no output. Test failures and verification refusals are never retried, and no
# retry starts once the suite has used most of its 25-minute step budget (a healthy run takes 10-12 minutes).
_RESOLUTION_DELAYS_SECONDS = (30, 90, 180)
_RESOLUTION_RETRY_DEADLINE_SECONDS = 10 * 60
_OUTPUT_TAIL_BYTES = 1024 * 1024
_GRADLE_RETRY_SPEC = importlib.util.spec_from_file_location(
    "codex_gradle_retry", Path(__file__).resolve().with_name("gradle_retry.py"))
_GRADLE_RETRY = importlib.util.module_from_spec(_GRADLE_RETRY_SPEC)
_GRADLE_RETRY_SPEC.loader.exec_module(_GRADLE_RETRY)
# Both build-logic suites pin every dependency by sha256; strict mode is explicit so a Central refusal may
# switch to its mirror. Runtime build logic keeps its own gradle/verification-metadata.xml. The standalone
# gradle/build-logic pins are a test-suite input (ci/products/selection.py classifies src/test/ as static
# tests): they are installed only around this script's Gradle runs, so composite and tooling builds of
# gradle/build-logic are unchanged.
_STRICT = _GRADLE_RETRY.STRICT
_BUILD_LOGIC_PINS = "gradle/build-logic/src/test/dependency-verification/verification-metadata.xml"
_BUILD_LOGIC_VERIFICATION = "gradle/build-logic/gradle/verification-metadata.xml"


@contextlib.contextmanager
def _build_logic_verification(repository: Path):
    """Install the pinned gradle/build-logic verification metadata for the duration of one suite run."""
    pins = read_regular_file_bytes(repository / _BUILD_LOGIC_PINS, max_bytes=4 * 1024**2,
                                   reject_symlink_parents=True)
    target = repository / _BUILD_LOGIC_VERIFICATION
    if target.exists() or target.is_symlink():
        raise ValueError("gradle/build-logic verification metadata must not exist outside a suite run")
    created = not target.parent.exists()
    target.parent.mkdir(exist_ok=True)
    try:
        with target.open("xb") as handle:
            handle.write(pins)
        yield
    finally:
        target.unlink(missing_ok=True)
        if created:
            target.parent.rmdir()


# S72 (job 145960940745): Gradle keys cached metadata by repository URL. A strictly verified fetch reads
# Maven Central through its mirror (9.5.8), so the root plugin provisioning and the suite prefetch cache
# entries under the mirror, and the suite's offline TestKit fixtures, which declare Maven Central, found
# "No cached version ... available for offline mode". For one suite run, an offline-only init script in the
# fixtures' Gradle user home also consults the mirror wherever Maven Central is declared. It runs only in
# offline builds, so it never fetches and changes nothing online; strict pins still check every file.
_OFFLINE_MIRROR_VIEW_NAME = "codex-agent-maven-central-mirror-offline.init.gradle"
_OFFLINE_MIRROR_VIEW = f"""// Written by build-logic-tests.py for one suite run; offline builds only.
if (!gradle.startParameter.offline) {{
    return
}}
def central = 'https://{_GRADLE_RETRY.CENTRAL_HOST}/maven2'
def mirror = new URI('https://{_GRADLE_RETRY.MIRROR_HOST}/maven2/')
def view = {{ handler ->
    handler.withType(org.gradle.api.artifacts.repositories.MavenArtifactRepository).whenObjectAdded {{ repository ->
        if (repository.url.toString().replaceAll('/+$', '') == central) {{
            handler.maven {{ url = mirror }}
        }}
    }}
}}
beforeSettings {{ settings ->
    view(settings.buildscript.repositories)
    view(settings.pluginManagement.repositories)
    view(settings.dependencyResolutionManagement.repositories)
}}
allprojects {{ project ->
    view(project.buildscript.repositories)
    view(project.repositories)
}}
"""


def _gradle_user_home() -> Path:
    # The fixtures' own rule (ContractIsolationFixtureTest, SdkVerificationTaskGraphTest).
    configured = os.environ.get("GRADLE_USER_HOME")
    return Path(configured) if configured else Path.home() / ".gradle"


@contextlib.contextmanager
def _offline_mirror_view():
    """Let the suite's offline fixtures read cache entries that a mirrored fetch stored, for one run."""
    directory = _gradle_user_home() / "init.d"
    target = directory / _OFFLINE_MIRROR_VIEW_NAME
    if target.exists() or target.is_symlink():
        raise ValueError("The offline Maven Central mirror view must not exist outside a suite run")
    created = not directory.exists()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("x", encoding="utf-8") as handle:
            handle.write(_OFFLINE_MIRROR_VIEW)
        yield
    finally:
        target.unlink(missing_ok=True)
        if created and not any(directory.iterdir()):
            directory.rmdir()


def _transient_resolution_failure(text: str) -> bool:
    # One classifier for every CI Gradle retry (gradle_retry.py): refused (429/5xx) or lost (timeout, reset,
    # unknown host) fetches only; test failures and verification refusals never.
    return _GRADLE_RETRY.transient_failure(text)


def _run_once(command: list[str], cwd: Path) -> tuple[int, str]:
    """Run Gradle, streaming its output live and keeping a bounded tail to classify a failure."""
    tail = bytearray()
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL) as process:
        for line in process.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            tail += line
            del tail[:-_OUTPUT_TAIL_BYTES]
        return process.wait(), tail.decode("utf-8", "replace")


def _run_with_resolution_retry(command: list[str], cwd: Path, *, sleep=time.sleep, clock=time.monotonic,
                               delays=_RESOLUTION_DELAYS_SECONDS,
                               deadline=_RESOLUTION_RETRY_DEADLINE_SECONDS) -> int:
    # The shared CI retry (gradle_retry.py): only refused or lost fetches repeat. A strictly verified suite
    # reads Maven Central through its mirror from the first attempt and switches host only when the one it
    # read refused (9.5.8); every artifact and metadata file stays pinned by sha256 (S61: Central refused
    # this runner the kotlin-test-junit POM for over 20 minutes).
    return _GRADLE_RETRY.run(command, runner=lambda current: _run_once(current, cwd), sleep=sleep, clock=clock,
                             delays=delays, deadline=deadline)


def _runtime_command(repository: Path) -> list[str]:
    # Same memory bounds as the Contract suite, so Gradle reuses its bounded daemon (D16).
    return [str(repository / "gradlew"), "-p", "runtime/build-logic", "test", _STRICT,
            "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--no-build-cache",
            "-PcodexAgent.hostedRuntimeBuildLogicSuite=true"]


# S49: an exact-key miss on the main dependency cache (any *.gradle.kts change) sends every fetch to Maven
# Central, which then refused (429) for longer than the test step's bounded retries. A separate unbounded
# step therefore resolves both suites' dependencies first: testClasses resolves the compile and Kotlin
# compiler classpaths exactly as the test task does, and this init script adds each runtime and test
# runtime classpath (pluginUnderTestMetadata reads the former). Nothing is tested and no tooling jar is
# used; verification and locking still apply.
# S60 (job 144823254438): Central refused kotlin-test-junit for longer than the prefetch's former 8-minute
# per-suite window. The prefetch now uses the shared CI backoff over one 25-minute deadline that both suites
# share, so setup, both prefetches, a healthy test step and compiles still fit the 55-minute job.
_PREFETCH_DELAYS_SECONDS = _GRADLE_RETRY.DELAYS_SECONDS
_PREFETCH_RETRY_DEADLINE_SECONDS = 25 * 60
_PREFETCH_INIT = """gradle.projectsEvaluated {
    gradle.rootProject.allprojects { project ->
        project.configurations.matching { it.canBeResolved && it.name in ['runtimeClasspath', 'testRuntimeClasspath'] }.each { configuration ->
            configuration.incoming.artifactView { lenient(false) }.files.files
        }
    }
}
"""


def prefetch(*, repository_root: Path, sleep=time.sleep, clock=time.monotonic) -> int:
    """Resolve both build-logic suites' dependencies into the local Gradle cache, retrying refusals."""
    repository = Path(repository_root).resolve(strict=True)
    with _build_logic_verification(repository), \
            tempfile.TemporaryDirectory(prefix="build-logic-prefetch-") as temporary:
        init = Path(temporary) / "prefetch-test-runtime.init.gradle"
        init.write_text(_PREFETCH_INIT, encoding="utf-8")
        common = [_STRICT, "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--no-daemon",
                  "--no-configuration-cache", "--no-build-cache", "--init-script", str(init), "--stacktrace"]
        gradlew = str(repository / "gradlew")
        started = clock()
        for command in ([gradlew, "-p", "gradle/build-logic", "testClasses", "-x", "releaseToolingJar", *common],
                        [gradlew, "-p", "runtime/build-logic", "testClasses",
                         "-PcodexAgent.hostedRuntimeBuildLogicSuite=true", *common]):
            code = _run_with_resolution_retry(command, repository, sleep=sleep, clock=clock,
                                              delays=_PREFETCH_DELAYS_SECONDS,
                                              deadline=_PREFETCH_RETRY_DEADLINE_SECONDS - (clock() - started))
            if code != 0:
                return code
    return 0


def run(*, repository_root: Path, tooling_policy: Path, policy_revision: str, tests=()) -> int:
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", policy_revision) is None:
        raise ValueError("An exact tooling policy revision is required")
    if any(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", name) is None
           for name in tests):
        raise ValueError("Test selectors must be exact class names")
    if tests and os.environ.get("GITHUB_ACTIONS") == "true":
        raise ValueError("Focused test selectors are local-only")
    repository = Path(repository_root).resolve(strict=True)
    policy = load_canonical_json_bytes(read_regular_file_bytes(tooling_policy, max_bytes=65536,
                                                               reject_symlink_parents=True))
    require_exact_keys(policy, _PATHS | {"requiredTrustDomain"}, "build-logic tooling policy")
    if policy["requiredTrustDomain"] != "release":
        raise ValueError("Build-logic tests require release tooling")
    for name in _PATHS:
        if type(policy[name]) is not str or not Path(policy[name]).is_absolute():
            raise ValueError(f"Tooling policy {name} must be an absolute path")

    failure = None
    with verified_tooling_capture(Path(policy["evidence"]), repository, Path(policy["publicKey"]),
            required_trust_domain="release", keyring=Path(policy["keyring"]),
            keys_directory=Path(policy["keysDirectory"]), policy_revision=policy_revision,
            use="full") as jar:
        with _build_logic_verification(repository), _offline_mirror_view(), \
                tempfile.TemporaryDirectory(prefix="build-logic-tests-") as temporary:
            init = Path(temporary) / "verified-tooling.init.gradle"
            init.write_text(_INIT, encoding="utf-8")
            command = [str(repository / "gradlew"), "-p", "gradle/build-logic", "test", _STRICT,
                "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--configuration-cache",
                "--configuration-cache-problems=fail", "--no-build-cache",
                "-x", "releaseToolingJar", "--init-script", str(init),
                f"-DcodexAgent.verifiedTestTooling={jar}"]
            for selector in tests:
                command.extend(("--tests", selector))
            commands = [command]
            if not tests:
                # 9.5.1: the Runtime build logic (phase source-suite verifiers, evidence
                # executors) is tested on every full run. It needs no tooling jar.
                commands.append(_runtime_command(repository))
            exits = []
            try:
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    with _MemoryMonitor():
                        for selected in commands:
                            exits.append(_run_with_resolution_retry(selected, repository))
                else:
                    for selected in commands:
                        exits.append(_run_with_resolution_retry(selected, repository))
            except BaseException as error:
                # Exit the owning capture normally so its lifetime checks also run
                # after launch failures or interruption; then preserve the error.
                failure = error
    if failure is not None:
        raise failure
    return next((code for code in exits if code != 0), 0)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--prefetch-dependencies", action="store_true")
    parser.add_argument("--tooling-policy", type=Path)
    parser.add_argument("--policy-revision")
    parser.add_argument("--tests", action="append", default=[])
    args = parser.parse_args(argv)
    if args.prefetch_dependencies:
        if args.tooling_policy is not None or args.policy_revision is not None or args.tests:
            parser.error("--prefetch-dependencies takes only --repository-root")
        return prefetch(repository_root=args.repository_root)
    if args.tooling_policy is None or args.policy_revision is None:
        parser.error("--tooling-policy and --policy-revision are required")
    return run(repository_root=args.repository_root, tooling_policy=args.tooling_policy,
               policy_revision=args.policy_revision, tests=args.tests)


if __name__ == "__main__":
    raise SystemExit(main())
