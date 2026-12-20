import re
import unittest
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("gradle_retry", ROOT / ".github/actions/run-ci-lane/gradle_retry.py")
gradle_retry = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gradle_retry)
REFUSED_CENTRAL = """FAILURE: Build failed with an exception.
> Could not resolve all files for configuration ':build-logic:releaseToolingRuntime'.
   > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
      > Could not GET 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/2.2.0/kotlin-stdlib-2.2.0.pom'. Received status code 429 from server: Too Many Requests
"""
DISTRIBUTION_DNS_LOST = """Fetching distribution.
Downloading https://services.gradle.org/distributions/gradle-9.7.1-bin.zip

Attempt 1/1 failed. Reason: services.gradle.org
Exception in thread "main" java.net.UnknownHostException: services.gradle.org
	at java.base/sun.nio.ch.NioSocketImpl.connect(NioSocketImpl.java:572)
	at org.gradle.wrapper.Download.download(SourceFile:1)
"""
UNRESOLVED_PLUGIN = """FAILURE: Build failed with an exception.

* Where:
Build file '/home/runner/work/codex-agent/codex-agent/gradle/build-logic/build.gradle.kts' line: 5

* What went wrong:
Plugin [id: 'org.gradle.kotlin.kotlin-dsl', version: '6.7.3'] was not found in any of the following sources:

- Gradle Core Plugins (plugin is not in 'org.gradle' namespace)
- Included Builds (No included builds contain this plugin)
- Plugin Repositories (could not resolve plugin artifact 'org.gradle.kotlin.kotlin-dsl:org.gradle.kotlin.kotlin-dsl.gradle.plugin:6.7.3')
  Searched in the following repositories:
    Google
    MavenRepo
    Gradle Central Plugin Repository
"""
REFUSED_MIRROR = REFUSED_CENTRAL.replace("repo.maven.apache.org", "maven-central.storage-download.googleapis.com")
REFUSED_PORTAL = REFUSED_CENTRAL.replace("repo.maven.apache.org/maven2", "plugins.gradle.org/m2").replace("429", "503")
# S92 (job 151575931193), verbatim shape: Central's edge answered 404 to one runner for ~10 min.
MISSING_CENTRAL = """FAILURE: Build failed with an exception.

* What went wrong:
A problem occurred configuring root project 'codex-agent-runtime'.
> Could not resolve all dependencies for configuration 'classpath'.
   > Could not find org.jetbrains.kotlin:kotlin-stdlib-jdk8:1.8.21.
     Searched in the following locations:
       - https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib-jdk8/1.8.21/kotlin-stdlib-jdk8-1.8.21.pom
       - https://plugins.gradle.org/m2/org/jetbrains/kotlin/kotlin-stdlib-jdk8/1.8.21/kotlin-stdlib-jdk8-1.8.21.pom
     Required by:
         buildscript of root project 'codex-agent-runtime' > org.jetbrains.kotlin:kotlin-stdlib:2.4.0
"""
MISSING_MIRROR = MISSING_CENTRAL.replace("repo.maven.apache.org", "maven-central.storage-download.googleapis.com")


class Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class GradleRetryTest(unittest.TestCase):
    def drive(self, results, command=("./gradlew", "task"), **overrides):
        calls, clock = [], Clock()

        def runner(current):
            calls.append(list(current))
            return results[len(calls) - 1]
        mirror = overrides.pop("mirror", lambda command, directory: ["./gradlew", "-I", "mirror.init.gradle",
                                                                     *command[1:]])
        code = gradle_retry.run(list(command), runner=runner, sleep=clock.sleep, clock=clock, mirror=mirror,
                                **overrides)
        return code, calls, clock.slept

    def test_healthy_build_runs_once_unchanged(self):
        self.assertEqual((0, [["./gradlew", "task"]], []), self.drive([(0, "BUILD SUCCESSFUL")]))

    def test_refused_fetch_is_repeated_with_backoff_until_success(self):
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, REFUSED_PORTAL), (0, "BUILD SUCCESSFUL")])
        self.assertEqual(0, code)
        self.assertEqual([["./gradlew", "task"]] * 3, calls)
        self.assertEqual([60, 120], slept)

    def test_lost_distribution_download_is_repeated_until_the_wrapper_starts(self):
        code, calls, slept = self.drive([(1, DISTRIBUTION_DNS_LOST), (0, "Gradle 9.7.1")],
                                        ("./gradlew", "--version"))
        self.assertEqual((0, [["./gradlew", "--version"]] * 2, [60]), (code, calls, slept))
        refused = DISTRIBUTION_DNS_LOST.replace(
            'Exception in thread "main" java.net.UnknownHostException: services.gradle.org',
            'Exception in thread "main" java.io.IOException: Server returned HTTP response code: 503 for URL: '
            'https://services.gradle.org/distributions/gradle-9.7.1-bin.zip')
        self.assertTrue(gradle_retry.transient_failure(refused))

    def test_unresolvable_pinned_plugin_is_repeated_but_not_other_plugin_failures(self):
        code, calls, slept = self.drive([(1, UNRESOLVED_PLUGIN), (0, "BUILD SUCCESSFUL")])
        self.assertEqual((0, 2, [60]), (code, len(calls), slept))
        for text in (UNRESOLVED_PLUGIN.replace("(could not resolve plugin artifact", "(artifact missing"),
                     UNRESOLVED_PLUGIN + "Dependency verification failed for configuration",
                     UNRESOLVED_PLUGIN.replace("FAILURE: Build failed with an exception.", "")):
            with self.subTest(text=text[-50:]):
                self.assertFalse(gradle_retry.transient_failure(text))

    def test_distribution_failures_off_the_network_are_never_repeated(self):
        for text in (DISTRIBUTION_DNS_LOST.replace("Downloading https://services.gradle.org", "Downloading https://example.org"),
                     DISTRIBUTION_DNS_LOST + "Verification of Gradle distribution failed!",
                     "Downloading https://services.gradle.org/distributions/gradle-9.7.1-bin.zip\n"
                     "Exception in thread \"main\" java.lang.RuntimeException: zip END header not found"):
            with self.subTest(text=text[-60:]):
                self.assertFalse(gradle_retry.transient_failure(text))
                self.assertEqual(1, len(self.drive([(1, text)])[1]))

    def test_unverified_command_never_switches_repositories(self):
        code, calls, _ = self.drive([(1, REFUSED_CENTRAL), (0, "ok")])
        self.assertEqual(0, code)
        self.assertEqual([["./gradlew", "task"]] * 2, calls)

    def test_d85_refused_unverified_build_is_served_offline_from_the_strict_prefetch(self):
        fetched = []

        def prefetch(code):
            return lambda: fetched.append(code) or code
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (0, "ok")], prefetch=prefetch(0))
        self.assertEqual((0, [0], []), (code, fetched, slept))
        self.assertEqual(["./gradlew", "task"], calls[0])
        self.assertEqual(["--offline", "--init-script"], calls[1][1:3])
        self.assertTrue(Path(calls[1][3]).is_file())
        # A real failure offline is final; only a missing cache entry leaves the online repeats.
        self.assertEqual(2, len(self.drive([(1, REFUSED_CENTRAL), (1, "FAILURE: Build failed\ntests")], prefetch=prefetch(0))[1]))
        missing = "FAILURE: Build failed\nNo cached version of a:b:1 available for offline mode."
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, missing), (0, "ok")], prefetch=prefetch(0))
        self.assertEqual((0, ["./gradlew", "task"], [60]), (code, calls[2], slept))
        fetched.clear()
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, REFUSED_CENTRAL), (0, "ok")], prefetch=prefetch(1))
        # A failed strict prefetch may have reported a checksum refusal. Never bypass it online.
        self.assertEqual((1, [1], [["./gradlew", "task"]], []), (code, fetched, calls, slept))
        # A healthy build, or one failing for any other reason, never prefetches.
        for result in ((0, "ok"), (1, "FAILURE: Build failed\nThere were failing tests")):
            self.assertEqual(1, len(self.drive([result], prefetch=lambda: self.fail("prefetched"))[1]))
        for flag in (gradle_retry.STRICT, "--offline"):
            with self.assertRaises(ValueError):
                self.drive([(0, "ok")], ("./gradlew", flag, "task"), prefetch=prefetch(0))

    def test_s108_typed_refusal_after_resolution_does_not_need_the_summary_in_the_tail(self):
        refusal = ("Caused by: org.gradle.internal.resource.transport.http.HttpErrorStatusCodeException: "
                   "Could not GET 'https://repo.maven.apache.org/maven2/com/squareup/okio/okio/3.16.2/okio-3.16.2.pom'. "
                   "Received status code 429 from server: Too Many Requests\nBUILD FAILED in 2m 2s\n")
        for host in (gradle_retry.CENTRAL_HOST, gradle_retry.MIRROR_HOST):
            self.assertTrue(gradle_retry.transient_failure(refusal.replace(gradle_retry.CENTRAL_HOST, host)))
        for text in (refusal.replace("429", "404"), refusal.replace("Caused by: ", ""),
                     refusal.replace("BUILD FAILED", "BUILD SUCCESSFUL"),
                     "There were failing tests\n" + refusal, "Dependency verification failed\n" + refusal,
                     refusal.replace(gradle_retry.CENTRAL_HOST, "example.org")):
            self.assertFalse(gradle_retry.transient_failure(text))

    def test_early_verdict_before_long_refusal_tail_is_final(self):
        from unittest.mock import patch
        import io
        for marker in ("There were failing tests", "Dependency verification failed", "Lint found errors"):
            with self.subTest(marker=marker):
                output = (marker + "\n" + "x" * (gradle_retry.OUTPUT_TAIL_BYTES + 1) + "\n" + REFUSED_CENTRAL).encode()
                with patch.object(gradle_retry.subprocess, "Popen") as process, patch.object(gradle_retry.sys, "stdout"):
                    process.return_value.__enter__.return_value.stdout = io.BytesIO(output)
                    process.return_value.__enter__.return_value.wait.return_value = 1
                    code, text = gradle_retry.run_once(["./gradlew", "task"])
                self.assertEqual(1, code)
                self.assertFalse(gradle_retry.transient_failure(text))

    def test_prefetched_offline_failure_is_not_erased_by_a_successful_online_repeat(self):
        for failure in ("Execution failed for task ':verifyImportedSdkBindingParity'.\n"
                        "Command was ./gradlew --offline :verifyImportedSdkBindingParity",
                        "There were failing tests\nNo cached version of x available for offline mode.",
                        "Dependency verification failed for configuration ':x'\nNo cached resource for offline mode."):
            with self.subTest(failure=failure):
                code, calls, slept = self.drive([(1, REFUSED_CENTRAL),
                    (1, "FAILURE: Build failed with an exception.\n" + failure),
                    (0, "ok")], prefetch=lambda: 0)
                self.assertEqual((1, 2, []), (code, len(calls), slept))
        missing = "FAILURE: Build failed\nCould not download x.jar (a:b:1): No cached version available for offline mode"
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, missing), (0, "ok")], prefetch=lambda: 0)
        self.assertEqual((0, 3, [60]), (code, len(calls), slept))

    def test_offline_resolution_misses_including_pinned_plugin_return_to_online(self):
        unapplied = UNRESOLVED_PLUGIN.replace("6.7.3']", "6.7.3', apply: false]")
        dependency = ("FAILURE: Build failed with an exception.\nCould not resolve a:b:1.\n"
                      "> No cached version of a:b:1 available for offline mode.")
        for failure in (dependency, UNRESOLVED_PLUGIN, unapplied, unapplied + "\nGradle is in offline mode."):
            with self.subTest(failure=failure):
                code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, failure), (0, "ok")], prefetch=lambda: 0)
                self.assertEqual((0, 3, [60]), (code, len(calls), slept))
                self.assertIn("--offline", calls[1])
                self.assertEqual(calls[0], calls[2])
        for failure in (unapplied + "\nThere were failing tests",
                        unapplied + "\nDependency verification failed",
                        unapplied.replace("could not resolve plugin artifact", "invalid plugin"),
                        "FAILURE: Build failed\nPlugin configuration failed in offline mode."):
            with self.subTest(failure=failure):
                code, calls, slept = self.drive([(1, REFUSED_CENTRAL), (1, failure), (0, "ok")], prefetch=lambda: 0)
                self.assertEqual((1, 2, []), (code, len(calls), slept))

    def test_strict_command_reads_the_mirror_from_its_first_attempt(self):
        # 9.5.8: hosted runners share Central's per-IP throttle; a healthy strict build never asks Central.
        command = ("./gradlew", "--dependency-verification=strict", "task")
        mirrored = ["./gradlew", "-I", "mirror.init.gradle", "--dependency-verification=strict", "task"]
        self.assertEqual((0, [mirrored], []), self.drive([(0, "ok")], command))

    def test_strict_command_alternates_hosts_only_when_the_host_it_read_refused(self):
        command = ("./gradlew", "--dependency-verification=strict", "task")
        mirrored = ["./gradlew", "-I", "mirror.init.gradle", "--dependency-verification=strict", "task"]
        code, calls, _ = self.drive([(1, REFUSED_MIRROR), (1, REFUSED_CENTRAL), (1, REFUSED_PORTAL), (0, "ok")],
                                    command)
        self.assertEqual(0, code)
        # mirror refused -> Central; Central refused -> mirror; only the portal refused -> stay on the mirror.
        self.assertEqual([mirrored, list(command), mirrored, mirrored], calls)

    def test_s92_a_module_one_host_reports_missing_is_read_from_the_other_host(self):
        command = ("./gradlew", "--dependency-verification=strict", "task")
        mirrored = ["./gradlew", "-I", "mirror.init.gradle", "--dependency-verification=strict", "task"]
        self.assertEqual((0, [mirrored, list(command)], [60]), self.drive([(1, MISSING_MIRROR), (0, "ok")], command))
        code, calls, _ = self.drive([(1, REFUSED_MIRROR), (1, MISSING_CENTRAL), (0, "ok")], command)
        self.assertEqual((0, [mirrored, list(command), mirrored]), (code, calls))

    def test_a_module_both_hosts_report_missing_fails_after_one_attempt_on_each(self):
        command = ("./gradlew", "--dependency-verification=strict", "task")
        code, calls, slept = self.drive([(1, MISSING_MIRROR), (1, MISSING_CENTRAL), (0, "never")], command)
        self.assertEqual((1, 2, [60]), (code, len(calls), slept))

    def test_a_missing_module_is_never_repeated_for_an_unverified_command(self):
        self.assertEqual((1, [["./gradlew", "task"]], []), self.drive([(1, MISSING_CENTRAL), (0, "never")]))
        self.assertFalse(gradle_retry.transient_failure(MISSING_CENTRAL))

    def test_a_missing_module_is_attributed_only_to_the_host_searched(self):
        self.assertTrue(gradle_retry.missing_at(MISSING_CENTRAL, gradle_retry.CENTRAL_HOST))
        self.assertFalse(gradle_retry.missing_at(MISSING_CENTRAL, gradle_retry.MIRROR_HOST))
        self.assertTrue(gradle_retry.missing_at(MISSING_MIRROR, gradle_retry.MIRROR_HOST))
        portal_only = "\n".join(line for line in MISSING_CENTRAL.splitlines() if "repo.maven.apache.org" not in line)
        for text in (portal_only, MISSING_CENTRAL.replace("FAILURE: Build failed", "BUILD SUCCESSFUL"),
                     MISSING_CENTRAL + "Dependency verification failed for configuration ':x'\n",
                     MISSING_CENTRAL + "There were failing tests\n", REFUSED_CENTRAL):
            with self.subTest(text=text[-50:]):
                self.assertFalse(gradle_retry.missing_at(text, gradle_retry.CENTRAL_HOST))

    def test_the_runtime_phase_reads_the_same_searched_locations(self):
        import sys
        sys.path.insert(0, str(ROOT / "ci"))
        import product_reuse
        self.assertEqual(gradle_retry._searched_locations(MISSING_CENTRAL),
                         product_reuse._searched_locations(MISSING_CENTRAL))
        self.assertEqual(2, len(product_reuse._searched_locations(MISSING_CENTRAL)))

    def test_a_host_refusal_is_attributed_only_to_that_host(self):
        self.assertTrue(gradle_retry.mirror_refused(REFUSED_MIRROR))
        self.assertFalse(gradle_retry.maven_central_refused(REFUSED_MIRROR))
        self.assertTrue(gradle_retry.maven_central_refused(REFUSED_CENTRAL))
        self.assertFalse(gradle_retry.mirror_refused(REFUSED_CENTRAL))
        lost = ("FAILURE: Build failed with an exception.\n> Could not resolve x:y:1.\n"
                "> Could not GET 'https://maven-central.storage-download.googleapis.com/maven2/x/y/1/y-1.pom'.\n"
                "   > Read timed out\n")
        self.assertTrue(gradle_retry.mirror_refused(lost))
        self.assertTrue(gradle_retry.transient_failure(lost))

    def test_mirror_host_is_the_one_the_init_script_writes(self):
        source = (ROOT / "ci/product_reuse.py").read_text(encoding="utf-8")
        self.assertIn(f'_MAVEN_CENTRAL_MIRROR = "https://{gradle_retry.MIRROR_HOST}/maven2/"', source)
        self.assertIn(f'_MAVEN_CENTRAL = "https://{gradle_retry.CENTRAL_HOST}/maven2/"', source)

    def test_real_mirror_requires_strict_verification(self):
        with self.assertRaisesRegex(ValueError, "strictly verified"):
            gradle_retry._mirrored(["./gradlew", "task"], "/nonexistent")

    def test_s82_lost_name_resolution_is_repeated_in_every_runner_wording(self):
        # S82 job 147679678260: the macOS runner lost DNS mid-resolution; macOS never says UnknownHostException.
        s82 = ("FAILURE: Build failed with an exception.\n> Could not resolve all files for configuration "
               "':build-logic:kotlinCompilerPluginClasspathMain'.\n   > Could not GET 'https://repo.maven.apache.org/"
               "maven2/x/y/1/y-1.jar'.\n      > repo.maven.apache.org: nodename nor servname provided, or not known\n")
        self.assertTrue(gradle_retry.transient_failure(s82))
        for wording in gradle_retry.NAME_RESOLUTION_FAILURES:
            with self.subTest(wording=wording):
                self.assertTrue(gradle_retry.transient_failure(
                    s82.replace("nodename nor servname provided", wording)))
        self.assertFalse(gradle_retry.transient_failure(s82 + "3 tests completed, 1 failed\n"))

    def test_the_runtime_phase_classifier_knows_every_name_resolution_wording(self):
        import sys
        sys.path.insert(0, str(ROOT / "ci"))
        import product_reuse
        self.assertLessEqual(set(gradle_retry.NAME_RESOLUTION_FAILURES),
                             set(product_reuse._TRANSIENT_RESOLUTION_MARKERS))

    def test_non_transient_failures_return_at_once(self):
        for text in ("FAILURE: Build failed\nCompilation error",
                     REFUSED_CENTRAL + "Dependency verification failed for configuration",
                     REFUSED_CENTRAL + "There were failing tests",
                     "FAILURE: Build failed\nCould not resolve x\nchecksum mismatch"):
            with self.subTest(text=text[:40]):
                self.assertEqual((1, 1, []), (lambda r: (r[0], len(r[1]), r[2]))(self.drive([(1, text)])))

    def test_attempts_and_deadline_are_bounded(self):
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL)] * 8)
        self.assertEqual((1, 8, [60, 120, 240, 300, 300, 300, 300]), (code, len(calls), slept))
        self.assertLessEqual(sum(slept), gradle_retry.RETRY_DEADLINE_SECONDS)
        code, calls, slept = self.drive([(1, REFUSED_CENTRAL)] * 5, deadline=200)
        self.assertEqual((1, 3, [60, 120]), (code, len(calls), slept))

    def test_windows_starts_the_batch_wrapper_and_posix_the_script(self):
        script = str(ROOT / "gradlew")
        self.assertEqual([str(ROOT / "gradlew.bat"), "--version"],
                         gradle_retry.launcher([script, "--version"], windows=True))
        self.assertEqual([script, "--version"], gradle_retry.launcher([script, "--version"], windows=False))
        self.assertEqual(["C:/x/gradlew.bat", "task"], gradle_retry.launcher(["C:/x/gradlew.bat", "task"], windows=True))
        self.assertTrue((ROOT / "gradlew.bat").is_file())

    def test_only_gradle_wrapper_commands_are_accepted(self):
        for command in ([], ["bash", "-c", "x"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                gradle_retry.run(command, runner=lambda current: (0, ""))

    def test_ci_gradle_entry_points_use_the_wrapper(self):
        action = (ROOT / ".github/actions/run-ci-lane/action.yml").read_text(encoding="utf-8")
        for task in (":build-logic:releaseToolingJar", "runtimePackageToolingJar"):
            line = next(line for line in action.splitlines() if task in line and "gradlew" in line)
            self.assertIn("python3 -B .github/actions/run-ci-lane/gradle_retry.py ./gradlew", line)
        self.assertIn("gradle_output=$(python3 -B .github/actions/run-ci-lane/gradle_retry.py ./gradlew --version --no-daemon)",
                      action)
        for path in (".github/actions/setup-kmp/action.yml", ".github/workflows/portable-reuse-proof.yml"):
            text = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn("run: python3 -B .github/actions/run-ci-lane/gradle_retry.py ./gradlew --version\n", text)
            self.assertNotIn("run: ./gradlew --version", text)
        # S67: a direct workflow `./gradlew ciProductPhase` failed on one Maven Central 429. Every workflow and
        # action Gradle invocation goes through the shared retry, so no step meets a refused fetch unrepeated.
        wrapped = "python3 -B .github/actions/run-ci-lane/gradle_retry.py ./gradlew"
        fallback = wrapped.replace(" ./gradlew", " --prefetch-on-refusal ./gradlew")
        for path in sorted((ROOT / ".github").rglob("*.yml")):
            text = path.read_text(encoding="utf-8").replace(wrapped, "").replace(fallback, "")
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertEqual([], re.findall(r"(?<![\w/\"'])\./gradlew\b", text))
        lanes = (ROOT / "ci/run-lane.sh").read_text(encoding="utf-8")
        self.assertEqual([], re.findall(r"(?<![\w/\"])\./gradlew\b", lanes.split('case "$lane" in', 1)[1]))
        self.assertIn('gradlew() { python3 -B "$PWD/.github/actions/run-ci-lane/gradle_retry.py" --prefetch-on-refusal ./gradlew "$@"; }', lanes)


if __name__ == "__main__":
    unittest.main()
