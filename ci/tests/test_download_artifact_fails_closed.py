"""An artifact download named by an upstream job output must never widen to every run artifact (S46 apple/package)."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
DESKTOP_RUNTIME = ROOT / "runtime/build-logic/src/main/kotlin/codexagent.desktop-runtime.gradle.kts"


def _download_steps(text):
    steps, current = [], None
    for line in text.splitlines():
        if re.match(r"\s*- ", line):
            current = [line]
            steps.append(current)
        elif current is not None:
            current.append(line)
    return ["\n".join(step) for step in steps if "actions/download-artifact@" in step[0] or
            any("actions/download-artifact@" in line for line in step[:2])]


class DownloadArtifactFailsClosed(unittest.TestCase):
    def test_every_download_named_by_a_job_output_has_a_nonexistent_fallback(self):
        # download-artifact with an empty name downloads every artifact of the run instead of failing.
        offenders = []
        for workflow in sorted((ROOT / ".github/workflows").glob("*.yml")):
            for step in _download_steps(workflow.read_text()):
                for name in re.findall(r"^\s+name: (\$\{\{.*\}\})\s*$", step, re.M):
                    if "outputs." in name and "|| 'upstream-artifact-missing'" not in name:
                        offenders.append(f"{workflow.name}: {name}")
        self.assertEqual(offenders, [])

    def test_the_packaged_source_suite_gives_its_disabled_html_report_a_location(self):
        # KotlinNativeHostTest queries reports.html.outputLocation even when the report is not required.
        text = DESKTOP_RUNTIME.read_text()
        body = text[text.index("register<KotlinNativeHostTest>(suiteTask)"):]
        body = body[:body.index("\n        }\n")]
        self.assertIn("reports.html.required.set(false)", body)
        self.assertIn('reports.html.outputLocation.set(layout.buildDirectory.dir("reports/tests/$suiteTask"))', body)


if __name__ == "__main__":
    unittest.main()
