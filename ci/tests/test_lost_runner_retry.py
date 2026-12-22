import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))

import product_reuse as products
from sdk_native_continuation import acquired_requests, lost_rows, never_acquired, select_native_state

# Observed 2026-12-16, run 49822953741, job 153565815128: GitHub found no machine.
LOST = {"status": "completed", "conclusion": "cancelled", "runner_id": 0, "runner_name": "",
        "runner_group_id": 0, "steps": [], "labels": ["macos-26"], "run_attempt": 1}
RAN = {"status": "completed", "conclusion": "success", "runner_id": 7, "runner_name": "GitHub Actions 7",
       "steps": [{"name": "Set up job"}]}
KEY = "sha256:" + "a" * 64
ROW = {"product": "sdk", "component": "cpp", "phase": "validation", "target": "macos-arm64",
       "buildKey": KEY, "runner": "macos-26"}
NAME = "product-validation / sdk-cpp-validation-macos-arm64"
WORKFLOW = (ROOT / ".github/workflows/product-validation.yml").read_text()


def job(number, base, **changes):
    return {**base, "id": number, "name": NAME, **changes}


class LostRunnerRetryTest(unittest.TestCase):
    def test_only_a_job_without_machine_and_steps_counts_as_lost(self):
        self.assertTrue(never_acquired(job(1, LOST)))
        for changes in ({"steps": [{"name": "Set up job"}]}, {"runner_id": 7}, {"runner_name": "x"},
                        {"conclusion": "failure"}, {"conclusion": "success"}, {"status": "in_progress"}):
            self.assertFalse(never_acquired(job(1, LOST, **changes)), changes)

    def test_a_repeated_request_resolves_to_the_job_that_ran(self):
        lost, ran = job(1, LOST), job(2, RAN)
        for jobs in ([lost, ran], [ran, lost]):
            self.assertEqual([ran], products._matching_ci_jobs(jobs, NAME, expected_build_key=KEY))
        self.assertEqual([lost], products._matching_ci_jobs([lost], NAME))
        self.assertEqual(1, len(products._matching_ci_jobs([lost, job(3, LOST)], NAME)))

    def test_two_jobs_that_ran_stay_ambiguous(self):
        failed = job(1, RAN, conclusion="failure")
        cancelled = job(1, RAN, conclusion="cancelled")
        for first in (failed, cancelled, job(1, RAN)):
            self.assertEqual(2, len(products._matching_ci_jobs([first, job(2, RAN)], NAME)))
        self.assertEqual(2, len(acquired_requests([failed, job(2, RAN), job(3, LOST)])))

    def test_only_lost_rows_are_requested_again(self):
        other = {**ROW, "component": "rust"}
        failed = job(2, RAN, conclusion="failure", name=NAME.replace("cpp", "rust"))
        matrix = {"include": [ROW, other]}
        self.assertEqual({"include": [ROW]}, lost_rows(matrix, [job(1, LOST), failed]))
        self.assertEqual({"include": []}, lost_rows(matrix, [job(1, LOST), job(3, RAN), failed]))
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            lost_rows(matrix, [job(1, LOST)])

    def needs(self, worker, *retries):
        locator = {"artifact_id": "41", "artifact_digest": KEY, "state_wave": "0", "sdk_state_wave": "5"}
        done = lambda result, **outputs: {"result": result, "outputs": outputs}
        value = {"sdk-ios-packages": done("success", sdk_workers_required="true", **locator),
                 "sdk-native-validation": done(worker),
                 "sdk-collect-7": done("success", wave_failed="false", artifact_id="42", artifact_digest=KEY)}
        for number, result in enumerate(retries, 1):
            value[f"sdk-native-validation-retry-{number}"] = done(result)
        return value

    def test_the_stage_continues_only_after_a_successful_repeat(self):
        for case in (("success", "skipped", "skipped"), ("cancelled", "success", "skipped"),
                     ("cancelled", "cancelled", "success"), ("abandoned", "success", "skipped"),
                     ("abandoned", "abandoned", "success"), ("abandoned", "cancelled", "success")):
            self.assertEqual("42", select_native_state(self.needs(*case), stage="validation")["artifact_id"])
        for case in (("cancelled", "skipped", "skipped"), ("cancelled", "cancelled", "cancelled"),
                     ("cancelled", "failure", "success"), ("failure", "success", "skipped"),
                     ("abandoned", "skipped", "skipped"), ("abandoned", "abandoned", "abandoned"),
                     ("abandoned", "failure", "success"), ("success", "abandoned", "success"),
                     ("success", "success", "skipped")):
            with self.assertRaises(ValueError, msg=case):
                select_native_state(self.needs(*case), stage="validation")

    def test_a_repeat_never_hides_an_incomplete_collection(self):
        needs = self.needs("cancelled", "success", "skipped")
        needs["sdk-collect-7"]["outputs"]["wave_failed"] = "true"
        with self.assertRaisesRegex(ValueError, "incomplete siblings"):
            select_native_state(needs, stage="validation")

    def test_core_workers_are_found_under_their_child_workflow_name(self):
        row = {**ROW, "component": "sdk-core", "target": "ios-arm64"}
        lost = job(1, LOST, name="product-validation / sdk-core-validation-wave / sdk-core-validation-ios-arm64")
        self.assertEqual({"include": [row]}, lost_rows({"include": [row]}, [lost],
            prefix="product-validation / sdk-core-validation-wave / "))

    def test_attempt_observers_can_survive_one_transient_get_outage(self):
        # One page can take every backoff plus one socket timeout per request.
        delays = products._TRANSIENT_GET_DELAYS
        seconds = sum(delays) + 60 * (len(delays) + 1)
        count = 0
        for file in ("product-validation", "sdk-core-binary-validation", "sdk-core-validation"):
            text = (ROOT / f".github/workflows/{file}.yml").read_text()
            for name, minutes in re.findall(r"^  (sdk-[\w-]+-lost-[12]):\n(?:(?:    .*|)\n)*?    timeout-minutes: (\d+)$",
                                            text, re.M):
                with self.subTest(name=name):
                    self.assertGreater(60 * int(minutes), seconds + 120)  # checkout retry
                count += 1
        self.assertEqual(10, count)
        proof = WORKFLOW.split("      - id: recovery\n", 1)[1].split("      - id:", 1)[0]
        self.assertGreater(60 * int(re.search(r"timeout-minutes: (\d+)", proof)[1]), seconds)

    def test_every_repeated_stage_shares_its_workers_steps_name_and_consumers(self):
        stages = {
            "product-validation": {
                "sdk-native-validation": ("sdk-collect-7", "sdk-native-validation-result"),
                "sdk-ios-validation": ("sdk-ios-validation-outcome", "sdk-collect-9", "sdk-ios-validation-result"),
                "sdk-ios-metadata": ("sdk-collect-10", "sdk-ios-metadata-result")},
            "sdk-core-binary-validation": {"sdk-core-binary": ("sdk-collect-11", "sdk-core-binary-result")},
            "sdk-core-validation": {"sdk-core-validation": ("sdk-collect-13", "sdk-core-validation-result")}}
        for path, workers in stages.items():
            text = (ROOT / f".github/workflows/{path}.yml").read_text()
            jobs = dict(re.findall(r"(?ms)^  ([a-z][a-z0-9-]+):\n(.*?)(?=^  [a-z#][^\n]*\n|\Z)", text))
            field = lambda name, key: re.search(rf"(?m)^    {key}: (.*)$", jobs[name])[1]
            parents = lambda name: field(name, "needs").strip("[]").split(", ")
            for worker, consumers in workers.items():
                anchor = re.search(r"(?m)^    steps: &(\S+)$", jobs[worker])[1]
                for number in "12":
                    retry, lost = f"{worker}-retry-{number}", f"{worker}-lost-{number}"
                    if worker == "sdk-core-binary":
                        self.assertEqual("sdk-core-binary-${{ matrix.target }}", field(retry, "name"))
                        self.assertEqual(field(worker, "name"), field(retry, "name").replace("${{ matrix.target }}", "common"))
                    else:
                        self.assertEqual(field(worker, "name"), field(retry, "name"))
                    for key in ("timeout-minutes", "runs-on"):
                        self.assertEqual(field(worker, key), field(retry, key))
                    self.assertEqual("*" + anchor, field(retry, "steps"))
                    self.assertEqual(parents(worker) + [lost], parents(retry))
                    self.assertIn(worker, parents(lost))
                    for consumer in consumers:
                        self.assertIn(retry, parents(consumer))

    def test_a_recovered_child_workflow_counts_as_successful_only_with_its_result(self):
        # Probe run 49880904305: GitHub calls the child "cancelled" after a recovered worker, outputs intact.
        # That probe cancelled its worker. A worker without a machine gives "abandoned" (see below).
        for wave in ("sdk-core-binary-wave", "sdk-core-validation-wave"):
            recovered = (f"(needs.{wave}.result == 'cancelled' || needs.{wave}.result == 'abandoned') && "
                         f"needs.{wave}.outputs.artifact_id != ''")
            for line in WORKFLOW.splitlines():
                if f"needs.{wave}.result == 'success'" in line:
                    self.assertIn(f"(needs.{wave}.result == 'success' || {recovered})", line)
                if f"toJSON(needs.{wave})" in line:
                    self.assertIn(recovered, line)

    def test_every_condition_on_a_cancelled_job_also_covers_an_abandoned_one(self):
        # Observed 2026-12-21 and 22 in runs 50779468604, 50956999053 and 50990165274: the jobs API calls a job
        # that never got a machine "cancelled", but its dependants read needs.<job>.result as "abandoned".
        paired = (r"(needs\.[\w-]+\.result) == 'cancelled' \|\| \1 == 'abandoned'",
                  r"!contains\(needs\.\*\.result, 'cancelled'\) && !contains\(needs\.\*\.result, 'abandoned'\)",
                  r"in \('failure', 'cancelled', 'abandoned'\)", r"grep -Eq 'failure\|cancelled\|abandoned'")
        count = 0
        for path in sorted((ROOT / ".github").rglob("*.yml")):
            text = path.read_text()
            for pattern in paired:
                text, found = re.subn(pattern, "", text)
                count += found
            for line in text.splitlines():
                self.assertNotRegex(line, r"'(?:[a-z|]*\|)?(?:cancelled|abandoned)(?:\|[a-z|]*)?'", path.name)
        self.assertGreater(count, 50)


if __name__ == "__main__":
    unittest.main()
