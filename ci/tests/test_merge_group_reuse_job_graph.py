"""A merge group that reuses a green PR validation runs only the reuse jobs.

When the plan reuses the identical tree's attested PR validation
(``validation_reused == 'true'``), the producers (product reuse, contract tooling,
SDK waves) are skipped by design. Any job with ``always()`` that does not also
check ``validation_reused`` then still starts, with no producer outputs, and fails
the merge group. The first PR-37 merge group (run 46213909387) failed that way:
``workflow-build-logic`` had no tooling, and eight ``sdk-*`` result jobs failed
their predecessor gates. The PR-31 merge group (45968501525) hit the same jobs.

This test evaluates every job-level ``if:`` of product-validation.yml with the
merge-group reuse plan outputs (three-valued, unknown everywhere else) and
requires that only the allowlisted reuse jobs can run.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_job_status_gates import (  # noqa: E402
    _MODE_INPUTS, _STATUS_FUNCTIONS, _UNKNOWN, _Evaluator, _jobs, _truthy,
)

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/product-validation.yml"

# The only jobs a reused merge group runs: the plan (which decides reuse), the
# ci/tests source checks, workflow-lint and the inner merge gate (which
# re-verifies the attested PR validation offline).
REUSE_JOBS = frozenset((
    "plan", "workflow-source-reuse", "workflow-source-shards", "workflow-source-checks",
    "workflow-source-record", "workflow-lint", "merge-gate",
))

# Jobs that needed the explicit gate (the 46213909387 failures plus the four
# jobs of the same class the evaluator found).
GATED_JOBS = (
    "workflow-build-logic", "sdk-csharp-binary-result", "sdk-native-packages", "sdk-ios-packages",
    "sdk-javascript-metadata-result", "sdk-native-validation-result", "sdk-native-result",
    "sdk-ios-validation-result", "sdk-ios-metadata-result", "sdk-collect-7", "sdk-checkpoint-7",
    "sdk-ios-validation-outcome", "sdk-apple-validation-attestation",
)


def _context(reused: str) -> dict[str, object]:
    context: dict[str, object] = {f"inputs.{name}": False for name in _MODE_INPUTS}
    context["github.event_name"] = "merge_group" if reused == "true" else "pull_request"
    for key, value in (("validation_reused", reused), ("validation_reuse_kind", "retained" if reused == "true" else ""),
                       ("event_authorized", "true"), ("remote_build_authorized", "true"),
                       ("product_work_authorized", "true")):
        context[f"needs.plan.outputs.{key}"] = value
    return context


def reused_merge_group_jobs(text: str, allow=REUSE_JOBS) -> dict[str, str]:
    """Map every job that may run in a reused merge group to 'run' or 'unexpected'."""
    jobs = _jobs(text)
    context = _context("true")
    state: dict[str, str] = {}

    def resolve(name: str) -> str:
        if name in state:
            return state[name]
        for parent in jobs[name]["needs"]:
            resolve(parent)
        local = dict(context)
        for parent in jobs[name]["needs"]:
            local[f"needs.{parent}.result"] = {"skip": "skipped", "run": "success"}.get(state[parent], _UNKNOWN)
        condition = jobs[name]["if"]
        own = True if condition is None else _Evaluator(condition, local).evaluate()
        implicit = condition is None or not _STATUS_FUNCTIONS.search(condition)
        if own is not _UNKNOWN and not _truthy(own):
            state[name] = "skip"
        elif implicit and any(state[parent] == "skip" for parent in jobs[name]["needs"]):
            state[name] = "skip"
        else:
            state[name] = "run" if name in allow else "unexpected"
        return state[name]

    for name in jobs:
        resolve(name)
    return {name: value for name, value in state.items() if value != "skip"}


class MergeGroupReuseJobGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_a_reused_merge_group_runs_exactly_the_reuse_jobs(self) -> None:
        running = reused_merge_group_jobs(self.text)
        self.assertEqual({}, {name: value for name, value in running.items() if value != "run"})
        self.assertEqual(REUSE_JOBS, frozenset(running))

    def test_the_gate_never_skips_the_jobs_on_a_fresh_validation(self) -> None:
        jobs = _jobs(self.text)
        for name in GATED_JOBS:
            with self.subTest(job=name):
                condition = jobs[name]["if"]
                self.assertIn("needs.plan.outputs.validation_reused != 'true'", condition)
                # Structural: with every other value unknown, reuse alone decides the skip. A gate
                # placed inside an || branch would evaluate unknown here instead of False.
                self.assertIs(False, _Evaluator(condition, {
                    "needs.plan.outputs.validation_reused": "true"}).evaluate())
                # Fresh validation (reused false) keeps the job's previous condition: the gate
                # itself never decides it, so the result is unknown or true, never False.
                for mode in ({}, *({f"inputs.{name}": True} for name in _MODE_INPUTS)):
                    context = {**_context("false"), **mode}
                    without = _Evaluator(condition.replace(
                        "needs.plan.outputs.validation_reused != 'true'", "true"), context).evaluate()
                    self.assertEqual(repr(without), repr(_Evaluator(condition, context).evaluate()))

    def test_workflow_lint_requires_build_logic_unless_validation_is_reused(self) -> None:
        self.assertIn(
            "BUILD_LOGIC_REQUIRED: ${{ needs.plan.outputs.event_authorized == 'true' && "
            "needs.plan.outputs.remote_build_authorized == 'true' && needs.plan.outputs.validation_reused != 'true' }}",
            self.text)
        self.assertIn('test "$BUILD_LOGIC_RESULT" = success\n          else\n'
                      '            test "$BUILD_LOGIC_RESULT" = skipped', self.text)

    def test_detector_flags_an_always_job_without_the_reuse_gate(self) -> None:
        workflow = """on: workflow_call
jobs:
  plan:
    if: always()
    runs-on: ubuntu-24.04
  merge-gate:
    if: always()
    needs: [plan, product, result]
    runs-on: ubuntu-24.04
  product:
    if: needs.plan.outputs.validation_reused != 'true'
    needs: [plan]
    runs-on: ubuntu-24.04
  result:
    if: always() && !cancelled() && needs.plan.outputs.event_authorized == 'true'
    needs: [plan, product]
    runs-on: ubuntu-24.04
  implicit:
    needs: [plan, product]
    runs-on: ubuntu-24.04
"""
        allow = frozenset(("plan", "merge-gate"))
        self.assertEqual({"plan": "run", "merge-gate": "run", "result": "unexpected"},
                         reused_merge_group_jobs(workflow, allow))
        fixed = workflow.replace("needs.plan.outputs.event_authorized == 'true'",
                                 "needs.plan.outputs.event_authorized == 'true' && "
                                 "needs.plan.outputs.validation_reused != 'true'")
        self.assertEqual({"plan": "run", "merge-gate": "run"}, reused_merge_group_jobs(fixed, allow))


if __name__ == "__main__":
    unittest.main()
