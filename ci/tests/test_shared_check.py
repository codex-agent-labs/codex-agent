"""Product jobs read one authorization result, and that result is exactly its three terms."""
import itertools
import re
import unittest
from pathlib import Path

from ci.tests.shared_check import AUTHORIZED, EVENT, NOT_ACCEPTANCE_ONLY, REMOTE, expand
from ci.tests.test_workflow_job_status_gates import _Evaluator, _jobs, _truthy

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/product-validation.yml"
# These need only two of the three terms, or run in acceptance-only mode by design.
OWN_TERMS = {"workflow-build-logic", "contract-validation", "product-resume", "sdk-completion-full-reuse",
             "sdk-parity"}


class SharedCheckTest(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.jobs = _jobs(self.text)

    def test_the_result_is_true_only_when_all_three_terms_hold(self):
        [expression] = re.findall(r"(?m)^      product_work_authorized: \$\{\{ (.*) \}\}$", self.text)
        for event, remote, acceptance in itertools.product(("true", "false", ""), ("true", "false", ""), (True, False)):
            with self.subTest(event=event, remote=remote, acceptance=acceptance):
                value = _Evaluator(expression, {
                    "steps.event-authorization.outputs.authorized": event,
                    "steps.impact.outputs.remote_build_authorized": remote,
                    "inputs.fullReuseAcceptanceOnly": acceptance}).evaluate()
                self.assertIs(event == remote == "true" and not acceptance, value)
        plan = self.text.split("\n  plan:\n", 1)[1].split("\n    steps:\n", 1)[0]
        for line in ("event_authorized: ${{ steps.event-authorization.outputs.authorized }}",
                     "remote_build_authorized: ${{ steps.impact.outputs.remote_build_authorized }}"):
            self.assertIn("      " + line + "\n", plan)

    def test_each_reader_waits_for_plan_and_is_stopped_by_a_missing_result(self):
        readers = {name: job for name, job in self.jobs.items() if AUTHORIZED in (job["if"] or "")}
        self.assertEqual(88, len(readers))
        for name, job in readers.items():
            with self.subTest(name):
                self.assertIn("plan", job["needs"])
                self.assertEqual(1, job["if"].count(AUTHORIZED))
                for result in ("", "false"):
                    value = _Evaluator(job["if"], {"needs.plan.outputs.product_work_authorized": result}).evaluate()
                    self.assertFalse(_truthy(value) if isinstance(value, (bool, str)) else value)

    def test_no_job_spells_the_three_terms_again(self):
        spelled = {name for name, job in self.jobs.items()
                   if EVENT in (job["if"] or "") and REMOTE in (job["if"] or "")}
        self.assertEqual(OWN_TERMS, spelled)

    def test_expansion_restores_the_terms_and_refuses_a_negation(self):
        self.assertEqual(f"a && {NOT_ACCEPTANCE_ONLY} && {EVENT} && {REMOTE} && b", expand(f"a && {AUTHORIZED} && b"))
        for text in ("!" + AUTHORIZED, "!(" + AUTHORIZED + ")"):
            with self.assertRaises(ValueError):
                expand(text)


if __name__ == "__main__":
    unittest.main()
