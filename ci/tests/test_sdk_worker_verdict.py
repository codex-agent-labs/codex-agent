"""Check the runner protocol without starting a Gradle build."""
from pathlib import Path
import os
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch
from ci.tests.test_sdk_gradle_dependency_seed import CENTRAL_429, VERIFICATION, bootstrap

WORKERS = ("native-metadata","ios-validation","ios-metadata","core-maven","core-validation",
           "core-metadata","android-maven","android-validation","android-metadata")

class WorkerVerdictTest(unittest.TestCase):
    def test_markers_and_outcomes(self):
        for worker in WORKERS:
            action=(Path(__file__).resolve().parents[2]/".github/actions"/f"sdk-{worker}-worker"/"action.yml").read_text()
            execute=action.split("    - id: execute\n",1)[1].split("    - ",1)[0]
            marker=next(line.strip() for line in execute.splitlines() if "verdict-started" in line)
            self.assertLess(execute.index(marker),execute.index("python3 -B"))
            key="sha256:"+"a"*64
            out=subprocess.check_output(["bash","-ec",marker],env=dict(os.environ,BUILD_KEY=key),text=True)
            self.assertEqual("verdict-started "+key+"\n",out)
            self.assertEqual(1,action.count("worker-ended"))
            self.assertIn("steps.worker_setup.outcome",action)
            self.assertIn("steps.execute.outcome",action)
            self.assertIn("steps.identity.outcome",action)

    def test_qualified_maven_worker_exposes_only_confirmed_transport_exit_to_runner(self):
        root = Path(__file__).resolve().parents[2] / ".github/actions"
        action = (root / "sdk-core-maven-worker/action.yml").read_text()
        report = action.split("    - name: Report the failed worker stage", 1)[1]
        script = textwrap.dedent(report.split("      run: |\n", 1)[1])
        for fetch, status, expected in (("transport", "75", 75), ("none", "75", 0), ("transport", "", 0)):
            env = dict(os.environ, KEY="sha256:"+"a"*64, IDENTITY="success", SETUP="success", ANDROID="skipped",
                       SEED="skipped", FETCH=fetch, FETCH_EXIT=status, EXECUTION="failure", RETRY="skipped")
            result = subprocess.run(["bash", "-ec", script], env=env, text=True, capture_output=True)
            self.assertEqual(expected, result.returncode, result.stderr)
            self.assertIn(f"skipped skipped {fetch} failure skipped", result.stdout)
        self.assertIn("steps.execute.outputs.fetch_exit", report)
        self.assertIn("fetch_exit=75", action.split("if error.returncode == 75:", 1)[1].split("raise", 1)[0])
        adapter = (root / "hydrated-evidence-cache/action.yml").read_text()
        for field in ("fetch", "fetch_exit"):
            self.assertIn(f"\n  {field}:\n", adapter)

    def test_secondary_diagnostics_failure_cannot_be_hidden_by_upload_failure(self):
        action=(Path(__file__).resolve().parents[2]/".github/actions/sdk-native-metadata-worker/action.yml").read_text()
        self.assertIn("id: worker_diagnostics",action)
        self.assertIn("steps.worker_diagnostics.outcome == 'success' && steps.identity.outcome",action)

    def test_fetch_marker_only_on_definite_exhaustion(self):
        from ci.tests.test_sdk_gradle_dependency_seed import StrictOnlineSeedTest
        fixture=StrictOnlineSeedTest()
        self.addCleanup(fixture.doCleanups)
        for attempts, eligible in (([CENTRAL_429]*30, True),([VERIFICATION+CENTRAL_429], False),
                                   (["unknown"]+[CENTRAL_429]*30, False),
                                   ([CENTRAL_429,"There were failing tests\n"+CENTRAL_429], False)):
            *_,error,stderr,_=fixture.run_seed(attempts)
            self.assertIsNotNone(error)
            self.assertEqual(eligible,isinstance(error,bootstrap.FetchExhausted))
            with tempfile.TemporaryDirectory() as folder:
                output=Path(folder)/'output'
                key='sha256:'+'a'*64
                with patch.object(bootstrap,'prepare_core_consumer_dependencies',side_effect=error), \
                        patch.dict(os.environ,BUILD_KEY=key,GITHUB_OUTPUT=str(output)), patch('sys.stderr',__import__('io').StringIO()) as log:
                    args='--request foo --repository foo --revision foo --target ios --destination tmp'.split()
                    if eligible:
                        self.assertEqual(75,bootstrap.main(args))
                        self.assertIn("fetch-exhausted "+key+"\n",log.getvalue())
                        self.assertEqual("fetch=transport\n",output.read_text())
                    else:
                        with self.assertRaises(ValueError):
                            bootstrap.main(args)
                        self.assertNotIn("fetch-exhausted",log.getvalue())
                        self.assertFalse(output.exists())
