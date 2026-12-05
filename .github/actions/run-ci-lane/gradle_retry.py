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
A strictly verified command (--dependency-verification=strict) that saw Maven Central itself refuse reads
the remaining attempts through Google's public Maven Central mirror; verification still pins every
artifact and metadata file by sha256, so only the source of the bytes changes. Unverified commands never
switch repositories. A healthy build runs exactly once, unchanged.

Usage: python3 -B .github/actions/run-ci-lane/gradle_retry.py ./gradlew <arguments...>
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
_REFUSED_FETCH = re.compile(r"Could not (?:GET|HEAD) 'https://[^'\s]+'\. Received status code (?:429|5[0-9][0-9])")
_CENTRAL_REFUSED = re.compile(
    r"Could not (?:GET|HEAD) 'https://repo\.maven\.apache\.org/maven2/[^'\s]*'\. Received status code (?:429|5[0-9][0-9])")
_UNRESOLVED_PLUGIN = re.compile(
    r"Plugin \[id: '[^']+', version: '[^']+'\] was not found in any of the following sources:"
    r"[\s\S]{0,2000}?\(could not resolve plugin artifact '[^']+'\)")
_NETWORK_FAILURES = ("Read timed out", "Connect timed out", "Connection reset", "UnknownHostException")
_DISTRIBUTION_DOWNLOAD = re.compile(r"^Downloading https://services\.gradle\.org/distributions/\S+$", re.MULTILINE)
_DISTRIBUTION_NETWORK_FAILURE = re.compile(
    r"Exception in thread \"main\" java\.net\.(?:UnknownHostException|ConnectException|SocketTimeoutException|"
    r"SocketException|NoRouteToHostException)\b"
    r"|Server returned HTTP response code: (?:429|5[0-9][0-9]) for URL: https://services\.gradle\.org/")


def transient_resolution_failure(text: str) -> bool:
    """True only for a build that failed resolving dependencies on a refused or timed-out fetch, or that could
    not resolve a pinned plugin artifact at all (Gradle hides that cause)."""
    if "FAILURE: Build failed" not in text:
        return False
    if ("Dependency verification failed" in text or "verification-metadata" in text
            or re.search(r"There were failing tests|tests completed, [0-9]+ failed", text)):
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


def launcher(command: list[str], *, windows: bool = os.name == "nt") -> list[str]:
    """The wrapper Windows can execute: native Python cannot start the POSIX gradlew script (S60 job
    144827585633, WinError 193), so Windows runs the sibling gradlew.bat, as product_reuse does."""
    if windows and Path(command[0]).name == "gradlew":
        return [str(Path(command[0]).resolve(strict=True).with_name("gradlew.bat")), *command[1:]]
    return list(command)


def run_once(command: list[str]) -> tuple[int, str]:
    """Run the command, streaming its output live and keeping a bounded tail to classify a failure."""
    tail = bytearray()
    with subprocess.Popen(launcher(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          stdin=subprocess.DEVNULL) as process:
        for line in process.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            tail += line
            del tail[:-OUTPUT_TAIL_BYTES]
        return process.wait(), tail.decode("utf-8", "replace")


def _mirrored(command: list[str], directory: str) -> list[str]:
    ci = str(Path(__file__).resolve().parents[3] / "ci")
    if ci not in sys.path:
        sys.path.insert(0, ci)
    from product_reuse import _with_maven_central_mirror
    return _with_maven_central_mirror(command, directory)


def run(command: list[str], *, runner=run_once, sleep=time.sleep, clock=time.monotonic,
        delays=DELAYS_SECONDS, deadline=RETRY_DEADLINE_SECONDS, mirror=_mirrored) -> int:
    if not command or not Path(command[0]).name.startswith("gradlew"):
        raise ValueError("gradle_retry runs exactly one Gradle wrapper command")
    started = clock()
    current, mirrored = list(command), False
    with tempfile.TemporaryDirectory(prefix="gradle-retry-") as directory:
        for attempt, delay in enumerate((*delays, None), start=1):
            code, text = runner(current)
            if (code == 0 or delay is None or not transient_failure(text)
                    or clock() - started + delay > deadline):
                return code
            if not mirrored and STRICT in command and maven_central_refused(text):
                current, mirrored = mirror(list(command), directory), True
                print("gradle-retry: Maven Central refused this runner; remaining attempts read its "
                      "mirror under strict dependency verification", flush=True)
            print(f"gradle-retry: attempt {attempt} failed on a refused network fetch; retrying in {delay}s",
                  flush=True)
            sleep(delay)
    raise AssertionError("unreachable")


def main(argv=None) -> int:
    return run(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
