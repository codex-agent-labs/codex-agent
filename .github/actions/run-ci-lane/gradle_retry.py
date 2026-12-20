"""Run one CI Gradle command, repeating it only when it failed on a refused dependency fetch.

Maven Central and the plugin portal throttle hosted runners (S44: 429 in the build-logic suites; S45: 429
to one worker for 11 min; S57: 429 for kotlin-stdlib while the Contract tooling jar resolved its runtime
classpath). Gradle stops at the first refusal, so one refused fetch failed a whole campaign.

The command is repeated only when its output shows a dependency resolution that failed on HTTP 429/5xx or
a network timeout, or the wrapper's own download of the checksum-pinned Gradle distribution failed on the
network (S59 job 144781464383: the macOS runner lost DNS for services.gradle.org; the wrapper made a
single attempt), or a pinned plugin could not be resolved at all: Gradle reports "Plugin [id: ..., version: ...]
was not found ... (could not resolve plugin artifact ...)" and drops the network cause (S65 job 145464528931,
kotlin-dsl 6.7.3, which the portal serves and the same run resolved elsewhere). A distribution that fails its
sha256 verification is never repeated. Test failures, dependency-verification refusals and every other failure return at once.
A strictly verified command (--dependency-verification=strict) reads Maven Central through Google's public
mirror from its first attempt (9.5.8: GitHub runners share Central's per-IP throttle). Gradle disables a
refusing repository instead of trying the next one, so failover happens between attempts: when the host
the attempt read from refuses, the next attempt reads the other one (mirror -> Central -> mirror ...).
Verification pins every artifact and metadata file by sha256 either way, so only the source of the bytes
changes. A host that reports a pinned module missing ("Could not find", S92: Central's edge answered 404 to one
runner for ~10 min) is treated the same way, once per host: a module both hosts report missing is a real failure.
Unverified commands never switch repositories and run exactly as given. A healthy build runs once.
With --prefetch-on-refusal (D85) a refused unverified root build is followed by the strictly verified, mirrored
root prefetch (root-dependency-prefetch.sh) and repeated --offline on what it cached, so Central refusing this
runner for longer than the retry window no longer fails it. Only a genuine offline cache miss resumes online repeats.

Usage: python3 -B .github/actions/run-ci-lane/gradle_retry.py [--prefetch-on-refusal] ./gradlew <arguments...>
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# S45 saw Maven Central refuse one runner for 11 min, S58 (job 144603739802) for at least 13 min, so
# repeats span up to 30 min. A healthy or genuinely failing build is never delayed.
DELAYS_SECONDS = (60, 120, 240, 300, 300, 300, 300)
RETRY_DEADLINE_SECONDS = 30 * 60
OUTPUT_TAIL_BYTES = 1024 * 1024
STRICT = "--dependency-verification=strict"
PREFETCH_ON_REFUSAL = "--prefetch-on-refusal"
_LANE = ".github/actions/run-ci-lane"
_REFUSED_FETCH = re.compile(r"Could not (?:GET|HEAD) 'https://[^'\s]+'\. Received status code (?:429|5[0-9][0-9])")
CENTRAL_HOST = "repo.maven.apache.org"
MIRROR_HOST = "maven-central.storage-download.googleapis.com"


def _host_refused(host: str) -> re.Pattern[str]:
    return re.compile(rf"Could not (?:GET|HEAD) 'https://{re.escape(host)}/maven2/[^'\s]*'\. "
                      r"Received status code (?:429|5[0-9][0-9])"
                      rf"|(?:UnknownHostException|ConnectException|SocketTimeoutException)[^\n]*{re.escape(host)}"
                      rf"|Could not (?:GET|HEAD) 'https://{re.escape(host)}/[^'\s]*'\.\s*>?\s*"
                      r"(?:Read timed out|Connect timed out|Connection reset)")


_CENTRAL_REFUSED = _host_refused(CENTRAL_HOST)
_MIRROR_REFUSED = _host_refused(MIRROR_HOST)
# S108. The artifact exception can survive long after the resolution summary left the tail.
_ARTIFACT_REFUSAL = re.compile(
    r"(?m)^Caused by: org\.gradle\.internal\.resource\.transport\.http\.HttpErrorStatusCodeException: "
    rf"Could not (?:GET|HEAD) 'https://(?:{re.escape(CENTRAL_HOST)}|{re.escape(MIRROR_HOST)})/maven2/[^'\s]+'\. "
    r"Received status code (?:429|5[0-9][0-9]) from server:")
_UNRESOLVED_PLUGIN = re.compile(
    r"Plugin \[id: '[^']+', version: '[^']+'(?:, apply: false)?\] was not found in any of the following sources:"
    r"[\s\S]{0,2000}?\(could not resolve plugin artifact '[^']+'\)")
# Lost name resolution in every runner wording: Java, macOS (S82 job 147679678260), glibc, Windows.
NAME_RESOLUTION_FAILURES = ("UnknownHostException", "nodename nor servname provided",
                            "Temporary failure in name resolution", "Name or service not known",
                            "No such host is known")
_NETWORK_FAILURES = ("Read timed out", "Connect timed out", "Connection reset", *NAME_RESOLUTION_FAILURES)
_DISTRIBUTION_DOWNLOAD = re.compile(r"^Downloading https://services\.gradle\.org/distributions/\S+$", re.MULTILINE)
_DISTRIBUTION_NETWORK_FAILURE = re.compile(
    r"Exception in thread \"main\" java\.net\.(?:UnknownHostException|ConnectException|SocketTimeoutException|"
    r"SocketException|NoRouteToHostException)\b"
    r"|Server returned HTTP response code: (?:429|5[0-9][0-9]) for URL: https://services\.gradle\.org/")


def _searched_locations(text: str) -> list[str]:
    """The repository URLs Gradle searched for every module it reported missing ("Could not find")."""
    urls, lines = [], text.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "Searched in the following locations:":
            for following in lines[index + 1:]:
                match = re.fullmatch(r"\s*-\s+(https://\S+)", following)
                if match is None:
                    break
                urls.append(match.group(1))
    return urls


def _failed_check(text: str) -> bool:
    return ("Dependency verification failed" in text or "verification-metadata" in text
            or "Verification of Gradle distribution failed" in text or "Lint found errors" in text
            or re.search(r"There were failing tests|tests? completed, [0-9]+ failed", text) is not None)


def missing_at(text: str, host: str) -> bool:
    """True when a failed resolution reported a module missing after searching this host's Maven repository."""
    if "FAILURE: Build failed" not in text or "Could not find " not in text:
        return False
    if _failed_check(text):
        return False
    return any(url.startswith(f"https://{host}/maven2/") for url in _searched_locations(text))


