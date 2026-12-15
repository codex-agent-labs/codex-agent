#!/usr/bin/env python3
"""Test current build logic using an authenticated original standalone toolkit."""

import argparse
import contextlib
import hashlib
import os
from pathlib import Path
import re
import shutil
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


# Both suites' fixture tests also run Gradle on the real checkout (SdkVerificationTaskGraphTest, IosSdkValidationGraphTest,
# SdkPlatformMetadataDispatchTest, ...), whose settings include the suite's own build (gradle/build-logic, and
# runtime/build-logic through runtime/). Those nested builds keep their own task history and compiled the suite's main
# classes into gradle/build-logic/build while its test JVMs were loading from there: locally every class file and
# build-logic.jar were rewritten mid-run, and 41 then 66 tests failed with NoClassDefFoundError on the second and third
# runs. Each suite therefore compiles into and loads from a directory outside the checkout that no nested build
# writes, the same one for the prefetch and the test step; test results stay where the diagnostics upload reads them.
# Its task history moves out too (--project-cache-dir): the included build's history in gradle/build-logic/.gradle is
# shared with those nested builds, and a nested build that found the suite's private outputs recorded there deleted
# them as the previous outputs of a moved task (local proof, 2026-12-10: every main class gone as tests started).
_SUITES = {"gradle/build-logic": "gradle-build-logic", "runtime/build-logic": "runtime-build-logic"}
# S90 (job 150194343771): six tests failed on Maven Central 429s. Their nested builds reached the network: online
# ones declared Maven Central (the Contract fixture's dependency provisioning, the native wrapper dry runs), and offline
# ones read caches only those online builds would have filled (the imported Java parity build in the suite's Gradle
# user home, the SDK dispatch dry runs in TestKit's shared default directory). Rule for both suites: every nested
# build runs --offline, and one that needs repository modules reads the suite's Gradle user home, which the
# workflow's strict, mirror-first root prefetch (root-dependency-prefetch.sh) and this script's prefetch fill. Every
# test JVM carries this mark in its environment, which the nested builds it starts inherit; during a suite run a
# guard in both Gradle user homes they can get (the suite's, and the suite's TestKit directory) fails a marked build
# that is online, so a new online nested build fails on every run instead of on the day Central refuses it.
_NESTED_BUILD_MARK = "CODEX_AGENT_BUILD_LOGIC_SUITE_TEST"


def _suite_build_directory(repository: Path, suite: str) -> Path:
    key = hashlib.sha256(str(repository).encode("utf-8")).hexdigest()[:16]
    # Canonical: Gradle deleted outputs under macOS's /var -> /private/var link as stale on every start.
    return Path(tempfile.gettempdir()).resolve() / "codex-agent-build-logic-suites" / key / _SUITES[suite]


def _suite_project_cache_directory(repository: Path, suite: str) -> Path:
    build = _suite_build_directory(repository, suite)
    return build.with_name(build.name + "-project-cache")


def _suite_test_kit_directory(repository: Path, suite: str) -> Path:
    # The suite's own TestKit directory (org.gradle.testkit.dir): the Gradle user home of every nested build that
    # names none, instead of TestKit's shared default under the temporary directory.
    build = _suite_build_directory(repository, suite)
    return build.with_name(build.name + "-test-kit")


