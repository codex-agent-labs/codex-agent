import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def restore_script() -> str:
    action = (ROOT / ".github/actions/run-ci-lane/action.yml").read_text(encoding="utf-8")
    start = action.index("        # A production stage that writes no files")
    end = action.index("    - name: Provision the pinned C# inspector compiler")
    return "\n".join(line[8:] for line in action[start:end].splitlines())


class ProductionRestoreTest(unittest.TestCase):
    def run_restore(self, *, artifacts, payload):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            production = work / "build/ci/reuse/production"
            production.mkdir(parents=True)
            (production / "lane-receipt.json").write_text(json.dumps({"artifacts": artifacts}))
            if payload:
                (production / "payload/out").mkdir(parents=True)
                (production / "payload/out/a.txt").write_text("a")
            env = {"GITHUB_ENV": str(work / "env"), "GITHUB_WORKSPACE": str(work), "PATH": "/usr/bin:/bin"}
            result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", restore_script()], cwd=work, env=env,
                                    capture_output=True, text=True)
            return result.returncode, (work / "out/a.txt").is_file(), result.stderr

    def test_payload_is_copied_into_the_checkout(self):
        self.assertEqual((0, True), self.run_restore(artifacts=[{"relativePath": "payload/out/a.txt"}], payload=True)[:2])

    def test_production_without_files_restores_nothing(self):
        self.assertEqual((0, False), self.run_restore(artifacts=[], payload=False)[:2])

    def test_missing_payload_fails_when_the_receipt_lists_artifacts(self):
        code, copied, stderr = self.run_restore(artifacts=[{"relativePath": "payload/out/a.txt"}], payload=False)
        self.assertNotEqual(0, code)
        self.assertIn("lists artifacts but restored no payload", stderr)

    def test_restore_runs_only_after_a_reused_production(self):
        action = (ROOT / ".github/actions/run-ci-lane/action.yml").read_text(encoding="utf-8")
        step = action[:action.index("        # A production stage that writes no files")].rsplit("    - if:", 1)[1]
        self.assertIn("steps.production.outputs.reused == 'true'", step)
        self.assertTrue(re.search(r"inputs\.production-prepared != 'true'", step))


if __name__ == "__main__":
    unittest.main()