def transient_resolution_failure(text: str) -> bool:
    """True only for a build that failed resolving dependencies on a refused or timed-out fetch, or that could
    not resolve a pinned plugin artifact at all (Gradle hides that cause)."""
    if _failed_check(text):
        return False
    if "\nBUILD FAILED in " in text and _ARTIFACT_REFUSAL.search(text):
        return True
    if "FAILURE: Build failed" not in text:
        return False
    if _UNRESOLVED_PLUGIN.search(text):
        return True
    if "Could not resolve" not in text:
        return False
    return _REFUSED_FETCH.search(text) is not None or any(marker in text for marker in _NETWORK_FAILURES)


def transient_distribution_failure(text: str) -> bool:
    """True only when the wrapper failed on the network while downloading the pinned Gradle distribution."""
    if "FAILURE: Build failed" in text or "Verification of Gradle distribution failed" in text:
        return False
    return (_DISTRIBUTION_DOWNLOAD.search(text) is not None
            and _DISTRIBUTION_NETWORK_FAILURE.search(text) is not None)


def transient_failure(text: str) -> bool:
    return transient_resolution_failure(text) or transient_distribution_failure(text)


def maven_central_refused(text: str) -> bool:
    return _CENTRAL_REFUSED.search(text) is not None


def mirror_refused(text: str) -> bool:
    return _MIRROR_REFUSED.search(text) is not None


def launcher(command: list[str], *, windows: bool = os.name == "nt") -> list[str]:
    """The wrapper Windows can execute: native Python cannot start the POSIX gradlew script (S60 job
    144827585633, WinError 193), so Windows runs the sibling gradlew.bat, as product_reuse does."""
    if windows and Path(command[0]).name == "gradlew":
        return [str(Path(command[0]).resolve(strict=True).with_name("gradlew.bat")), *command[1:]]
    return list(command)


