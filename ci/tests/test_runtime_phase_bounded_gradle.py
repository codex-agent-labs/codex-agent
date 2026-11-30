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
        self.assertEqual(45 * 60, reuse._RUNTIME_PHASE_TIMEOUT_SECONDS)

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

if __name__ == "__main__":
    unittest.main()
