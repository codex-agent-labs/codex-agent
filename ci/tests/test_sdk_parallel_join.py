"""Exercise the actual join with synthetic objects. The 112-object case fixtures capture, semantic replay and Runtime reports.
See test_sdk_nested_partial_integration for signed Contract and real planner replay.
"""

import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ci import sdk_completion_state as merge
import product_reuse as products
from ci.tests.product_chain_support import write_receipt
from ci.tests.test_product_plan import PRODUCER
from ci.tests.test_sdk_completion_state import handoff, job, locator
from products.inventory import sha256_bytes, write_canonical_json
from products.receipt import write_output_manifest
from products.registry import PHASE_INSTANCE_IDS, phase_instance_dependencies
from products.restore import store_local_object, verify_carrier


def parallel():
    jobs = handoff()
    for _, stages in merge.FAMILIES.values():
        for name, waves in stages:
            jobs[name] = job("success", **locator(str(200 + waves[-1]), sdk=str(waves[-1])))
    jobs["sdk-plan"]["outputs"]["sdk_workers_required"] = "true"
    jobs["sdk-collect-1"] = job("success", artifact_id="201", artifact_digest=locator()["artifact_digest"],
                                sdk_workers_required="true", wave_failed="false")
    return jobs


class SdkMergeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name).resolve()
        cls.rows, cls.objects = {}, {}
        for number, instance in enumerate(PHASE_INSTANCE_IDS):
            directory = cls.root / str(number)
            stage = directory / "stage"
            (stage / "outputs").mkdir(parents=True)
            (stage / "outputs/fixture").write_bytes(str(instance).encode())
            fields = products._identity_record(instance)
            manifest = write_output_manifest(stage, instance.product, instance.component,
                instance.phase, instance.target, "0.2.0", {"fixture": "outputs"})
            path = directory / "receipt.json"
            receipt = write_receipt(path, **fields, version="0.2.0", outputs=manifest["outputs"], upstream=[],
                                    context={"producer": PRODUCER})
            stored = store_local_object(stage, path, cls.root / "cache")
            cls.objects[instance] = stored["path"]
            cls.rows[instance] = dict(fields, buildKey=receipt["buildKey"], state="reused",
                source="phase-shard", transportSource=dict(kind="phase-shard",
                    descriptorSha256=sha256_bytes(str(instance).encode()), producer=PRODUCER),
                receiptSha256=sha256_bytes(path.read_bytes()), objectSha256=stored["objectSha256"], misses=[])

    def setUp(self):
        self.needs = parallel()
        self.paths = merge.family_paths(self.needs)
        self.fault = None
        self.captures, self.replays = [], []
        self.used = []
        self.consumer = {"kind": "ci", "producer": PRODUCER}

    def capture(self, plan, target, **kwargs):
        wave = kwargs["sdk_state_wave"]
        self.assertTrue(kwargs["allow_earlier_attempt"])
        self.captures.append(wave)
        self.assertEqual("d" * 40, kwargs["trusted_workflow_sha"])
        self.assertNotIn("requested_scope", kwargs)
        family = next((key for key, path in self.paths.items()
                       if path[-1]["sdk_state_wave"] == str(wave)), None)
        path = self.paths[family] if family else [locator()]
        transport = {}
        for selected in path:
            sdk = selected["sdk_state_wave"]
            transport = dict(artifact={"id": int(selected["artifact_id"]), "digest": selected["artifact_digest"]},
                             captureProducer=PRODUCER, **(dict(referenceBase=transport, sdkStateWave=int(sdk))
                             if sdk else {}))
        self.assertEqual(kwargs["artifact_id"], transport["artifact"]["id"])
        if self.fault == "foreign" and family == "ios":
            transport["referenceBase"]["artifact"]["id"] += 1000
        original = target / "original"
        (original / "product-resume-inputs/plan").mkdir(parents=True)
        (original / "product-resume-inputs/plan/impact-plan.json").write_bytes(b"{}")
        (original / "product-resume-state").mkdir()
        write_canonical_json(original / "product-resume-state/producer.json", PRODUCER)
        if wave:
            (original / "runtime-state").mkdir()
        if self.fault == "failures" and family == "javascript":
            write_canonical_json(original / "runtime-state/wave-failures.json", {})
        write_canonical_json(target / "capture-transport.json", transport)
        if self.fault == "lost" and family is None:
            evidence = original / "product-resume-state/native-runtime-evidence"
            evidence.mkdir()
            (evidence / "carrier").write_bytes(b"untouched")
        self.family = family
        return transport

    def replay(self, plan, discovery, directory, *args, **kwargs):
        self.assertNotIn("requested_scope", kwargs)
        self.assertEqual("d" * 40, kwargs["sdk_original_workflow_sha"])
        if (directory / "carrier").exists():
            if self.fault == "final":
                raise ValueError("combined replay failed")
            self.replays.append("combined")
            carrier = verify_carrier(directory / "carrier", PHASE_INSTANCE_IDS, self.consumer, object_root=directory)
            self.assertEqual(list(self.rows.values()), carrier["resolution"]["phases"])
            result = json.loads((directory / "reuse-wave-result.json").read_bytes())
            products._validate_reuse_result(result, PHASE_INSTANCE_IDS, require_complete=True)
            return SimpleNamespace(prior=result, prior_carrier_phases=self.rows, rebased_request={},
                                   prior_ready_plans={})
        family = self.family
        self.replays.append(family)
        if family == "native" and self.fault == "replay":
            raise ValueError("semantic verification failed")
        allowed = {None, family}
        if family:
            allowed.add(merge.FAMILIES[family][0])
        carrier = {key: row for key, row in self.rows.items() if merge._join_owner(key) in allowed}
        sources = {key: self.objects[key] for key in carrier}
        if family == "ios":
            key = next(key for key in carrier if merge._join_owner(key) == "ios")
            if self.fault == "missing":
                del sources[key]
            if self.fault == "bytes":
                sources[key] = plan
            if self.fault == "altered":
                other = next(key for key in carrier if key.product == "runtime")
                carrier[other] = dict(carrier[other], transportSource={})
            if self.fault == "duplicate":
                other = next(key for key in self.rows if merge._join_owner(key) == "javascript")
                carrier[other] = self.rows[other]
                sources[other] = self.objects[other]
        phases = {key: carrier.get(key, dict(products._identity_record(key), state="waiting"))
                  for key in self.rows}
        prior = dict(schemaVersion=1, result="build-required", fullReuse=False, phases=list(phases.values()),
                     continuationRequirements=[], matrices=dict(contract=[], runtime=[], sdk=[]))
        return SimpleNamespace(prior_by_instance=phases, prior_carrier_phases=carrier, sources=sources,
            requested=PHASE_INSTANCE_IDS, closure=PHASE_INSTANCE_IDS, consumer=self.consumer, prior=prior,
            producer=PRODUCER, plan={}, rebased_request={}, completed_frozen=None, capture_deferred_object=None)

    def consume(self, handoff, combined):
        self.used.append(handoff)
        self.assertEqual(self.rows, combined.prior_carrier_phases)
        self.assertTrue(combined.prior["fullReuse"])
        directory = handoff / "runtime-state"
        self.assertTrue((directory / "reuse-wave-request.json").is_file())
        carrier = verify_carrier(directory / "carrier", PHASE_INSTANCE_IDS, self.consumer, object_root=directory)
        self.assertEqual(112, len(carrier["objects"]))
        return len(carrier["objects"])

    def invoke(self):
        with patch.object(products, "capture_runtime_resume_upload", self.capture), \
                patch.object(products, "_verified_product_state", self.replay), \
                patch.object(products, "_materialize_runtime_validation_handoffs", return_value=[]):
            return merge.join_sdk_families(self.needs, self.root / "plan", consume=self.consume,
                repository_root=self.root, environ={"GITHUB_TOKEN": "fixture"}, trusted_workflow_sha="d" * 40)

    def test_merge_replays_all_six_records_and_restores_all_112_originals(self):
        self.assertEqual(112, self.invoke())
        self.assertEqual([None, 6, 19, 8, 14, 18, 10], self.captures)
        self.assertEqual([None, *merge.FAMILIES, "combined"], self.replays)
        self.assertFalse(self.used[0].exists())

    def test_missing_altered_duplicated_foreign_or_unverified_record_never_publishes(self):
        for self.fault, message in (("missing", "Incomplete SDK"), ("altered", "inherited"),
                                    ("duplicate", "unrelated"), ("foreign", "foreign"),
                                    ("bytes", "digest|identity"), ("replay", "semantic"),
                                    ("failures", "Failed SDK"), ("lost", "inherited evidence"),
                                    ("final", "combined replay")):
            with self.subTest(fault=self.fault), self.assertRaisesRegex(ValueError, message):
                self.invoke()
            self.assertEqual([], self.used)

    def test_no_checkpoint_authority_transfer(self):
        self.needs["sdk-android-metadata-result"]["outputs"]["checkpoint"] = "unverified"
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.invoke()
        self.assertFalse(self.captures or self.used)

    def test_two_failed_branches_cannot_reach_the_join(self):
        self.needs["sdk-core-binary-wave"] = job("failure")
        self.needs["sdk-ios-metadata-result"] = job("failure")
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertFalse(self.captures or self.used)

    def test_registry_cross_family_edges(self):
        edges = {(key, dep) for key in PHASE_INSTANCE_IDS if key.product == "sdk"
                 for dep in phase_instance_dependencies(key)
                 if dep.product == "sdk" and merge._join_owner(dep) != merge._join_owner(key)}
        self.assertEqual({("csharp", "package", "csharp", "binary"),
                          ("sdk-ios", "package", "sdk-ios", "binary")},
                         {(a.component, a.phase, b.component, b.phase) for a, b in edges})