def _groovy_string(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _suite_build_init(directory: Path, test_kit: Path) -> str:
    return f"""// Written by build-logic-tests.py: the suite's classes live where no nested build of the checkout writes.
def suiteBuild = new File({_groovy_string(str(directory))})
def suiteTestKit = {_groovy_string(str(test_kit))}
if (gradle.parent == null) {{
    gradle.beforeProject {{ project ->
        if (project == project.rootProject) {{
            def standard = project.layout.buildDirectory.get().asFile
            project.layout.buildDirectory.set(suiteBuild)
            project.tasks.withType(org.gradle.api.tasks.testing.Test).configureEach {{ test ->
                test.reports.junitXml.outputLocation.set(new File(standard, 'test-results/' + test.name))
                test.reports.html.outputLocation.set(new File(standard, 'reports/tests/' + test.name))
                // S90: the suite's own TestKit directory, and the mark that nested builds started from a test JVM
                // inherit (the suite's offline guard reads it).
                test.systemProperty('org.gradle.testkit.dir', suiteTestKit)
                test.environment('{_NESTED_BUILD_MARK}', 'true')
            }}
        }}
    }}
}}
"""


@contextlib.contextmanager
def _suite_isolation(repository: Path):
    """Per suite, the Gradle arguments that keep its outputs and task history private, for one runner invocation."""
    with tempfile.TemporaryDirectory(prefix="build-logic-suite-builds-") as temporary:
        arguments = {}
        for suite, name in _SUITES.items():
            directory = _suite_build_directory(repository, suite)
            cache = _suite_project_cache_directory(repository, suite)
            test_kit = _suite_test_kit_directory(repository, suite)
            for owned in (directory, cache, test_kit):
                owned.mkdir(parents=True, exist_ok=True)
            init = Path(temporary) / f"{name}-build-directory.init.gradle"
            init.write_text(_suite_build_init(directory, test_kit), encoding="utf-8")
            arguments[suite] = ["--init-script", str(init), "--project-cache-dir", str(cache)]
        yield arguments


# S85 attempt 3 (job 148803956786): the gradle/build-logic suite went silent 11 minutes in and stayed silent until
# the 25-minute step bound, with nothing in the log to say which test or process waited. Both suites therefore print
# every test's start and result, and a watchdog prints what is running whenever the suite falls silent.
_TEST_EVENTS_INIT = """// Written by build-logic-tests.py for one suite run: every test's start and result in the job log.
gradle.projectsEvaluated {
    gradle.rootProject.allprojects { project ->
        project.tasks.withType(org.gradle.api.tasks.testing.Test).configureEach { test ->
            test.testLogging {
                events 'started', 'passed', 'skipped', 'failed'
                exceptionFormat 'full'
            }
        }
    }
}
"""
# The longest healthy test (ContractIsolationFixtureTest's copied Contract build, 6.5 minutes on a laptop) prints
# nothing while it runs, so only a longer silence is reported. The lead report lands before the 25-minute bound.
_STALL_SECONDS = 8 * 60
_STALL_REPEAT_SECONDS = 5 * 60
_STALL_REPORTS = 3
_LEAD_SECONDS = 21 * 60
_STALL_LINES = 2500
_THREAD_LINES_PER_JVM = 400
_THREAD_BLOCK_LINES = 50
_TEST_EVENT = re.compile(r"^(?P<test>\S.* > .+) (?P<event>STARTED|PASSED|FAILED|SKIPPED)$")
# A thread worth reading: it runs a build, a test or a fork, or waits on a child, a socket, a lock or a monitor.
_LIVE_THREAD_NAMES = ("main", "Test worker", "Daemon worker", "Execution worker", "RMI TCP Connection")
_WAIT_MARKERS = ("Process.waitFor", "ProcessImpl.waitFor", "ProcessHandleImpl", "socketRead", "NioSocketImpl", "SocketDispatcher",
                 "sun.nio.ch.Net.poll", "Net.connect", "FileChannelImpl.lock", "FileLockTable", "HttpClient",
                 "URLConnection", "DependencyDownloader", "testkit", "tooling", "java.lang.Thread.State: BLOCKED")
_JDK_FRAMES = ("java.", "javax.", "jdk.", "sun.", "com.sun.", "kotlin.", "kotlinx.")
# JVMs that can outlive the Gradle client that started them (a daemon reused by the second suite): followed even when
# they are no longer in the client's process tree. Any other JVM on the host is not the build's.
_BUILD_JVM_MARKERS = ("GradleDaemon", "KotlinCompileDaemon", "GradleWorkerMain", "GradleWrapperMain")


def _jcmd() -> str | None:
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidate = Path(java_home) / "bin" / ("jcmd.exe" if os.name == "nt" else "jcmd")
        if candidate.is_file():
            return str(candidate)
    return shutil.which("jcmd")


def _sanitized(arguments: str, limit: int = 600) -> str:
    """A command line without -D/-P values or classpaths: enough to tell which JVM or tool it is."""
    words, out, skip = arguments.split(), [], False
    for word in words:
        if skip:
            out.append(f"<{word.count(os.pathsep) + 1} entries>")
            skip = False
        elif word in ("-cp", "-classpath", "--class-path"):
            out.append(word)
            skip = True
        elif re.match(r"-[DP][^=]+=", word):
            out.append(word.split("=", 1)[0] + "=…")
        else:
            out.append(word)
    text = " ".join(out)
    return text if len(text) <= limit else text[:limit] + "…"


def _thread_excerpt(dump: str, budget: int) -> list[str]:
    """The threads of one JVM that say what it waits on, most telling first, within budget lines."""
    blocks = [block for block in dump.split("\n\n") if block.lstrip().startswith('"')]

    def rank(block: str) -> int | None:
        name = block.lstrip()[1:].split('"', 1)[0]
        frames = [line.strip()[3:] for line in block.splitlines() if line.strip().startswith("at ")]
        if any(name == live or name.startswith(live) for live in _LIVE_THREAD_NAMES):
            return 0
        if any(marker in block for marker in _WAIT_MARKERS):
            return 1
        if any(not frame.startswith(_JDK_FRAMES) and not frame.startswith("org.gradle.internal.") for frame in frames):
            return 2
        return None

    ranked = sorted((r, i, b) for i, b in enumerate(blocks) if (r := rank(b)) is not None)
    lines = []
    for _, _, block in ranked:
        if len(lines) >= budget:
            break
        lines.extend(block.strip("\n").splitlines()[:_THREAD_BLOCK_LINES][:budget - len(lines)])
        lines.append("")
    return lines


class _StallWatchdog:
    """Report what the suite waits on when it falls silent: diagnostics only, never a change of outcome.

    It reads Gradle's output lines (each test's start and result), and on a silence of _STALL_SECONDS, and once
    _LEAD_SECONDS after it started, prints the tests still running, the build's process tree with wait channels,
    their TCP connections and an excerpt of every JVM's thread dump.
    """

    def __init__(self, stall=_STALL_SECONDS, repeat=_STALL_REPEAT_SECONDS, reports=_STALL_REPORTS,
                 lead=_LEAD_SECONDS, emit=None, clock=time.monotonic, poll=15):
        self._stall, self._repeat, self._reports, self._lead = stall, repeat, reports, lead
        self._emit = emit or (lambda text: print(text, file=sys.stderr, flush=True))
        self._clock, self._poll = clock, poll
        self._lock = threading.Lock()
        self._running: dict[str, float] = {}
        self._roots: list[int] = []
        self._start = self._last = clock()
        self._reported_at = None
        self._made = 0
        self._lead_done = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="build-logic-stall-watchdog", daemon=True)

    def started(self, pid: int) -> None:
        with self._lock:
            self._roots.append(pid)
            self._last = self._clock()

    def line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", "replace").rstrip()
        with self._lock:
            now = self._last = self._clock()
            event = _TEST_EVENT.match(text)
            if event and event["event"] == "STARTED":
                self._running[event["test"]] = now
            elif event:
                self._running.pop(event["test"], None)

    def due(self) -> str | None:
        """Why a report is due now, if one is."""
        with self._lock:
            now = self._clock()
            silent = now - self._last
            if self._made < self._reports and silent >= self._stall and (
                    self._reported_at is None or now - self._reported_at >= self._repeat):
                return f"no build output for {int(silent)} s"
            if not self._lead_done and now - self._start >= self._lead:
                self._lead_done = True
                if self._reported_at is None or now - self._reported_at >= 3 * 60:
                    return f"the suite is still running {int(now - self._start)} s after it started"
        return None

    def report(self, reason: str) -> None:
        with self._lock:
            now = self._clock()
            self._reported_at = now
            self._made += 1
            running = sorted(self._running.items(), key=lambda item: item[1])
            roots = list(self._roots)
        lines = [f"{reason}; tests started without a result:"]
        lines += [f"  {test} (running {int(now - since)} s)" for test, since in running] or ["  none"]
        jvms = self._jvms()
        lines += ["process tree (pid ppid elapsed rss-KiB state wait-channel command):"]
        tree = self._tree(roots, {pid for pid, name in jvms.items() if any(m in name for m in _BUILD_JVM_MARKERS)})
        lines += ["  | " + row for row in tree] or ["  | <ps unavailable>"]
        pids = {row.split()[0] for row in tree if row.split()}
        jvms = {pid: name for pid, name in jvms.items() if pid in pids}
        if shutil.which("ss"):
            sockets = [row for row in _capture(["ss", "-tnpH"]).splitlines()
                       if any(f"pid={pid}," in row for pid in pids)]
            lines += ["TCP connections of those processes:"] + (["  | " + row[:300] for row in sockets[:60]]
                                                             or ["  | none"])
        jcmd = _jcmd()
        for pid, name in jvms.items():
            if len(lines) >= _STALL_LINES:
                lines.append(f"(thread dumps cut at {_STALL_LINES} lines)")
                break
            lines.append(f"=== thread dump excerpt of JVM {pid}: {_sanitized(name, 300)}")
            dump = _capture([jcmd, pid, "Thread.print", "-l"], timeout=60) if jcmd else "<jcmd unavailable>"
            budget = min(_THREAD_LINES_PER_JVM, _STALL_LINES - len(lines))
            lines += ["  | " + row for row in (_thread_excerpt(dump, budget) or dump.splitlines()[:5])]
        self._emit("\n".join("[stall-watchdog] " + row for row in lines))

    def _jvms(self) -> dict[str, str]:
        jcmd = _jcmd()
        if jcmd is None:
            return {}
        found = {}
        for row in _capture([jcmd, "-l"]).splitlines():
            pid, _, name = row.strip().partition(" ")
            if pid.isdigit() and int(pid) != os.getpid() and "JCmd" not in name and "jdk.jcmd" not in name:
                found[pid] = name
        return found

    def _tree(self, roots: list[int], jvms: set[str]) -> list[str]:
        wchan = "wchan:32" if sys.platform.startswith("linux") else "wchan"
        rows = {}
        children: dict[str, list[str]] = {}
        for row in _capture(["ps", "-A", "-ww", "-o", f"pid=,ppid=,etime=,rss=,stat=,{wchan},args="]).splitlines():
            fields = row.split(None, 6)
            if len(fields) == 7 and fields[0].isdigit():
                rows[fields[0]] = fields
                children.setdefault(fields[1], []).append(fields[0])
        selected, queue = [], [str(pid) for pid in roots] + sorted(jvms)
        while queue:
            pid = queue.pop(0)
            if pid in rows and pid not in selected:
                selected.append(pid)
                queue.extend(children.get(pid, []))
        return [" ".join(rows[pid][:6] + [_sanitized(rows[pid][6])]) for pid in selected]

    def _loop(self) -> None:
        while not self._stop.wait(self._poll):
            try:
                reason = self.due()
                if reason:
                    self.report(reason)
            except Exception as error:  # Diagnostics must never change the build outcome.
                self._emit(f"[stall-watchdog] report failed: {error!r}")

    def __enter__(self):
        global _WATCHDOG
        _WATCHDOG = self
        self._thread.start()
        return self

    def __exit__(self, *exc):
        global _WATCHDOG
        _WATCHDOG = None
        self._stop.set()
        self._thread.join(timeout=self._poll + 120)
        return False