def run_once(command: list[str]) -> tuple[int, str]:
    """Run the command, streaming its output live and keeping a bounded tail to classify a failure."""
    tail = bytearray()
    verdict = False
    with subprocess.Popen(launcher(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL) as process:
        for line in process.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            # A later network error must not hide an earlier failed check outside the tail.
            verdict = verdict or _failed_check(line.decode("utf-8", "replace"))
            tail += line
            del tail[:-OUTPUT_TAIL_BYTES]
        return process.wait(), "" if verdict else tail.decode("utf-8", "replace")


def _mirrored(command: list[str], directory: str) -> list[str]:
    ci = str(Path(__file__).resolve().parents[3] / "ci")
    if ci not in sys.path:
        sys.path.insert(0, ci)
    from product_reuse import _with_maven_central_mirror
    return _with_maven_central_mirror(command, directory)


def prefetch_root() -> int:
    """Cache every root dependency, strictly verified and mirrored, from the current repository checkout."""
    return subprocess.run(["bash", f"{_LANE}/root-dependency-prefetch.sh", "android-aapt2-prefetch.init.gradle"],
                          stdin=subprocess.DEVNULL).returncode


def offline_command(command: list[str]) -> list[str]:
    """The same command reading only what the prefetch cached."""
    return [command[0], "--offline", "--init-script",
            str(Path(__file__).resolve().with_name("maven-central-mirror-offline.init.gradle")), *command[1:]]


def served_from_cache(code: int, text: str) -> bool:
    """False when an offline build failed only because something it needs was never cached."""
    if code == 0 or _failed_check(text):
        return True
    # The plugin resolver hides the cache miss. Require its pinned artifact error,
    # never an echoed --offline flag or a generic offline-mode note.
    if "FAILURE: Build failed" in text and _UNRESOLVED_PLUGIN.search(text):
        return False
    return not re.search(
        r"No cached (?:version|resource)\b|Could not download [^\n]*offline mode", text)


def run(command: list[str], *, runner=run_once, sleep=time.sleep, clock=time.monotonic,
        delays=DELAYS_SECONDS, deadline=RETRY_DEADLINE_SECONDS, mirror=_mirrored, prefetch=None) -> int:
    if not command or not Path(command[0]).name.startswith("gradlew"):
        raise ValueError("gradle_retry runs exactly one Gradle wrapper command")
    if prefetch is not None and (STRICT in command or "--offline" in command):
        raise ValueError("Only an unverified online root build has a strict prefetch to fall back to")
    started = clock()
    strict = STRICT in command
    missing_hosts = set()
    with tempfile.TemporaryDirectory(prefix="gradle-retry-") as directory:
        mirrored_command = mirror(list(command), directory) if strict else None
        mirrored = strict
        for attempt, delay in enumerate((*delays, None), start=1):
            code, text = runner(mirrored_command if mirrored else list(command))
            host = MIRROR_HOST if mirrored else CENTRAL_HOST
            missing = strict and code != 0 and missing_at(text, host)
            if missing:
                missing_hosts.add(host)
            if (code == 0 or delay is None or not (transient_failure(text) or missing)
                    or len(missing_hosts) == 2 or clock() - started + delay > deadline):
                return code
            if prefetch is not None and transient_resolution_failure(text):
                print("gradle-retry: a repository refused this unverified build; fetching the reviewed root pins"
                      " strictly through the mirror, then repeating it offline", flush=True)
                fetch, prefetch = prefetch, None
                # The strict fetch has its own retry loop. Its nonzero exit may be a
                # verification refusal, never permission to resume unverified online.
                status = fetch()
                if status:
                    return status
                code, text = runner(offline_command(command))
                if served_from_cache(code, text):
                    return code
                print("gradle-retry: the strict prefetch could not serve this build; repeating it online", flush=True)
            if strict and (missing or (mirror_refused(text) if mirrored else maven_central_refused(text))):
                mirrored = not mirrored
                reason = "reported a pinned module missing" if missing else "refused this runner"
                print("gradle-retry: " + (f"the Maven Central mirror {reason}; the next attempt reads "
                                          "Maven Central" if not mirrored else
                                          f"Maven Central {reason}; the next attempt reads its mirror")
                      + " under strict dependency verification", flush=True)
            print(f"gradle-retry: attempt {attempt} failed on a refused or missing network fetch; retrying in"
                  f" {delay}s", flush=True)
            sleep(delay)
    raise AssertionError("unreachable")


def main(argv=None) -> int:
    command = list(sys.argv[1:] if argv is None else argv)
    if command[:1] == [PREFETCH_ON_REFUSAL]:
        return run(command[1:], prefetch=prefetch_root)
    return run(command)


if __name__ == "__main__":
    sys.exit(main())
