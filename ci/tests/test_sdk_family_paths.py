"""Parallel candidate routing. No producer or artifact admission from needs alone."""
from copy import deepcopy
from itertools import combinations
import unittest

from ci import sdk_completion_state as state, sdk_native_continuation as routing
from ci.tests.test_sdk_native_continuation import needs_for
from ci.tests.test_sdk_completion_state import handoff, job, locator
from sdk_phase import SDK_FAMILY_ROUTES


def parallel():
    jobs = handoff()
    jobs["sdk-plan"]["outputs"].update(locator("103", sdk="3"), sdk_workers_required="true")
    for _, stages in state.FAMILIES.values():
        for name, waves in stages:
            jobs[name] = job("success", **locator(str(100 + waves[-1]), sdk=str(waves[-1])))
    jobs["sdk-collect-1"] = job("success", **locator("101", sdk="1"),
                                sdk_workers_required="true", wave_failed="false")
    return jobs


class FamilyPaths(unittest.TestCase):
    def test_four_paths_include_both_prefixes_and_no_foreign_stage(self):
        jobs = parallel()
        snapshot = deepcopy(jobs)
        paths = state.family_paths(jobs)
        self.assertEqual(snapshot, jobs)
        self.assertEqual({name: [int(row["sdk_state_wave"]) for row in rows] for name, rows in paths.items()},
            {"javascript": [3, 1, 2, 6], "csharp": [3, 19], "native": [3, 19, 4, 7, 8],
             "core": [3, 11, 12, 13, 14], "android": [3, 11, 12, 13, 14, 15, 16, 17, 18],
             "ios": [3, 5, 9, 10]})
        for i in ("sdk-native-packages", "sdk-ios-packages", "sdk-core-binary-wave"):
            changed = deepcopy(jobs)
            changed[i] = jobs["sdk-javascript"]
            with self.assertRaises(ValueError):
                state.family_paths(changed)

    def test_forwarders_and_direct_ios_must_have_exact_unchanged_prefix(self):
        jobs = parallel()
        jobs["sdk-collect-1"] = job()
        jobs["sdk-plan"] = job("success", **locator(), sdk_workers_required="false")
        for family, (_, stages) in state.FAMILIES.items():
            for name, _ in stages:
                jobs[name] = job("success", **locator())
        self.assertTrue(all(path == [locator()] for path in state.family_paths(jobs).values()))
        jobs["sdk-plan"]["outputs"]["ios_validation_direct"] = "true"
        for family in ("javascript", "native", "csharp"):
            for name, _ in state.FAMILIES[family][1]:
                jobs[name] = job()
        for name in state.DIRECT_SKIPS:
            jobs[name] = job()
        self.assertTrue(all(path == [locator()] for path in state.family_paths(jobs).values()))
        for name in (*state.DIRECT_SKIPS, "sdk-collect-1", "sdk-javascript", "sdk-native-packages"):
            changed = deepcopy(jobs)
            changed[name] = job("skipped", **locator())
            with self.assertRaises(ValueError):
                state.family_paths(changed)

    def test_missing_package_foreign_parent_duplicate_artifact_and_partial_refused(self):
        for name, outputs in (
            ("sdk-collect-1", dict(wave_failed="true")), ("sdk-collect-1", dict(sdk_workers_required="false")),
            ("sdk-collect-1", dict(artifact_id="116")), ("sdk-plan", dict(sdk_state_wave="8")),
            ("sdk-ios-validation-result", dict(artifact_id="114")),
            ("sdk-native-result", dict(wave_failed="true")), ("sdk-ios-packages", dict(artifact_id=""))):
            jobs = parallel()
            jobs[name]["outputs"].update(outputs)
            with self.subTest(job=name, outputs=outputs), self.assertRaises(ValueError):
                state.family_paths(jobs)

    def test_every_pair_of_terminal_failures_is_named(self):
        for first, second in combinations(state.MERGE_JOBS[1:], 2):
            jobs = parallel()
            jobs[first]["result"] = "cancelled"
            jobs[second]["result"] = "failure"
            with self.assertRaises(ValueError) as raised:
                state.family_paths(jobs)
            for name in (first, second):
                self.assertIn(name, str(raised.exception))

    def test_held_parallel_success_is_not_a_serial_rerun_parent(self):
        # A retained Core branch forwards the common wave-3 parent. Serial dispatch
        # would have forwarded the iOS metadata output. Re-labelling cannot recover it.
        jobs = parallel()
        for family in ("core", "android"):
            for name, _ in state.FAMILIES[family][1]:
                jobs[name] = job("success", **locator("103", sdk="3"))
        self.assertEqual([locator("103", sdk="3")], state.family_paths(jobs)["android"])
        with self.assertRaisesRegex(ValueError, "Core binary state differs"):
            state.select_sdk_completion_state(jobs)

    def test_real_native_selectors_keep_serial_default_and_isolate_only_five_edges(self):
        changes = {"csharp-binary": "sdk-plan", "ios-package": "sdk-plan", "core-binary": "sdk-plan",
                   "validation": "sdk-native-packages", "ios-validation": "sdk-ios-packages"}
        for row in SDK_FAMILY_ROUTES:
            with self.subTest(stage=row.stage):
                for required in (True, False):
                    needs = needs_for(row.stage, required=required, preparation=required)
                    expected = routing.select_native_state(needs, stage=row.stage)
                    if row.stage in changes:
                        needs[changes[row.stage]] = needs[row.predecessor]
                        needs[row.predecessor] = job("failure")
                        with self.assertRaises(ValueError):
                            routing.select_native_state(needs, stage=row.stage)
                    self.assertEqual(expected, routing.select_native_state(needs, stage=row.stage, parallel=True))
                    needs[row.collector] = job("failure")
                    with self.assertRaises(ValueError):
                        routing.select_native_state(needs, stage=row.stage, parallel=True)
        with self.assertRaises(ValueError):
            routing.select_native_state({}, stage="ios-validation", parallel="true")
