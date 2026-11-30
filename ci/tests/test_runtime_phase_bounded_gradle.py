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


if __name__ == "__main__":
    unittest.main()
