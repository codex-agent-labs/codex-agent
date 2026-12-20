"""Execute the saved fan-out scripts and the predicates consumed by GitHub."""
from copy import deepcopy
from itertools import combinations
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from ci.tests import test_sdk_family_advancement_replay as advanced
from ci.tests.test_sdk_native_continuation import locator
from ci.tests.test_sdk_recovery_wiring import evaluate, load_documents, ROOT

WORKFLOW = ROOT / ".github/workflows/product-validation.yml"
DECIDE = "sdk-family-decision"
JOIN = "sdk-family-join"
FAMILIES = ("javascript", "native", "ios", "core")
BRANCH = tuple("sdk-family-" + name for name in FAMILIES)


def check_graph(jobs):
    """The decision owns no code checkout or credentials. Projections may only read."""
    for worker in ("sdk-csharp-binary", "sdk-ios-package"):
        for name in (worker, worker + "-early"):
            job = jobs[name]
            if (job["permissions"] != {"contents": "read", "actions": "read"}
                    or set(job) & {"secrets", "environment", "uses", "continue-on-error"}):
                raise ValueError(name)
    for name in (DECIDE, *BRANCH, JOIN):
        job = jobs[name]
        if (job["permissions"] != ({} if name == DECIDE else {"contents": "read"})
                or set(job) - {"permissions", "runs-on", "timeout-minutes", "needs", "if", "outputs", "steps"}
                or job["runs-on"] != "ubuntu-24.04"
                or "secrets." in json.dumps(job)
                or "id-token" in json.dumps(job)):
            raise ValueError(name)
        want = ["plan", "sdk-plan"]
        if name != DECIDE:
            want.append(DECIDE)
            first = job["steps"][0]
            retry = job["steps"][2]
            if (retry.get("uses") != first.get("uses") or retry.get("with") != first.get("with")):
                raise ValueError(name)
            if (first.get("uses") != "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
                    or first["with"] != {"ref": "${{ fromJSON(toJSON(job)).workflow_sha }}",
                                         "persist-credentials": False, "fetch-depth": 1}):
                raise ValueError(name)
        if name == JOIN:
            want.extend(BRANCH)
        if (job["needs"] != want or len(job["steps"]) != (1 if name == DECIDE else 4)
                or "run" not in job["steps"][-1]
                or any("continue-on-error" in step for step in job["steps"][(0 if name == DECIDE else 1):])):
            raise ValueError(name)


