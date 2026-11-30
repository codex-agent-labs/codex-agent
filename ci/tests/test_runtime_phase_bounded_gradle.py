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

    def test_a_failure_after_any_task_ran_is_never_retried(self):
        self.assertFalse(self._classify("> Task :build-logic:compileKotlin\n" + self.S40_JVM_FAILURE))

    def test_a_dependency_verification_failure_is_never_retried(self):
        self.assertFalse(self._classify(self.S40_JVM_FAILURE + "Dependency verification failed for configuration\n"))

    def test_other_failures_and_successes_are_never_retried(self):
        self.assertFalse(self._classify("FAILURE: Build failed with an exception.\nCompilation error\n"))
        self.assertFalse(self._classify("could not resolve plugin artifact\nBUILD SUCCESSFUL\n"))

    def test_only_the_current_attempt_is_classified(self):
        self.assertFalse(self._classify("FAILURE: Build failed\nCompilation error\n", offset_text=self.S40_JVM_FAILURE))
        self.assertTrue(self._classify(self.S40_JVM_FAILURE, offset_text="> Task :x\nFAILURE: Build failed\n"))

    def test_resolution_retries_are_bounded(self):
        self.assertEqual(3, reuse._RUNTIME_PHASE_RESOLUTION_ATTEMPTS)
        self.assertLessEqual(reuse._RUNTIME_PHASE_RESOLUTION_DELAY_SECONDS * 3, 120)

if __name__ == "__main__":
    unittest.main()
