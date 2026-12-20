"""Exercise the proposed four independent SDK branches against today's strict gates.

The hosted workflow is serial. This model supplies a common completed Runtime,
synthetic ready plans derived from the registry, and a mocked final inspection.
The test exercises real matrix election and refusal. It does not authenticate
artifacts, merge branch states or run jobs.
"""

from itertools import combinations, product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ci import sdk_completion, sdk_native_continuation as routing
from ci.tests import (test_sdk_checkpoint_consumer as checkpoint_fixture,
                      test_sdk_completion as completion, test_sdk_completion_workflow as ios,
                      test_sdk_native_continuation as native, test_sdk_workflow_wiring as js)
import completed_sdk_reuse as checkpoints
import product_reuse as products
from products.inventory import sha256_bytes
from products.registry import PHASE_INSTANCE_IDS, PhaseInstanceId, phase_instance_dependencies
from sdk_phase import SDK_FAMILY_INSTANCES, SDK_FAMILY_ROUTES, native_consumed_predecessors


BRANCHES = (
    ("javascript-package", "javascript-validation", "javascript-metadata"),
    ("csharp-binary", "native-package", "native-validation", "native-metadata"),
    ("ios-binary", "ios-package", "ios-validation", "ios-metadata"),
    ("core-binary", "core-package", "core-validation", "core-metadata",
     "android-binary", "android-package", "android-validation", "android-metadata"),
)
ROUTES = {row.family: row for row in SDK_FAMILY_ROUTES}
SDK = {item for item in PHASE_INSTANCE_IDS if item.product == "sdk"}
PREFIX = {
    "javascript-package": (1, PhaseInstanceId("sdk", "javascript", "package", "node")),
    "javascript-validation": (2, PhaseInstanceId("sdk", "javascript", "validation", "node")),
    "ios-binary": (3, PhaseInstanceId("sdk", "sdk-ios", "binary", "ios")),
}
PHASES = {**SDK_FAMILY_INSTANCES, **{name: {ident} for name, (_, ident) in PREFIX.items()}}
DEPS = {item: set(phase_instance_dependencies(item)) & SDK for item in SDK}
PLAN = dict(repository="codex-agent-labs/codex-agent", event="pull_request", pullRequest=40,
            validationCommit="a" * 40, validationTree="b" * 40, remoteBuildAuthorized=True)
ENV = dict(GITHUB_RUN_ID="7", GITHUB_RUN_ATTEMPT="1")
EXPECTED = dict(products._consumer(PLAN, ENV)["producer"], planId="41", workflowSha="c" * 40)


def bound_frontier(completed, parent):
    # All other families remain visible in the parent's frontier.
    plans = [native.ready(i.component, i.phase, i.target) for i in sorted(SDK - completed)
             if DEPS[i] <= completed]
    decisions = dict(schemaVersion=1, producer=products._consumer(PLAN, ENV)["producer"],
        workflowSha=EXPECTED["workflowSha"], runtime=None,
        preparation=routing.select_preparation_anchor([row for row in plans if row["phase"] != "binary"]),
        ready=[{key: row[key] for key in (*routing._IDENTITY, "buildKey")} for row in plans])
    return routing.bind(decisions, parent, EXPECTED)


def core14(completed):
    rows = [completion.phase(i) for i in sorted(completed)]
    controls = {"runtime-state/reuse-wave-request.json": {"availableObjects": rows},
                "runtime-state/reuse-wave-result.json": {"phases": rows}}
    checkpoints._require_core14_coverage({"envelope": {"recipe": {"completedPhases": rows},
                                                       "completion": {"controls": controls}}})