_WATCHDOG: _StallWatchdog | None = None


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
# S90 Linux proof (Central blackholed, cold Gradle home): S72's own view added the mirror after Maven Central, and
# Gradle takes a component's files only from the repository whose metadata it used, so the copied Contract's
# provisioning and the imported Java parity build found the prefetched jars cached but not for the repository
# they read ("Could not download kotlinx-coroutines-core-jvm-1.10.2.jar ... offline mode"). The view is therefore
# the Contract lane's own offline script, which reads the mirror in Central's place and Central only after it
# (S85 try 4); the same root core configurations then resolved offline in the same cache.
_OFFLINE_MIRROR_VIEW_NAME = "codex-agent-maven-central-mirror-offline.init.gradle"
_OFFLINE_MIRROR_VIEW = Path(__file__).resolve().with_name("maven-central-mirror-offline.init.gradle").read_text(
    encoding="utf-8")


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


_NESTED_OFFLINE_GUARD_NAME = "codex-agent-build-logic-nested-offline.init.gradle"
_NESTED_OFFLINE_GUARD = f"""// Written by build-logic-tests.py for one suite run: a nested build of a suite test runs --offline (S90).
if (System.getenv('{_NESTED_BUILD_MARK}') == 'true' && !gradle.startParameter.offline) {{
    throw new GradleException('A nested Gradle build of the build-logic suites must run --offline: an online ' +
        'one reaches Maven Central, which refuses CI runners (S90). One that needs repository modules also ' +
        'passes --gradle-user-home with GRADLE_USER_HOME, which the strict prefetch filled.')
}}
"""


