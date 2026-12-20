"""Runtime phase Gradle runs are bounded and fail loudly with their log tail."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

import ci.product_reuse as reuse


class RuntimePhaseBoundedGradleTest(unittest.TestCase):
    def test_a_finished_command_returns_its_exit_code(self):
        with tempfile.TemporaryDirectory() as temporary, open(Path(temporary) / "gradle.log", "xb") as log:
            code, timed_out = reuse._run_bounded_gradle(
                [sys.executable, "-c", "print('ok'); raise SystemExit(3)"], cwd=temporary, env=dict(os.environ),
                log=log, timeout=30)
        self.assertEqual((3, False), (code, timed_out))

    def test_a_stalled_command_is_stopped_at_the_bound(self):
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as temporary, open(Path(temporary) / "gradle.log", "xb") as log:
            code, timed_out = reuse._run_bounded_gradle(
                [sys.executable, "-c", "import time; time.sleep(120)"], cwd=temporary, env=dict(os.environ),
                log=log, timeout=2)
        self.assertEqual((-9, True), (code, timed_out))
        self.assertLess(time.monotonic() - started, 30)

    def test_the_bound_is_passed_to_the_process_call(self):
        from unittest import mock
        with mock.patch.object(reuse.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertEqual((0, False), reuse._run_bounded_gradle(["gradlew"], cwd="/w", env={}, log=None))
        self.assertEqual(reuse._RUNTIME_PHASE_TIMEOUT_SECONDS, run.call_args.kwargs["timeout"])

    def test_the_log_tail_is_bounded_and_never_starts_a_workflow_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            path.write_bytes(b"".join(f"line {n}\n".encode() for n in range(500)) + b"::error::forged\n")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                reuse._print_gradle_log_tail(path, lines=10)
        lines = stderr.getvalue().splitlines()
        self.assertEqual(11, len(lines))
        self.assertTrue(all(line.startswith("  | ") for line in lines[1:]))
        self.assertFalse(any(line.startswith("::") for line in lines))
        self.assertEqual("  | ::error::forged", lines[-1])
        self.assertEqual("  | line 491", lines[1])

    def test_the_bound_is_well_above_a_healthy_phase(self):
        self.assertEqual(120 * 60, reuse._RUNTIME_PHASE_TIMEOUT_SECONDS)
        # S39-S41: a 45 min bound stopped the healthy 48-68 min node-js/binary link three times.
        self.assertGreaterEqual(reuse._RUNTIME_PHASE_TIMEOUT_SECONDS, 1.5 * reuse._SLOWEST_HEALTHY_RUNTIME_PHASE_SECONDS)
        # It still stops a stall well before GitHub's 6-hour job limit, with dumps and log tail.
        self.assertLessEqual(reuse._RUNTIME_PHASE_TIMEOUT_SECONDS, 3 * 60 * 60)

    def test_a_stall_is_thread_dumped_while_it_is_still_live(self):
        from unittest import mock
        seen = []
        with tempfile.TemporaryDirectory() as temporary, open(Path(temporary) / "gradle.log", "xb") as log, \
                mock.patch.object(reuse, "_dump_gradle_threads", side_effect=seen.append):
            code, timed_out = reuse._run_bounded_gradle(
                [sys.executable, "-c", "import time; time.sleep(120)"], cwd=temporary, env=dict(os.environ),
                log=log, timeout=4, dump_directory=Path(temporary) / "dumps", dump_after=1)
        self.assertEqual((-9, True), (code, timed_out))
        self.assertEqual(1, len(seen))
        self.assertEqual("dumps", seen[0].name)

    def test_a_healthy_run_is_never_thread_dumped(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as temporary, open(Path(temporary) / "gradle.log", "xb") as log, \
                mock.patch.object(reuse, "_dump_gradle_threads") as dump:
            self.assertEqual((0, False), reuse._run_bounded_gradle(
                [sys.executable, "-c", "pass"], cwd=temporary, env=dict(os.environ), log=log, timeout=30,
                dump_directory=Path(temporary) / "dumps", dump_after=5))
            time.sleep(6)
        dump.assert_not_called()

    def test_the_default_dump_lead_precedes_the_bound(self):
        self.assertLess(reuse._RUNTIME_PHASE_THREAD_DUMP_LEAD_SECONDS, reuse._RUNTIME_PHASE_TIMEOUT_SECONDS)
        self.assertGreaterEqual(reuse._RUNTIME_PHASE_THREAD_DUMP_LEAD_SECONDS, 120)

    def test_thread_dumps_select_gradle_jvms_and_never_start_a_workflow_command(self):
        from unittest import mock
        dump = ('"Execution worker Thread 2" #50 prio=5\n   java.lang.Thread.State: WAITING\n'
                '\tat org.gradle.Foo.bar(Foo.java:1)\n::error::forged\n\n'
                '"idle" #9\n   java.lang.Thread.State: TIMED_WAITING (parking)\n\tat org.gradle.Pool.idle\n')
        def fake_run(arguments, **kwargs):
            if arguments[1] == "-l":
                return mock.Mock(stdout="11 org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.7.1\n"
                                        "12 com.example.Other\n13 jdk.jcmd/sun.tools.jcmd.JCmd -l\n")
            self.assertEqual(["jcmd", "11", "Thread.print", "-l"], arguments)
            return mock.Mock(stdout=dump)
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(reuse, "_jcmd", return_value="jcmd"), \
                mock.patch.object(reuse.subprocess, "run", side_effect=fake_run), \
                contextlib.redirect_stderr(stderr):
            reuse._dump_gradle_threads(Path(temporary) / "dumps")
            self.assertEqual(dump, (Path(temporary) / "dumps" / "thread-dump-11.txt").read_text())
        out = stderr.getvalue().splitlines()
        self.assertIn("  | === pid 11 org.gradle.launcher.daemon.bootstrap.GradleDaemon", out)
        self.assertIn('  | "Execution worker Thread 2" #50 prio=5', out)
        self.assertNotIn('  | "idle" #9', out)
        self.assertFalse(any(line.startswith("::") for line in out))

    def test_a_thread_dump_failure_never_raises(self):
        from unittest import mock
        stderr = io.StringIO()
        with mock.patch.object(reuse, "_jcmd", return_value="jcmd"), \
                mock.patch.object(reuse.subprocess, "run", side_effect=OSError("boom")), \
                contextlib.redirect_stderr(stderr):
            reuse._dump_gradle_threads(Path("/nonexistent/dumps"))
        self.assertIn("thread dump failed: OSError: boom", stderr.getvalue())
    S40_JVM_FAILURE = (
        "Calculating task graph as no cached configuration is available for tasks: ciProductPhase\n\n"
        "FAILURE: Build failed with an exception.\n\n* What went wrong:\n"
        "Plugin [id: 'org.gradle.kotlin.kotlin-dsl', version: '6.7.3'] was not found in any of the following sources:\n"
        "- Plugin Repositories (could not resolve plugin artifact "
        "'org.gradle.kotlin.kotlin-dsl:org.gradle.kotlin.kotlin-dsl.gradle.plugin:6.7.3')\n\nBUILD FAILED in 25s\n")

    def _classify(self, text, offset_text=""):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            path.write_text(offset_text + text)
            return reuse._transient_resolution_failure(path, len(offset_text.encode()))

    def test_a_configuration_time_plugin_resolution_failure_is_retried(self):
        self.assertTrue(self._classify(self.S40_JVM_FAILURE))

    S82_BUILD_LOGIC_DNS = (
        "> Task :build-logic:checkKotlinGradlePluginConfigurationErrors SKIPPED\n"
        "> Task :build-logic:generateExternalPluginSpecBuilders\n"
        "> Task :build-logic:compilePluginsBlocks\n> Task :build-logic:compileKotlin\n"
        "> Task :build-logic:compileKotlin FAILED\n\nFAILURE: Build failed with an exception.\n\n"
        "* What went wrong:\nExecution failed for task ':build-logic:compileKotlin'.\n"
        "> Could not resolve all files for configuration ':build-logic:kotlinCompilerPluginClasspathMain'.\n"
        "   > Could not download kotlin-assignment-compiler-plugin-embeddable-2.4.0.jar\n"
        "      > Could not get resource 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/"
        "kotlin-assignment-compiler-plugin-embeddable/2.4.0/kotlin-assignment-compiler-plugin-embeddable-2.4.0.jar'.\n"
        "         > Could not GET 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/"
        "kotlin-assignment-compiler-plugin-embeddable/2.4.0/kotlin-assignment-compiler-plugin-embeddable-2.4.0.jar'.\n"
        "            > repo.maven.apache.org: nodename nor servname provided, or not known\n\nBUILD FAILED in 4m 34s\n")

    def test_a_failure_after_any_product_task_ran_is_never_retried(self):
        for task in ("> Task :compileKotlin\n", "> Task :runtime:ciProductPhase\n", "> Task :build-logicx:jar\n"):
            with self.subTest(task=task):
                self.assertFalse(self._classify(task + self.S40_JVM_FAILURE))
                self.assertFalse(self._classify(self.S82_BUILD_LOGIC_DNS.replace(
                    "> Task :build-logic:compilePluginsBlocks\n", task)))

    def test_s82_build_logic_compiler_plugin_fetch_lost_to_dns_is_retried(self):
        self.assertTrue(self._classify(self.S82_BUILD_LOGIC_DNS))
        # A build-logic compile or test failure is evidence, never a fetch.
        for text in ("> Task :build-logic:compileKotlin FAILED\nFAILURE: Build failed with an exception.\n"
                     "e: Unresolved reference: foo\nCompilation error\n",
                     self.S82_BUILD_LOGIC_DNS + "There were failing tests. See the report.\n",
                     self.S82_BUILD_LOGIC_DNS + "3 tests completed, 1 failed\n",
                     self.S82_BUILD_LOGIC_DNS + "Dependency verification failed for configuration\n"):
            with self.subTest(text=text[-50:]):
                self.assertFalse(self._classify(text))

    def test_lost_name_resolution_is_transient_in_every_runner_wording(self):
        base = ("FAILURE: Build failed with an exception.\n- Plugin Repositories (could not resolve plugin "
                "artifact 'a.b:a.b.gradle.plugin:1')\n")
        for wording in ("java.net.UnknownHostException: plugins.gradle.org",
                        "plugins.gradle.org: nodename nor servname provided, or not known",
                        "plugins.gradle.org: Temporary failure in name resolution",
                        "plugins.gradle.org: Name or service not known", "No such host is known (plugins.gradle.org)"):
            with self.subTest(wording=wording):
                self.assertTrue(self._classify(base.replace("could not resolve plugin artifact", "x") + wording))

    def test_a_dependency_verification_failure_is_never_retried(self):
        self.assertFalse(self._classify(self.S40_JVM_FAILURE + "Dependency verification failed for configuration\n"))

    def test_other_failures_and_successes_are_never_retried(self):
        self.assertFalse(self._classify("FAILURE: Build failed with an exception.\nCompilation error\n"))
        self.assertFalse(self._classify("could not resolve plugin artifact\nBUILD SUCCESSFUL\n"))

    def test_only_the_current_attempt_is_classified(self):
        self.assertFalse(self._classify("FAILURE: Build failed\nCompilation error\n", offset_text=self.S40_JVM_FAILURE))
        self.assertTrue(self._classify(self.S40_JVM_FAILURE, offset_text="> Task :x\nFAILURE: Build failed\n"))

    def test_resolution_retries_are_bounded_and_back_off_for_minutes(self):
        delays = reuse._RUNTIME_PHASE_RESOLUTION_DELAYS_SECONDS
        self.assertEqual(len(delays) + 1, reuse._RUNTIME_PHASE_RESOLUTION_ATTEMPTS)
        self.assertEqual(4, reuse._RUNTIME_PHASE_RESOLUTION_ATTEMPTS)
        # S42: a refusal outlasted three attempts within two minutes; the backoff now spans minutes.
        self.assertEqual(list(delays), sorted(delays))
        self.assertGreaterEqual(delays[0], 60)
        self.assertGreaterEqual(sum(delays), 8 * 60)
        # Bounded: the waits stay far below the phase bound.
        self.assertLessEqual(sum(delays), 15 * 60)
        self.assertLess(sum(delays), reuse._RUNTIME_PHASE_TIMEOUT_SECONDS / 4)

    def test_the_probe_asks_every_plugin_repository_for_the_marker_gradle_hides(self):
        urls = reuse._resolution_probe_urls(self.S40_JVM_FAILURE)
        path = ("org/gradle/kotlin/kotlin-dsl/org.gradle.kotlin.kotlin-dsl.gradle.plugin/6.7.3/"
                "org.gradle.kotlin.kotlin-dsl.gradle.plugin-6.7.3.pom")
        self.assertEqual(["https://repo.maven.apache.org/maven2/" + path, "https://plugins.gradle.org/m2/" + path], urls)
        fetch = "Could not GET 'https://plugins.gradle.org/m2/a/b/1/b-1.pom'. Received status code 429\n"
        self.assertIn("https://plugins.gradle.org/m2/a/b/1/b-1.pom", reuse._resolution_probe_urls(fetch))
        self.assertEqual([], reuse._resolution_probe_urls("Could not GET 'http://insecure/x'\nFAILURE"))
        many = "".join(f"Could not GET 'https://h/{i}'\n" for i in range(20))
        self.assertEqual(reuse._RESOLUTION_PROBE_LIMIT, len(reuse._resolution_probe_urls(many)))

    def test_the_probe_reports_each_answer_and_never_raises_or_starts_a_workflow_command(self):
        import urllib.error
        from email.message import Message

        class Response:
            status = 200
            def geturl(self): return "https://cdn.example/x.pom"
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Opener:
            def __init__(self): self.calls = []
            def open(self, request, timeout):
                self.calls.append((request.get_method(), request.full_url, timeout))
                if "maven2" in request.full_url:
                    headers = Message(); headers["Retry-After"] = "120"
                    raise urllib.error.HTTPError(request.full_url, 429, "Too Many", headers, None)
                if "gradle.org" in request.full_url:
                    return Response()
                raise TimeoutError("::error::forged")

        text = self.S40_JVM_FAILURE + "Could not GET 'https://other.example/y.pom'\n"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            path.write_text("> Task :old\n" + text)
            opener, stderr = Opener(), io.StringIO()
            with contextlib.redirect_stderr(stderr):
                refused = reuse._probe_resolution_failure(path, len("> Task :old\n"), opener=opener)
                missing = reuse._probe_resolution_failure(Path(temporary) / "missing.log", 0, opener=opener)
        self.assertEqual((True, False), (refused, missing))
        lines = stderr.getvalue().splitlines()
        self.assertTrue(all(method == "HEAD" and timeout == 20 for method, _, timeout in opener.calls))
        self.assertEqual(3, len(opener.calls))
        self.assertTrue(all(line.startswith("runtime-phase: ") for line in lines), lines)
        self.assertIn("-> HTTP 429 Retry-After='120'", lines[0])
        self.assertIn("-> 200 via cdn.example", lines[1])
        self.assertIn("-> TimeoutError: '::error::forged'", lines[2])
        self.assertEqual("runtime-phase: resolution probe failed: FileNotFoundError", lines[3])

    def _probe(self, answers):
        """Probe S40_JVM_FAILURE with a fake opener answering each URL host by ``answers``."""
        import urllib.error

        class Response:
            status = 200
            def geturl(self): return "https://x.example/x.pom"
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Opener:
            def open(self, request, timeout):
                code = next(code for host, code in answers.items() if host in request.full_url)
                if code == 200:
                    return Response()
                raise urllib.error.HTTPError(request.full_url, code, "x", None, None)

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            path.write_text(self.S40_JVM_FAILURE)
            with contextlib.redirect_stderr(io.StringIO()):
                return reuse._probe_resolution_failure(path, 0, opener=Opener())

    def test_only_a_maven_central_refusal_engages_the_mirror(self):
        central, portal = "repo.maven.apache.org", "plugins.gradle.org"
        for code in (429, 500, 502, 503, 504):
            self.assertTrue(self._probe({central: code, portal: 200}), code)
        for answers in ({central: 404, portal: 200}, {central: 200, portal: 429}, {central: 403, portal: 200},
                        {central: 200, portal: 200}):
            self.assertFalse(self._probe(answers), answers)

    S92_MISSING = """FAILURE: Build failed with an exception.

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

    def test_s92_a_module_missing_at_maven_central_engages_the_mirror_whatever_the_probe_sees(self):
        # S92 (job 151575931193): Central's edge answered 404 to one runner for ~10 min; four attempts all asked it.
        urls = reuse._resolution_probe_urls(self.S92_MISSING)
        self.assertEqual(["https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib-jdk8/1.8.21/"
                          "kotlin-stdlib-jdk8-1.8.21.pom", "https://plugins.gradle.org/m2/org/jetbrains/kotlin/"
                          "kotlin-stdlib-jdk8/1.8.21/kotlin-stdlib-jdk8-1.8.21.pom"], urls)
        import urllib.error

        class Response:
            status = 200
            def geturl(self): return "https://repo.maven.apache.org/x.pom"
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Opener:
            def __init__(self, code): self.code = code
            def open(self, request, timeout):
                if self.code == 200:
                    return Response()
                raise urllib.error.HTTPError(request.full_url, self.code, "x", None, None)

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            for text, expected in ((self.S92_MISSING, True),
                                   (self.S92_MISSING.replace("repo.maven.apache.org", "example.org"), False)):
                path.write_text(text)
                for code in (200, 404):
                    with self.subTest(text=text[200:260], code=code):
                        stderr = io.StringIO()
                        with contextlib.redirect_stderr(stderr):
                            self.assertIs(expected, reuse._probe_resolution_failure(path, 0, opener=Opener(code)))
                        lines = stderr.getvalue().splitlines()
                        self.assertTrue(all(line.startswith("runtime-phase: ") for line in lines), lines)
                        self.assertEqual(expected, "runtime-phase: Gradle reported a module missing at Maven Central"
                                         in lines)
                        self.assertEqual(2, sum(" -> " in line for line in lines))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            path.write_text(self.S92_MISSING)
            self.assertTrue(reuse._transient_resolution_failure(path, 0))

    # S94 (job 151720846062): the exact wording Gradle 9.7.1 used for the build-logic buildscript classpath.
    S94_MISSING = """FAILURE: Build failed with an exception.

* What went wrong:
A problem occurred configuring project ':build-logic'.
> Could not resolve all artifacts for configuration 'classpath'.
   > Could not find org.jetbrains.kotlin:kotlin-stdlib:2.4.0.
     Searched in the following locations:
       - https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/2.4.0/kotlin-stdlib-2.4.0.pom
       - https://plugins.gradle.org/m2/org/jetbrains/kotlin/kotlin-stdlib/2.4.0/kotlin-stdlib-2.4.0.pom
     Required by:
         buildscript of project ':build-logic'
"""

    def test_s94_a_missing_module_is_retried_through_the_mirror_whatever_wording_encloses_it(self):
        class Response:
            status = 200
            def geturl(self): return "https://repo.maven.apache.org/x.pom"
            def __enter__(self): return self
            def __exit__(self, *args): return False

        class Opener:
            def __init__(self, code): self.code = code
            def open(self, request, timeout): return Response()

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gradle.log"
            for wording in ("Could not resolve all artifacts for configuration 'classpath'.",
                            "Could not resolve all task dependencies for configuration ':x'.",
                            "Some wording a future Gradle may use."):
                with self.subTest(wording=wording):
                    path.write_text(self.S94_MISSING.replace(
                        "Could not resolve all artifacts for configuration 'classpath'.", wording))
                    self.assertTrue(reuse._transient_resolution_failure(path, 0))
                    with contextlib.redirect_stderr(io.StringIO()) as stderr:
                        self.assertTrue(reuse._probe_resolution_failure(path, 0, opener=Opener(200)))
                    self.assertIn("runtime-phase: Gradle reported a module missing at Maven Central",
                                  stderr.getvalue().splitlines())
            # The guards still win: no retry once a product task ran, tests failed, or verification refused.
            for extra in ("> Task :runtime:compileKotlin FAILED\n", "3 tests completed, 1 failed\n",
                          "Dependency verification failed for configuration ':classpath'\n"):
                with self.subTest(extra=extra):
                    path.write_text(extra + self.S94_MISSING)
                    self.assertFalse(reuse._transient_resolution_failure(path, 0))

    def test_every_wrapper_wording_gradle_uses_for_an_unresolved_configuration_is_a_marker(self):
        for kind in ("files", "dependencies", "artifacts"):
            self.assertIn(f"Could not resolve all {kind} for configuration", reuse._TRANSIENT_RESOLUTION_MARKERS)

    def test_windows_mirror_passes_the_init_script_to_gradle_after_the_wrapper_jar(self):
        command = reuse._runtime_worker_command(Path("gradlew.bat"), {},
            {"JAVA_HOME": r"C:\Java", "CODEX_AGENT_VERIFIED_DEPENDENCY_FETCH": "true"},
            init_script="native.init.gradle", platform_name="nt")
        with tempfile.TemporaryDirectory() as temporary:
            mirrored = reuse._with_maven_central_mirror(command, temporary)
            self.assertEqual(command[:6], mirrored[:6])
            self.assertEqual(["-I", str(Path(temporary) / "maven-central-mirror.init.gradle")], mirrored[6:8])
            self.assertEqual(command[6:], mirrored[8:])

    def test_the_mirror_init_redirects_only_maven_central_and_only_for_a_strictly_verified_fetch(self):
        command = ["gradlew", "--dependency-verification=strict", "--no-daemon", "-p", "runtime", "ciProductPhase"]
        with tempfile.TemporaryDirectory() as temporary:
            mirrored = reuse._with_maven_central_mirror(command, temporary)
            script = Path(temporary) / "maven-central-mirror.init.gradle"
            self.assertEqual(["gradlew", "-I", str(script), *command[1:]], mirrored)
            text = script.read_text()
            with self.assertRaises(FileExistsError):
                reuse._with_maven_central_mirror(command, temporary)
        self.assertIn("def central = 'https://repo.maven.apache.org/maven2'", text)
        self.assertIn("def mirror = new URI('https://maven-central.storage-download.googleapis.com/maven2/')", text)
        for hook in ("settings.pluginManagement.repositories", "settings.dependencyResolutionManagement.repositories",
                     "settings.buildscript.repositories", "project.repositories", "project.buildscript.repositories"):
            self.assertIn(f"redirect({hook})", text)
        self.assertEqual(1, text.count("repository.url = mirror"))
        for offline in (["gradlew", "--offline", "ciProductPhase"], ["gradlew", "ciProductPhase"]):
            with tempfile.TemporaryDirectory() as temporary, self.assertRaisesRegex(ValueError, "strictly verified"):
                reuse._with_maven_central_mirror(offline, temporary)
            self.assertFalse((Path(temporary) / "maven-central-mirror.init.gradle").exists())

    def test_the_retry_loop_switches_to_the_mirror_once_after_a_central_refusal(self):
        source = (Path(reuse.__file__)).read_text()
        loop = source[source.index("central_refused = _probe_resolution_failure(log_path, attempt_start)"):]
        loop = loop[:loop.index("time.sleep(delay)")]
        self.assertIn('"--dependency-verification=strict" in command', loop)
        self.assertIn('not any(part.endswith("maven-central-mirror.init.gradle") for part in command)', loop)
        self.assertIn("package_scope.enter_context(", loop)

if __name__ == "__main__":
    unittest.main()