class SdkFamilyAdvancementReplayTest(unittest.TestCase):
    def election(self, family, completed, parent):
        bound = bound_frontier(completed, parent)
        route = "javascript" if family in ("javascript-package", "javascript-validation") else family
        selected = routing.select(bound, parent, EXPECTED, family=route)
        with self.assertRaisesRegex(ValueError, "locator"):
            routing.select(bound, dict(parent, artifact_id="984"), EXPECTED, family=route)
        return [products._identity(row) for row in json.loads(selected["sdk_matrix"])["include"]]

    def test_isolated_frontiers_cover_the_registry_and_preserve_every_dependency(self):
        self.assertCountEqual(PHASES, [family for branch in BRANCHES for family in branch])
        self.assertCountEqual(SDK, [i for group in PHASES.values() for i in group])
        for branch in BRANCHES:
            completed = set()
            parent = native.locator(state_wave="5")
            for family in branch:
                with self.subTest(family=family):
                    elected = self.election(family, completed, parent)
                    self.assertCountEqual(PHASES[family], elected)
                    if family.startswith("native-"):
                        for instance in elected:
                            self.assertLessEqual(set(native_consumed_predecessors(instance)) & SDK, completed)
                    if family in ROUTES:
                        route = ROUTES[family]
                        needs = native.needs_for(route.stage, required=True, preparation=True, state=parent)
                        needs[route.collector]["outputs"]["artifact_id"] = str(100 + route.wave)
                        parent = routing.select_native_state(needs, stage=route.stage)
                        self.assertEqual(str(route.wave), parent["sdk_state_wave"])
                    else:
                        wave, _ = PREFIX[family]
                        parent = dict(native.locator(str(wave), "0"), artifact_id=str(100 + wave))
                    completed.update(elected)

    def test_android_is_elected_early_but_must_wait_for_fourteen_core_inputs(self):
        earlier = self.election("android-binary", set(), native.locator(state_wave="5"))
        self.assertCountEqual(PHASES["android-binary"], earlier)
        core = {i for i in SDK if i.component == "sdk-core"}
        self.assertEqual(14, len(core))
        core14(core)
        for missing in core:
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "full Core closure"):
                core14(core - {missing})
        state = native.needs_for("core-metadata", required=True, state=native.locator("13", "0"))
        state["sdk-checkpoint-14"] = native.job("failure")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            routing.select_checkpoint_output(state, "", stage="core-metadata", enabled=True)

    def test_no_upload_is_a_failed_collector_without_a_wave_result(self):
        # An empty upload list stops at preflight before wave_failed can be set.
        # A previous JS upload would suffice for the presence check alone.
        with tempfile.TemporaryDirectory() as root, patch.object(products, "_validate_plan", return_value=PLAN), \
                patch.object(products, "paginated_items", return_value=[]):
            for wave, family in ((6, "javascript-metadata"), (2, None), (3, None)):
                with self.subTest(wave=wave), self.assertRaisesRegex(ValueError, "No eligible worker uploads"):
                    products.preflight_worker_uploads(Path(root) / "plan", repository_root=Path(root), environ=ENV,
                        product="sdk-ios-binary" if wave == 3 else "sdk", family=family,
                        wave=wave, trusted_workflow_sha=EXPECTED["workflowSha"], token="fixture")
        javascript = js.SdkWorkflowWiringTest()
        javascript.setUp()
        needs = javascript.summary_fixture()
        for failed in (native.job("failure"), native.job("success", wave_failed="true")):
            needs["sdk-collect-2"] = failed
            with self.assertRaisesRegex(ValueError, "SDK wave 2"):
                javascript.summary(needs)
        apple = ios.SdkCompletionWorkflowTest()
        apple.setUp()
        needs = apple.sdk_predecessors(source="current-runtime", binary=True)
        for failed in (native.job("failure"), native.job("success", wave_failed="true")):
            needs["sdk-collect-3"] = failed
            with self.assertRaisesRegex(ValueError, "iOS binary collection failed"):
                apple.sdk_parent(needs)

    def test_routed_families_never_admit_failed_or_partial_collectors(self):
        for route in ROUTES.values():
            state = native.needs_for(route.stage, required=True, preparation=True)
            self.assertEqual(str(route.wave), routing.select_native_state(state, stage=route.stage)["sdk_state_wave"])
            for job in (native.job("failure"), native.job("success", wave_failed="true",
                        artifact_id="42", artifact_digest="sha256:" + "d" * 64)):
                state[route.collector] = job
                with self.subTest(family=route.family, collector=job), self.assertRaises(ValueError):
                    routing.select_native_state(state, stage=route.stage)

    def test_c18_cannot_certify_unmerged_siblings_even_with_a_complete_result(self):
        # Exercise the actual final consumer with synthetic GitHub and signature
        # boundaries. Leave the 112 green result rows unchanged in every case.
        fixture = checkpoint_fixture.FinalCheckpointConsumerTest()
        self.addCleanup(fixture.doCleanups)
        for job in ("sdk-completion", "sdk-parity", "sdk-catalog"):
            with self.subTest(job=job):
                helper, context = fixture.fixture(job)
                record = context.f
                controls = record.envelope["completion"]["controls"]
                request = controls["runtime-state/reuse-wave-request.json"]
                objects = request["availableObjects"]
                with fixture.open(helper, context, job):
                    pass
                for branch in BRANCHES[:-1]:
                    missing = PHASES[branch[-1]]
                    request["availableObjects"] = [row for row in objects if products._identity(row) not in missing]
                    record.upload()
                    context.output.update(native=record.selector, subjectSha256=sha256_bytes(record.subject))
                    with self.subTest(missing=branch[-1]), self.assertRaisesRegex(ValueError, "phase closure"):
                        with fixture.open(helper, context, job):
                            self.fail("A final checkpoint omitted a sibling branch")

    def test_single_and_independent_double_faults_stay_visible_at_completion(self):
        cases = [(name,) for name in PHASES]
        for left, right in combinations(BRANCHES, 2):
            cases.extend(product(left, right))
        for faults in cases:
            # Give the completion gate every successful phase on every other leg.
            blocked = set()
            for branch in BRANCHES:
                for family in branch:
                    if family in faults:
                        blocked.update(i for name in branch[branch.index(family):] for i in PHASES[name])
                        break
            rows = [completion.phase(i, "retained" if i not in blocked else
                                     "waiting" if DEPS[i] & blocked else "build") for i in sorted(SDK)]
            with self.subTest(faults=faults), patch.object(sdk_completion.products, "inspect_products",
                    return_value=completion.inspected(rows)):
                with self.assertRaisesRegex(ValueError, "unresolved") as error:
                    sdk_completion.require_sdk_completion(None, None)
                for i in blocked:
                    self.assertIn(f"{i.component}/{i.phase}/{i.target}:", str(error.exception))