@contextlib.contextmanager
def _nested_offline_guard(repository: Path):
    """Fail every online nested build of a suite test, for one suite run."""
    targets = [_gradle_user_home() / "init.d" / _NESTED_OFFLINE_GUARD_NAME]
    targets += [_suite_test_kit_directory(repository, suite) / "init.d" / _NESTED_OFFLINE_GUARD_NAME
                for suite in _SUITES]
    if any(target.exists() or target.is_symlink() for target in targets):
        raise ValueError("The nested offline guard must not exist outside a suite run")
    created = []
    try:
        for target in targets:
            if not target.parent.exists():
                target.parent.mkdir(parents=True)
                created.append(target.parent)
            with target.open("x", encoding="utf-8") as handle:
                handle.write(_NESTED_OFFLINE_GUARD)
        yield
    finally:
        for target in targets:
            # Only what this run wrote: a target that existed before raised above, before anything was written.
            if target.is_file() and target.read_text(encoding="utf-8") == _NESTED_OFFLINE_GUARD:
                target.unlink()
        for directory in created:
            if not any(directory.iterdir()):
                directory.rmdir()


def _transient_resolution_failure(text: str) -> bool:
    # One classifier for every CI Gradle retry (gradle_retry.py): refused (429/5xx) or lost (timeout, reset,
    # unknown host) fetches only; test failures and verification refusals never.
    return _GRADLE_RETRY.transient_failure(text)