class Decision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = load_documents([WORKFLOW])[0]["jobs"]

    def invoke(self, name, ctx, *, success=True):
        job = self.jobs[name]
        step = job["steps"][-1]
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "outputs"
            env = dict(os.environ, GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=work + "/summary",
                       GITHUB_RUN_ID="7", GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY=advanced.PLAN["repository"])
            for key, raw in step.get("env", {}).items():
                env[key] = str(evaluate(raw[3:-2], ctx) if raw.startswith("${{") else raw)
            result = subprocess.run(["bash", "-euo", "pipefail", "-c", step["run"]], env=env, cwd=ROOT,
                                    capture_output=True, text=True)
            if not success:
                self.assertNotEqual(0, result.returncode)
                return
            self.assertEqual(0, result.returncode, result.stderr)
            return dict(row.split("=", 1) for row in output.read_text().splitlines()) if output.exists() else {}

    def context(self, enabled="", unavailable=""):
        source = advanced.PLAN
        loc = locator("3", "0")
        decision = advanced.bound_frontier(advanced.PHASES["ios-binary"], loc)
        return dict(inputs=dict(sdkRecoveryOnly=True, sdkCheckpoints=True, fullReuseAcceptanceOnly=False),
                    github=dict(event_name="pull_request", run_id="7"),
                    vars=dict(SDK_PARALLEL_FAMILIES_ENABLED=enabled, SDK_PARALLEL_FAMILIES_UNAVAILABLE=unavailable),
                    needs={"plan": dict(result="success", outputs=dict(
                        event_authorized="true", remote_build_authorized="true",
                        validation_commit=source["validationCommit"], validation_tree=source["validationTree"],
                        publisher_sha=advanced.EXPECTED["workflowSha"], plan_id=advanced.EXPECTED["planId"])),
                        "sdk-plan": dict(result="success", outputs=dict(**loc, ios_validation_direct="false",
                            routing=json.dumps(decision, separators=(",", ":"))))})

    def test_decision_is_read_only_and_branches_are_siblings(self):
        check_graph(self.jobs)
        for name in (DECIDE, *BRANCH, JOIN):
            for field, value in (("permissions", {"id-token": "write"}), ("environment", "product-read"),
                                 ("uses", "./.github/workflows/reuse-qualification.yml"),
                                 ("secrets", "inherit"), ("needs", ["plan"])):
                jobs = deepcopy(self.jobs)
                jobs[name][field] = value
                with self.assertRaises(ValueError):
                    check_graph(jobs)
            if name != DECIDE:
                jobs = deepcopy(self.jobs)
                jobs[name]["steps"][0]["with"]["ref"] = "${{ github.sha }}"
                with self.assertRaises(ValueError):
                    check_graph(jobs)

    def test_no_additional_worker_authority(self):
        for worker in ("sdk-csharp-binary", "sdk-ios-package"):
            for name in (worker, worker + "-early"):
                for key, value in (("permissions", {"contents": "read", "actions": "read", "id-token": "write"}),
                                   ("permissions", {"contents": "write", "actions": "read"}),
                                   ("secrets", "inherit"), ("environment", "signing")):
                    jobs = deepcopy(self.jobs)
                    jobs[name][key] = value
                    with self.assertRaises(ValueError):
                        check_graph(jobs)

    def test_default_and_prelaunch_override(self):
        for enabled, off, expected in (("", "", "serial"), ("false", "false", "serial"),
                                       ("true", "true", "serial"), ("true", "", "parallel")):
            ctx = self.context(enabled, off)
            out = self.invoke(DECIDE, ctx)
            self.assertEqual(expected, out["mode"])
            ctx["needs"][DECIDE] = dict(result="success", outputs=out)
            ctx["vars"]["SDK_PARALLEL_FAMILIES_UNAVAILABLE"] = "true"
            for name in BRANCH:
                self.assertEqual(expected == "parallel", evaluate(self.jobs[name]["if"], ctx))
        for key in ("sdkCheckpoints", "sdkRecoveryOnly"):
            ctx = self.context("true")
            ctx["inputs"][key] = False
            self.assertEqual("serial", self.invoke(DECIDE, ctx)["mode"])
        self.invoke(DECIDE, self.context("tru"), success=False)

    def test_routing_inputs_stay_bound_and_failures_isolated(self):
        ctx = self.context("true")
        needs = ctx["needs"]
        needs[DECIDE] = dict(result="success", outputs=self.invoke(DECIDE, ctx))
        for name in BRANCH:
            needs[name] = dict(result="success", outputs=self.invoke(name, ctx))
        out = self.invoke(JOIN, ctx)
        for key in ("native", "ios"):
            self.assertEqual("true", out[key + "_required"])
            self.assertTrue(json.loads(out[key + "_matrix"])["include"])
        for pair in combinations(BRANCH, 2):
            changed = deepcopy(ctx)
            for name in pair:
                changed["needs"][name]["result"] = "failure"
            for name in set(BRANCH) - set(pair):
                self.assertTrue(evaluate(self.jobs[name]["if"], changed))
            self.invoke(JOIN, changed, success=False)
        for key in ("artifact_id", "artifact_digest", "routing"):
            changed = deepcopy(ctx)
            changed["needs"]["sdk-plan"]["outputs"][key] = "91"
            self.invoke(BRANCH[1], changed, success=False)
        for name in BRANCH:
            changed = deepcopy(ctx)
            changed["needs"][name]["outputs"]["digest"] = "0" * 64
            self.invoke(JOIN, changed, success=False)

    def test_worker_starts_only_after_one_positive_decision(self):
        for name in ("sdk-workers-1", "sdk-collect-1", "sdk-javascript"):
            self.assertIn(DECIDE, self.jobs[name]["needs"])
        for worker in ("sdk-csharp-binary", "sdk-ios-package"):
            early = self.jobs[worker+"-early"]
            late = self.jobs[worker]
            self.assertEqual(["plan", "sdk-plan", "sdk-inputs", DECIDE, JOIN], early["needs"])
            self.assertEqual(early["name"], late["name"])
            self.assertEqual({"actions": "read", "contents": "read"}, early["permissions"])
            self.assertEqual(early["permissions"], late["permissions"])
            parent = "sdk-native-packages" if worker == "sdk-ios-package" else "sdk-javascript-metadata-result"
            self.assertEqual(json.dumps(early["steps"]), json.dumps(late["steps"]).replace("needs."+parent+".", "needs.sdk-plan."))
            plan = worker + "-plan"
            for mode in ("serial", "parallel"):
                ctx = self.context()
                needs = ctx["needs"]
                ok = dict(result="success", outputs={})
                needs.update({DECIDE: dict(result="success", outputs=dict(mode=mode)),
                              "sdk-inputs": ok, parent: ok, JOIN: dict(result="success" if mode == "parallel" else "skipped",
                              outputs={"ios_required": "true", "native_required": "true"}),
                              plan: dict(result="success", outputs=dict(sdk_workers_required="true", mode=mode))})
                self.assertEqual(mode == "serial", evaluate(late["if"], ctx))
                self.assertEqual(mode == "parallel", evaluate(early["if"], ctx))
                for bad in ("cancelled","failure","skipped"):
                    needs[DECIDE]["result"] = bad
                    self.assertFalse(evaluate(early["if"], ctx))
                    self.assertFalse(evaluate(late["if"], ctx))

    def test_cumulative_reelection_must_match_early_plan_and_result(self):
        from ci import sdk_native_continuation as native
        from ci.tests.test_sdk_native_continuation import needs_for
        for stage, worker, family in (("ios-package", "sdk-ios-package", "ios"),
                                      ("csharp-binary", "sdk-csharp-binary", "native")):
            plan = worker + "-plan"
            for required in ("true", "false"):
                needs = needs_for(stage, required=required == "true")
                matrix = '{"include":[{"target":"original"}]}' if required == "true" else '{"include":[]}'
                needs[plan]["outputs"].update(sdk_matrix=matrix)
                expected = native.select_native_state(needs, stage=stage)
                needs[DECIDE] = dict(result="success", outputs=dict(mode="parallel"))
                needs[JOIN] = dict(result="success", outputs={family+"_required": required, family+"_matrix": matrix})
                needs[worker+"-early"] = needs[worker]
                needs[worker] = dict(result="skipped", outputs={})
                self.assertEqual(expected, native.select_native_state(needs, stage=stage))
                for job, result in ((worker, "success"), (worker+"-early", "failure"), (JOIN, "failure"),
                                    (DECIDE, "cancelled")):
                    changed = deepcopy(needs)
                    changed[job]["result"] = result
                    with self.assertRaises(ValueError):
                        native.select_native_state(changed, stage=stage)
                for key in ("sdk_matrix", "sdk_workers_required"):
                    changed = deepcopy(needs)
                    changed[plan]["outputs"][key] += "x"
                    with self.assertRaises(ValueError):
                        native.select_native_state(changed, stage=stage)

    def test_no_sdk_handoff_has_no_decision_or_projected_workers(self):
        from ci import sdk_native_continuation as native
        from ci.tests.test_sdk_native_continuation import needs_for
        for stage, worker in (("ios-package", "sdk-ios-package"), ("csharp-binary", "sdk-csharp-binary")):
            needs = needs_for(stage, state={})
            for name in (DECIDE, JOIN, worker+"-early", worker+"-plan"):
                needs[name] = dict(result="skipped", outputs={})
            self.assertFalse(any(native.select_native_state(needs, stage=stage).values()))
            for name in (DECIDE, JOIN, worker+"-early", worker+"-plan"):
                with self.subTest(stage=stage, name=name), self.assertRaises(ValueError):
                    native.select_native_state({**needs, name: dict(result="failure", outputs={})}, stage=stage)

    def test_collectors_wait_and_plans_refuse_changed_early_matrix(self):
        for worker, wave, result in (("sdk-csharp-binary", "19", "sdk-csharp-binary-result"),
                                     ("sdk-ios-package", "5", "sdk-ios-packages")):
            for job in ("sdk-collect-" + wave, result):
                self.assertTrue({worker, worker+"-early", DECIDE, worker+"-plan"} <= set(self.jobs[job]["needs"]))
            job = self.jobs[worker+"-plan"]
            self.assertTrue({DECIDE, JOIN} <= set(job["needs"]))
            step = job["steps"][-1]
            self.assertEqual(step["if"], "needs.sdk-family-decision.outputs.mode == 'parallel'")
            matrix = '{"include":[{"target":"x"}]}'
            env = dict(EARLY_MATRIX=matrix, CURRENT_MATRIX=matrix, EARLY_REQUIRED="true", CURRENT_REQUIRED="true")
            for key in ("", *env):
                values = {**env, key: "false"} if key else env
                self.assertEqual(not key, subprocess.run(["bash", "-c", step["run"]], env=values).returncode == 0)