class SdkJoinEvidenceTest(unittest.TestCase):
    def test_reference_only_ios_has_one_held_capture_and_releases_it_on_error(self):
        import sdk_ios_original_validation as validation
        from ci.tests import test_sdk_ios_original_validation as fixture

        class EndOfFixture(Exception):
            pass

        # Use the same module as the actual product reader. Both import paths exist in tests.
        with patch.object(fixture, "workflow", validation):
            case = fixture.ReferenceOnlyPackageValidationTest()
            self.addCleanup(case.doCleanups)
            case.setUp()
            case.reference_template()

            retained = []

            def recapture(plan, receipt, **kwargs):
                retained.append(receipt)
                return case.recapture(plan, receipt, **kwargs)

            def read_package(*args, **kwargs):
                with case.reference_replay(recapture=recapture) as replay:
                    for _ in range(2):
                        with replay() as checked:
                            self.assertEqual(case.package_receipt, checked["package"]["receipt"])
                self.assertEqual(1, case.events.count("package-enter"))
                self.assertEqual(len(retained), 1)
                self.assertTrue(retained[0].is_file())
                raise EndOfFixture

            with patch.object(products, "capture_runtime_resume_upload", read_package), self.assertRaises(EndOfFixture):
                merge.join_sdk_families(parallel(), case.fixture.plan, repository_root=case.root,
                    environ={"GITHUB_TOKEN": "mock-token"}, trusted_workflow_sha="e" * 40,
                    consume=lambda *_: self.fail("Incomplete join"))
            self.assertFalse(retained[0].parent.exists())
            self.assertIsNone(validation._PACKAGE_RECAPTURE.get())

    def test_external_carriers_survive_and_modified_inheritance_is_refused(self):
        # The planner does not decide the external Maven or metadata carriers.
        from ci.tests import test_sdk_maven_evidence as maven, test_sdk_metadata_evidence as metadata
        from products.inventory import regular_file_inventory

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, joined = root / "state", root / "joined"
            for name, fixture in (("sdk-maven-evidence", maven.MavenEvidenceTest),
                                  ("sdk-metadata-evidence", metadata.MetadataEvidenceTest)):
                with self.subTest(category=name):
                    case = fixture()
                    self.addCleanup(case.doCleanups)
                    case.prepare()
                    record, = case.call()
                    shard = source / name / "0"
                    shutil.copytree(case.destination, shard)
                    expected = regular_file_inventory(shard, allow_empty=True)
                    inherited = merge._join_evidence(source, joined, {}, {name: record})
                    self.assertEqual(expected, regular_file_inventory(joined / name / "0", allow_empty=True))
                    self.assertEqual(inherited, merge._join_evidence(source, joined, inherited, {}))
                    self.assertEqual(["0"], [p.name for p in (joined / name).iterdir()])
                    with self.assertRaisesRegex(ValueError, "Unrelated SDK evidence"):
                        merge._join_evidence(source, joined, {}, {})
                    raw = shard / record["capture"] / "transport.zip"
                    content = raw.read_bytes()
                    raw.write_bytes(bytes([content[0] ^ 1]) + content[1:])
                    with self.assertRaises(ValueError):
                        merge._join_evidence(source, joined, inherited, {})
                    self.assertEqual(expected, regular_file_inventory(joined / name / "0", allow_empty=True))
                    shutil.rmtree(source / name)