def _run_once(command: list[str], cwd: Path) -> tuple[int, str]:
    """Run Gradle, streaming its output live and keeping a bounded tail to classify a failure."""
    tail = bytearray()
    watchdog = _WATCHDOG
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL) as process:
        if watchdog is not None:
            watchdog.started(process.pid)
        for line in process.stdout:
            if watchdog is not None:
                watchdog.line(line)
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


# 9.5.1: the Runtime suite's genuine-Contract isolation case needs an externally provided Contract execution closure
# (CODEX_AGENT_RUNTIME_TEST_CONTRACT_INPUT) that no hosted job supplies yet (deferred D38). Only that one named case
# is excluded, and only from the suite this script runs: the exclusion lives here, so the Runtime build logic, whose
# bytes key every Runtime product, stays untouched, and a plain `gradlew -p runtime/build-logic test` still runs it.
_RUNTIME_SUITE_EXCLUDED_TEST = ("RuntimeIsolationFixtureTest", "standalone Runtime authenticates genuine Contract and "
                                "requires artifact-only Runtime predecessors")
_RUNTIME_SUITE_INIT = f"""// Written by build-logic-tests.py for the hosted Runtime build-logic suite.
gradle.projectsEvaluated {{
    gradle.rootProject.tasks.withType(org.gradle.api.tasks.testing.Test).configureEach {{ test ->
        test.filter.excludeTestsMatching('{".".join(_RUNTIME_SUITE_EXCLUDED_TEST)}')
    }}
}}
"""


def _runtime_command(repository: Path, events: Path, hosted: Path, isolation: list[str]) -> list[str]:
    # Same memory bounds as the Contract suite, so Gradle reuses its bounded daemon (D16).
    return [str(repository / "gradlew"), "-p", "runtime/build-logic", "test", _STRICT,
            "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--no-build-cache",
            "--init-script", str(events), "--init-script", str(hosted), *isolation]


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
    with _build_logic_verification(repository), _suite_isolation(repository) as isolation, \
            tempfile.TemporaryDirectory(prefix="build-logic-prefetch-") as temporary:
        init = Path(temporary) / "prefetch-test-runtime.init.gradle"
        init.write_text(_PREFETCH_INIT, encoding="utf-8")
        common = [_STRICT, "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--no-daemon",
                  "--no-configuration-cache", "--no-build-cache", "--init-script", str(init), "--stacktrace"]
        gradlew = str(repository / "gradlew")
        started = clock()
        for command in ([gradlew, "-p", "gradle/build-logic", "testClasses", "-x", "releaseToolingJar", *common,
                         *isolation["gradle/build-logic"]],
                        [gradlew, "-p", "runtime/build-logic", "testClasses", *common,
                         *isolation["runtime/build-logic"]]):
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
                _suite_isolation(repository) as isolation, _nested_offline_guard(repository), \
                tempfile.TemporaryDirectory(prefix="build-logic-tests-") as temporary:
            init = Path(temporary) / "verified-tooling.init.gradle"
            init.write_text(_INIT, encoding="utf-8")
            events = Path(temporary) / "test-events.init.gradle"
            events.write_text(_TEST_EVENTS_INIT, encoding="utf-8")
            command = [str(repository / "gradlew"), "-p", "gradle/build-logic", "test", _STRICT,
                "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--configuration-cache",
                "--configuration-cache-problems=fail", "--no-build-cache",
                "-x", "releaseToolingJar", "--init-script", str(init), "--init-script", str(events),
                *isolation["gradle/build-logic"], f"-DcodexAgent.verifiedTestTooling={jar}"]
            for selector in tests:
                command.extend(("--tests", selector))
            commands = [command]
            if not tests:
                # 9.5.1: the Runtime build logic (phase source-suite verifiers, evidence
                # executors) is tested on every full run. It needs no tooling jar.
                hosted = Path(temporary) / "runtime-suite.init.gradle"
                hosted.write_text(_RUNTIME_SUITE_INIT, encoding="utf-8")
                commands.append(_runtime_command(repository, events, hosted, isolation["runtime/build-logic"]))
            exits = []
            try:
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    with _MemoryMonitor(), _StallWatchdog():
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


# The build-logic diagnostics dispatch (ci.yml build-logic-diagnostics) reruns the suite's nested-build fixtures
# with --info and no product orchestration. S90: their nested builds run --offline from the suite's caches and its
# offline mirror view, so a diagnostic that ran them outside this script reported the missing context instead of the
# fixture. It runs them here, in the suite's own context (pins, offline view, isolation, nested offline guard), after
# the same two prefetches as the suite; these fixtures need no tooling jar.
_DIAGNOSTIC_FIXTURES = ("AppleBinaryPackageGraphTest", "AppleCanonicalPackageGraphTest", "ContractIsolationFixtureTest",
                        "SdkVerificationTaskGraphTest", "IosSdkValidationGraphTest",
                        "JavaScriptSdkValidationArtifactGraphTest")


def diagnose_nested_fixtures(*, repository_root: Path) -> int:
    repository = Path(repository_root).resolve(strict=True)
    with _build_logic_verification(repository), _offline_mirror_view(), \
            _suite_isolation(repository) as isolation, _nested_offline_guard(repository), \
            tempfile.TemporaryDirectory(prefix="build-logic-diagnostics-") as temporary:
        events = Path(temporary) / "test-events.init.gradle"
        events.write_text(_TEST_EVENTS_INIT, encoding="utf-8")
        command = [str(repository / "gradlew"), "-p", "gradle/build-logic", "test", _STRICT,
                   "-Pkotlin.daemon.jvmargs=-Xmx2g", _GRADLE_JVM_ARGS, _MAX_WORKERS, "--configuration-cache",
                   "--configuration-cache-problems=fail", "--no-build-cache", "-x", "releaseToolingJar",
                   "--init-script", str(events), *isolation["gradle/build-logic"], "--info", "--stacktrace"]
        for name in _DIAGNOSTIC_FIXTURES:
            command.extend(("--tests", name))
        return _run_with_resolution_retry(command, repository)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--prefetch-dependencies", action="store_true")
    parser.add_argument("--diagnose-nested-fixtures", action="store_true")
    parser.add_argument("--tooling-policy", type=Path)
    parser.add_argument("--policy-revision")
    parser.add_argument("--tests", action="append", default=[])
    args = parser.parse_args(argv)
    if args.diagnose_nested_fixtures:
        if args.prefetch_dependencies or args.tooling_policy is not None or args.policy_revision is not None \
                or args.tests:
            parser.error("--diagnose-nested-fixtures takes only --repository-root")
        return diagnose_nested_fixtures(repository_root=args.repository_root)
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
