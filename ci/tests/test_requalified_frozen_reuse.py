"""Requalification trust-boundary checks; synthetic origins are not CI acceptance."""
import copy
from contextlib import contextmanager, ExitStack, redirect_stdout
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import product_reuse as products
import reuse_qualification as issuer
import reuse_qualification as qualification
from products.inventory import canonical_json_bytes, sha256_bytes, write_canonical_json
from products.signatures import generate_development_key, sign_manifest
from ci.tests import test_completed_frozen_reuse as fixtures


class RequalifiedFrozenReuseTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CompletedFrozenReuseTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_new_sdk_issuer_uses_pinned_historical_parent_without_replacing_current_runtime(self):
        from products import inventory
        current = copy.deepcopy(self.fixture.spec)
        historical = copy.deepcopy(current)
        historical_rows = [row for row in historical['expectedResult']['phases'] if row['product'] == 'runtime'][:32]
        for row in historical_rows:
            for field in qualification._OBJECT_FIELDS:
                row[field] = sha256_bytes(('old ' + str(products._identity(row)) + field).encode())
            available = next(value for value in historical['request']['availableObjects']
                             if products._identity(value) == products._identity(row))
            available.update({field: row[field] for field in qualification._OBJECT_FIELDS})
        self.fixture.spec = historical
        sdk, sdk_phase, _, _ = self.fixture.sdk_fixture()
        self.fixture.spec = current
        old_sdk_bytes, old_frozen_bytes = canonical_json_bytes(sdk), canonical_json_bytes(historical)
        new_signer, parent_signer = 'e' * 40, 'a' * 40
        pins = {'artifactId': 81, 'artifactSha256': 'sha256:' + '8' * 64, 'runId': 82,
                'runAttempt': 1, 'signerCommit': new_signer, 'sourceCommit': 'f' * 40}
        parent_pins = {**pins, 'artifactId': 71, 'signerCommit': parent_signer}
        sdk_recipe = {'schemaVersion': 4, 'parent': parent_pins}
        parent_recipe = {'schemaVersion': 1}
        captured = {'qualification.json': b'fixture subject', 'bundle.jsonl': b'fixture signature seam',
                    'proof.json': canonical_json_bytes(self.fixture.proof)}
        reads = []
        def blob(root, commit, path, **kwargs):
            reads.append((commit, path))
            return canonical_json_bytes({
                ('b' * 40, 'frozen.json'): current,
                (new_signer, 'sdk.json'): sdk_recipe,
                (new_signer, 'frozen.json'): current,
                (parent_signer, 'sdk.json'): parent_recipe,
                (parent_signer, 'frozen.json'): historical,
            }[commit, path])
        def sdk_auth(destination, actual_pins, **arguments):
            self.assertEqual(pins, actual_pins)
            self.assertEqual(historical, arguments['frozen'])
            self.assertEqual('d' * 40, arguments['consumer_revision'])
            return copy.deepcopy(sdk)
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary).resolve()
            stack.enter_context(patch.object(qualification, '_compatible_verifier', return_value=True))
            history = stack.enter_context(patch.object(qualification, '_ensure_native_issuer_commit'))
            stack.enter_context(patch.object(qualification, '_frozen_spec_path', return_value='frozen.json'))
            stack.enter_context(patch.object(qualification, '_sdk_completed_spec_path', return_value='sdk.json'))
            stack.enter_context(patch.object(inventory, 'git_regular_blob_bytes', side_effect=blob))
            stack.enter_context(patch.object(inventory, 'tree_entries', return_value=()))
            stack.enter_context(patch.object(qualification, '_fetch_qualification_archive', return_value=({}, captured)))
            stack.enter_context(patch.object(qualification, '_authenticate_bytes', return_value=self.fixture.qualified))
            sdk_fetch = stack.enter_context(patch.object(qualification, '_fetch_completed_sdk', side_effect=sdk_auth))
            stack.enter_context(patch.object(qualification, '_capture_completed_contract_receipts', return_value=[
                receipt for identity, receipt in self.fixture.receipts.items() if identity.product == 'contract']))
            stack.enter_context(patch.object(products, '_authorities', return_value=(current['request']['phaseAuthorities'], None)))
            stack.enter_context(patch.object(products, '_versions', return_value=current['request']['versions']))
            with self.assertRaises(ValueError):
                qualification._completed_sdk_controls(sdk['spec'], sdk['proof']['controls'], current, sdk['original'])
            cap, report = qualification.fetch_completed_frozen(root / 'capture', consumer_commit='c' * 40,
                verifier_policy_sha256=fixtures.POLICY, repository_root=root, revision='d' * 40,
                sdk_completion=pins, signer_commit='b' * 40, source_commit='a' * 40, artifact_id=71,
                artifact_sha256='sha256:' + 'e' * 64, run_id=72, run_attempt=1, token='fixture')
            self.assertEqual((50, 1, 0), (report['completedFrozenPhases'], report['completedSdkPhases'], report['productBodiesDownloaded']))
            self.assertEqual(51, len(cap.completed_phases()))
            self.assertEqual(sdk_phase['objectSha256'], cap.envelope(sdk_phase)['objectSha256'])
            for old in historical_rows:
                row = next(value for value in current['expectedResult']['phases'] if products._identity(value) == products._identity(old))
                self.assertEqual(row['objectSha256'], cap.envelope(row)['objectSha256'])
                with self.assertRaisesRegex(ValueError, 'exact proved identity'):
                    cap.envelope(old)
            self.assertIn((new_signer, 'sdk.json'), reads)
            self.assertIn((parent_signer, 'sdk.json'), reads)
            self.assertIn((parent_signer, 'frozen.json'), reads)
            self.assertNotIn((new_signer, 'frozen.json'), reads)
            history.assert_any_call(root, parent_signer, 'fixture')
            sdk_fetch.assert_called_once()
            for field in ('repository', 'pullRequest', 'versions', 'catalogs'):
                changed = copy.deepcopy(current)
                changed['request'][field] = 'changed'
                with self.subTest(field=field), self.assertRaises(qualification.QualificationIncompatible):
                    qualification._sdk_parent_frozen_spec(root, pins, changed, 'fixture')
            changed = copy.deepcopy(current)
            next(row for row in changed['expectedResult']['phases'] if row['product'] == 'contract')['objectSha256'] = 'sha256:' + '0' * 64
            with self.assertRaisesRegex(qualification.QualificationIncompatible, 'Contract'):
                qualification._sdk_parent_frozen_spec(root, pins, changed, 'fixture')
            parent_recipe['schemaVersion'] = 4
            with self.assertRaisesRegex(ValueError, 'schema-one parent'):
                qualification._sdk_parent_frozen_spec(root, pins, current, 'fixture')
        self.assertEqual(old_sdk_bytes, canonical_json_bytes(sdk))
        self.assertEqual(old_frozen_bytes, canonical_json_bytes(historical))

    def test_native49_delegation_preserves_originals_and_rejects_changed_identity(self):
        parent = copy.deepcopy(self.fixture.qualified)
        parent.update(schemaVersion=1, sourceCommit="a" * 40)
        for index, row in enumerate(parent["originals"]):
            row["identity"] = {"policy": fixtures.POLICY, "locator": {
                "instance": products._identity_record(products._identity(row["receipt"])),
                "workflowSha": "a" * 40, "artifact": {"id": index + 1}, "job": {"id": index + 1}}}
        cap = qualification.CompletedFrozenReuse(self.fixture.spec, self.fixture.receipts.values(),
            qualification._COMPLETED_FROZEN, revision="d" * 40, originals=parent["originals"])
        cap._eligible = frozenset(set(cap.completed_phases()) - {issuer._REQUALIFIED_AGGREGATE})
        policy = "sha256:" + "b" * 64
        aggregate = copy.deepcopy(next(row for row in parent["originals"]
            if products._identity(row["receipt"]) == issuer._REQUALIFIED_AGGREGATE))
        aggregate["identity"]["policy"] = policy
        current = {"schemaVersion": 1, "sourceCommit": "b" * 40,
                   "verifierPolicySha256": policy, "originals": [aggregate]}
        before = canonical_json_bytes(parent)
        result = issuer._inherit_requalified_originals(parent, cap, current, policy=policy)
        self.assertEqual(before, canonical_json_bytes(parent))
        self.assertEqual(46, len(result["originals"]))
        for row in result["originals"]:
            original = next(old for old in parent["originals"] if old["receipt"] == row["receipt"])
            self.assertEqual({k: v for k, v in original.items() if k != "identity"},
                             {k: v for k, v in row.items() if k != "identity"})
            self.assertEqual(original["identity"]["locator"], row["identity"]["locator"])
        changed = copy.deepcopy(parent)
        changed["originals"][0]["objectSha256"] = policy
        with self.assertRaises(ValueError):
            issuer._inherit_requalified_originals(changed, cap, current, policy=policy)
        changed = copy.deepcopy(parent)
        changed["originals"][0]["identity"]["locator"]["artifact"]["id"] += 1000
        with self.assertRaisesRegex(ValueError, "locator"):
            issuer._inherit_requalified_originals(changed, cap, current, policy=policy)
        changed = copy.deepcopy(parent)
        changed["originals"][0]["originalFiles"][0]["bytes"] += 1
        with self.assertRaisesRegex(ValueError, "member inventory"):
            issuer._inherit_requalified_originals(changed, cap, current, policy=policy)
        cap._eligible = frozenset(list(cap._eligible)[1:])
        with self.assertRaisesRegex(ValueError, "native49"):
            issuer._inherit_requalified_originals(parent, cap, current, policy=policy)
        with self.assertRaisesRegex(ValueError, "concrete"):
            issuer._inherit_requalified_originals(parent, object(), current, policy=policy)

    def test_first_sdk_checkpoint_accepts_only_exact_fifty_plus_ios(self):
        sdk, _, _, _ = self.fixture.sdk_fixture()
        controls = sdk["proof"]["controls"]
        request = controls["product-resume-state/reuse-wave-request.json"]
        result = controls["product-resume-state/reuse-wave-result.json"]
        request["availableObjects"] = [row for row in request["availableObjects"] if row["component"] != "javascript"]
        result["phases"] = [row for row in result["phases"] if row["component"] != "javascript"]
        sdk["spec"]["retainedPhaseCount"] = 51
        def update_controls():
            sdk["spec"]["controls"] = [{"relativePath": path, "bytes": len(canonical_json_bytes(value)),
                "sha256": sha256_bytes(canonical_json_bytes(value))} for path, value in controls.items()]
        def check():
            return qualification._completed_sdk_controls(sdk["spec"], controls, self.fixture.spec, sdk["original"])
        update_controls()
        self.assertEqual(51, len(check()[0]["availableObjects"]))
        for wrong in (True, 50, 53):
            sdk["spec"]["retainedPhaseCount"] = wrong
            with self.assertRaises(ValueError):
                check()
        sdk["spec"]["retainedPhaseCount"] = 51
        result["phases"][-1] = {**result["phases"][-1], "component": "javascript", "phase": "package", "target": "node"}
        update_controls()
        with self.assertRaisesRegex(ValueError, "unrelated phases"):
            check()

    def test_successor_selection_uses_pinned_git_and_ignores_working_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", *args], stderr=subprocess.DEVNULL, text=True).strip()
            git("init")
            old = root / "ci/tests/data/hosted-frozen-reuse.json"
            old.parent.mkdir(parents=True)
            import hosted_reuse_proof as proof
            original = "ci/tests/data/sdk-ios-qualification.json"
            replacement = "ci/tests/data/requalified-sdk-ios-qualification.json"
            baseline = Path(__file__).parent / "data"
            old.write_bytes((baseline / old.name).read_bytes())
            (root / original).write_bytes((baseline / Path(original).name).read_bytes())
            self.assertEqual(11641964270, products.load_canonical_json_bytes((root / original).read_bytes())["artifactId"])
            contract = root / ("codex-agent-core/src/commonMain/kotlin/io/github/"
                               "codex_agent_labs/codexagent/agent/CodexAgentClient.kt")
            contract.parent.mkdir(parents=True)
            contract.write_text("// original\n")
            git("add", ".")
            git("commit", "-m", "historical fixture")
            before = git("rev-parse", "HEAD")
            contract.write_text("// changed Contract input\n")
            (root / replacement).write_bytes((baseline / Path(replacement).name).read_bytes())
            (root / issuer._REQUALIFIED_FROZEN_SPEC).write_text("{}\n")
            successor = "ci/tests/data/requalified-sdk-completed-resume.json"
            (root / successor).write_text("{}\n")
            self.assertEqual(old.relative_to(root).as_posix(), qualification._frozen_spec_path(root, before))
            self.assertEqual(qualification._SDK_COMPLETED_SPEC, qualification._sdk_completed_spec_path(root, before))
            git("add", ".")
            git("commit", "-m", "fixed successor")
            after = git("rev-parse", "HEAD")
            self.assertEqual(issuer._REQUALIFIED_FROZEN_SPEC, qualification._frozen_spec_path(root, after))
            self.assertEqual(old.relative_to(root).as_posix(), qualification._frozen_spec_path(root, before))
            self.assertEqual(successor, qualification._sdk_completed_spec_path(root, after))
            self.assertEqual(qualification._SDK_COMPLETED_SPEC, qualification._sdk_completed_spec_path(root, before))
            self.assertEqual(original, qualification._sdk_original_spec_path(root, before))
            self.assertEqual(replacement, qualification._sdk_original_spec_path(root, after))
            frozen = products.load_canonical_json_bytes(old.read_bytes())
            with patch.object(proof, "ROOT", root), self.assertRaisesRegex(
                    ValueError, "Frozen product inventory changed: .*contract"):
                proof.verify_frozen_inventories(before, frozen["expectedResult"]["phases"])
            qualification._ensure_native_issuer_commit(root, after, "fixture")
            git("replace", after, before)
            with self.assertRaisesRegex(ValueError, "Git replacements"):
                qualification._ensure_native_issuer_commit(root, after, "fixture")

    def test_sdk_planner_source_requires_exact_successful_job_and_transport_size(self):
        sdk, _, _, _ = self.fixture.sdk_fixture()
        spec = sdk["spec"]
        spec["sourceRole"] = "plan"
        job = {"name": "product-validation / plan", "id": spec["jobId"]}
        artifact = {"size_in_bytes": spec["artifactBytes"]}
        with patch.object(products, "_observe_ci_producer_jobs", return_value=[{"run": {}, "jobs": [job]}]) as observe, \
                patch.object(products, "_contract_ci_upload_metadata", return_value=artifact) as metadata, \
                patch.object(products, "_require_artifact_job_window") as window, \
                patch.object(products, "_runtime_original_locator", return_value={}) as locator:
            qualification._observe_completed_sdk_resume(spec, "fixture")
            self.assertEqual({"resume": "product-validation / plan"}, observe.call_args.kwargs["jobs_by_phase"])
            self.assertEqual(f"codex-agent-planned-product-resume-{spec['producer']['tree']}", metadata.call_args.args[2])
            window.assert_called_once_with({"run": {}, "jobs": [job]}, "product-validation / plan", artifact)
            locator.assert_called_once()
            with self.assertRaisesRegex(ValueError, "successful job"):
                qualification._observe_completed_sdk_resume({**spec, "jobId": spec["jobId"] + 1}, "fixture")
            with self.assertRaisesRegex(ValueError, "transport size"):
                qualification._observe_completed_sdk_resume({**spec, "artifactBytes": spec["artifactBytes"] + 1}, "fixture")
            with self.assertRaisesRegex(ValueError, "unsupported"):
                qualification._observe_completed_sdk_resume({**spec, "sourceRole": "any-success"}, "fixture")

    def test_native_frozen_contract_controls_require_exact_receipts_and_full_member_coverage(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            self.fixture.contract_stage_fixture(root)
            receipts = [receipt for instance, receipt in self.fixture.receipts.items() if instance.product == "contract"]
            self.fixture.proof["contractReceipts"] = receipts
            self.fixture.proof["resultSha256"] = sha256_bytes(canonical_json_bytes(self.fixture.spec["expectedResult"]))
            def fetch(name, **kwargs):
                destination = root / name
                destination.mkdir()
                return self.fixture.fetched(destination, **kwargs)
            cap, report = fetch("native")
            self.assertEqual(0, report["productBodiesDownloaded"])
            self.assertIsNotNone(cap._contract)
            changed = copy.deepcopy(self.fixture.proof)
            changed["contractReceipts"][0]["outputs"][0]["sha256"] = "sha256:" + "e" * 64
            with self.assertRaises(ValueError):
                fetch("changed", proof=changed)
            changed = copy.deepcopy(self.fixture.proof)
            changed["contractReceipts"] = [receipts[0]] * 4
            with self.assertRaises(ValueError):
                fetch("duplicate", proof=changed)
            original = self.fixture.qualified["originals"][0]
            original["originalFiles"] = [row for row in original["originalFiles"]
                if not row["relativePath"].endswith("stage/output-manifest.json")]
            with self.assertRaisesRegex(ValueError, "coverage"):
                fetch("missing-coverage")

    def test_checkpoint_requires_real_signature_current_receipt_payload_and_public_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            private, public, metadata = generate_development_key(root / "fixture-key")
            signing = {**metadata, "trustDomain": "release", "keyId": "release-fixture"}
            keys = root / "gradle/release/keys"
            keys.mkdir(parents=True)
            (keys / "release-fixture.pub").write_bytes(public.read_bytes())
            policy = {"schemaVersion": 1, "namespace": signing["namespace"], "algorithm": signing["algorithm"],
                "trustDomain": "release", "activeKey": {"keyId": signing["keyId"],
                    "fingerprint": signing["fingerprint"]}, "retiredKeys": []}
            write_canonical_json(keys.parent / "product-signing-keys.json", policy)
            original = root / "original/aggregate-input"
            original.mkdir(parents=True)
            payload = original / "codex-agent-runtime-0.8.0-manifest.json"
            payload.write_bytes(b"{}\n")
            attestation = original / "codex-agent-runtime-0.8.0.attestation.json"
            value = {"signing": signing, "metadataReceiptSha256": fixtures.POLICY,
                "payload": {"fileName": payload.name, "bytes": payload.stat().st_size,
                            "sha256": sha256_bytes(payload.read_bytes())}}
            write_canonical_json(attestation, value)
            signature = sign_manifest(attestation, private, signing)
            signature.rename(original / "codex-agent-runtime-0.8.0.attestation.sig")
            source = {"producer": {"tree": "a" * 40, "runAttempt": 1}, "workflowSha": "b" * 40,
                      "artifactId": 71, "artifactSha256": fixtures.POLICY}
            spec = {"request": {"versions": {"runtime-release": "0.8.0"}},
                "requalification": {"signedSource": source}, "expectedResult": {"phases": [
                    {**products._identity_record(issuer._REQUALIFIED_AGGREGATE), "receiptSha256": fixtures.POLICY}]}}
            archive_bytes = b""
            def repackage():
                nonlocal archive_bytes
                members = sorted(original.iterdir())
                spec["signedCheckpoint"] = [{"relativePath": "aggregate-input/" + path.name,
                    "bytes": path.stat().st_size, "sha256": sha256_bytes(path.read_bytes())} for path in members]
                raw = io.BytesIO()
                with zipfile.ZipFile(raw, "w") as archive:
                    for path in members:
                        archive.writestr("aggregate-input/" + path.name, path.read_bytes())
                archive_bytes = raw.getvalue()
            @contextmanager
            def opened(*args, **kwargs):
                with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                    yield archive, SimpleNamespace(transferred=len(archive_bytes))
            repackage()
            job = {"name": "product-validation / runtime-aggregate-attestation", "run_attempt": 1}
            with patch.object(products, "_observe_ci_producer_jobs", return_value=[{"run": {}, "jobs": [job]}]), \
                    patch.object(products, "_contract_ci_upload_metadata", return_value={}), \
                    patch.object(products, "_require_artifact_job_window"), \
                    patch("runtime_reference_archive.open_reference_archive", side_effect=opened):
                self.assertEqual(len(archive_bytes), issuer._requalified_signed_checkpoint(spec, root / "valid", root, "fixture"))
                trust = products.ReleaseTrust(keys.parent / "product-signing-keys.json", keys)
                self.assertEqual(len(archive_bytes), issuer._requalified_signed_checkpoint(
                    spec, root / "pinned", root / "untrusted-checkout", "fixture", trust=trust))
                with patch.dict(job, run_attempt=2), self.assertRaisesRegex(ValueError, "another attempt"):
                    issuer._requalified_signed_checkpoint(spec, root / "other", root, "fixture", trust=trust)
                payload.write_bytes(b'{"changed":true}\n')
                repackage()
                with self.assertRaisesRegex(ValueError, "receipt/payload"):
                    issuer._requalified_signed_checkpoint(spec, root / "bad-payload", root, "fixture")
                payload.write_bytes(b"{}\n")
                spec["expectedResult"]["phases"][0]["receiptSha256"] = "sha256:" + "c" * 64
                repackage()
                with self.assertRaisesRegex(ValueError, "receipt/payload"):
                    issuer._requalified_signed_checkpoint(spec, root / "bad-receipt", root, "fixture")
                spec["expectedResult"]["phases"][0]["receiptSha256"] = fixtures.POLICY
                value["metadataReceiptSha256"] = "sha256:" + "d" * 64
                write_canonical_json(attestation, value)
                repackage()
                with self.assertRaisesRegex(ValueError, "SSHSIG"):
                    issuer._requalified_signed_checkpoint(spec, root / "bad-signature", root, "fixture")
                value["metadataReceiptSha256"] = fixtures.POLICY
                write_canonical_json(attestation, value)
                policy["activeKey"] = None
                write_canonical_json(keys.parent / "product-signing-keys.json", policy)
                repackage()
                with self.assertRaises(ValueError):
                    issuer._requalified_signed_checkpoint(spec, root / "bad-key", root, "fixture")

    def collected_sdk_fixture(self):
        """The same synthetic SDK original, admitted by its own run's collector."""
        sdk, _, _, _ = self.fixture.sdk_fixture()
        spec, old = sdk["spec"], sdk["proof"]["controls"]
        request = copy.deepcopy(old["product-resume-state/reuse-wave-request.json"])
        result = copy.deepcopy(old["product-resume-state/reuse-wave-result.json"])
        request["availableObjects"] = [row for row in request["availableObjects"] if row["component"] != "javascript"]
        result["phases"] = [row for row in result["phases"] if row["component"] != "javascript"]
        phase = result["phases"][-1]
        from products.restore import object_relative_path
        member = "runtime-state/reused-carrier/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
        request["availableObjects"][-1]["objectPath"] = qualification._COLLECTED_STATE_HANDOFF + member
        controls = {"runtime-state/reuse-wave-request.json": request, "runtime-state/reuse-wave-result.json": result}
        spec.update(sourceRole="sdk-collect-3", retainedPhaseCount=51)
        return sdk, spec, controls, member

    def test_collected_sdk_root_binds_receipt_object_path_and_exact_scope(self):
        sdk, spec, controls, member = self.collected_sdk_fixture()
        def check(**changes):
            spec["controls"] = [{"relativePath": path, "bytes": len(canonical_json_bytes(value)),
                "sha256": sha256_bytes(canonical_json_bytes(value))} for path, value in controls.items()]
            return qualification._completed_sdk_controls({**spec, **changes}, controls, self.fixture.spec, sdk["original"])
        _, phase, receipt, path = check()
        self.assertEqual(member, path)
        self.assertEqual(phase["receiptSha256"], sha256_bytes(canonical_json_bytes(receipt)))
        with self.assertRaisesRegex(ValueError, "exactly its first SDK phase|successful original resume scope"):
            check(retainedPhaseCount=52)
        with self.assertRaisesRegex(ValueError, "original resume scope"):
            check(producer={**spec["producer"], "pullRequest": spec["producer"]["pullRequest"] + 1})
        available = controls["runtime-state/reuse-wave-request.json"]["availableObjects"][-1]
        good = available["objectPath"]
        for wrong in (member, good.replace("runtime-next", "runtime-other"), good + ".copy"):
            available["objectPath"] = wrong
            with self.subTest(path=wrong), self.assertRaisesRegex(ValueError, "exact collected object member"):
                check()
        available["objectPath"] = good
        check()
        changed = copy.deepcopy(sdk["original"])
        changed["receipt"]["producer"]["runId"] += 1
        with self.assertRaisesRegex(ValueError, "approved iOS receipt"):
            qualification._completed_sdk_controls(spec, controls, self.fixture.spec, changed)
        with self.assertRaisesRegex(ValueError, "fixed receipt"):
            qualification._completed_sdk_controls(spec, controls, self.fixture.spec,
                {**sdk["original"], "receiptSha256": fixtures.POLICY})
        with self.assertRaisesRegex(ValueError, "fixed receipt"):
            check(schemaVersion=True)
        predecessor = controls["runtime-state/reuse-wave-result.json"]["phases"][0]
        with patch.dict(predecessor, objectSha256=fixtures.POLICY), self.assertRaisesRegex(ValueError, "predecessor"):
            check()
        controls["runtime-state/reuse-wave-request.json"]["phaseAuthorities"][-1]["flagsDigest"] = fixtures.POLICY
        with self.assertRaisesRegex(ValueError, "authority"):
            check()

    def test_collected_sdk_root_observes_its_collector_and_orders_a_same_attempt_original(self):
        sdk, spec, _, _ = self.collected_sdk_fixture()
        job = {"name": "product-validation / sdk-collect-3", "id": spec["jobId"],
               "run_attempt": spec["producer"]["runAttempt"]}
        artifact = {"size_in_bytes": spec["artifactBytes"]}
        with patch.object(products, "_observe_ci_producer_jobs", return_value=[{"run": {}, "jobs": [job]}]) as observe, \
                patch.object(products, "_contract_ci_upload_metadata", return_value=artifact) as metadata, \
                patch.object(products, "_require_artifact_job_window"), \
                patch.object(products, "_runtime_original_locator", return_value={}):
            qualification._observe_completed_sdk_resume(spec, "fixture")
        self.assertEqual({"resume": "product-validation / sdk-collect-3"}, observe.call_args.kwargs["jobs_by_phase"])
        self.assertEqual(f"codex-agent-sdk-wave-3-state-{spec['producer']['tree']}-attempt-"
                         f"{spec['producer']['runAttempt']}", metadata.call_args.args[2])
        original = copy.deepcopy(sdk["original"])
        def locators(finished, started):
            return ({"job": {"started_at": started}}, {"job": {"completed_at": finished}})
        early, late = "2026-12-15T06:39:51Z", "2026-12-15T06:39:54Z"
        # An earlier run keeps the ordinary ordering rule untouched.
        self.assertEqual(spec["producer"], qualification._completed_sdk_original_consumer(spec, original))
        original["receipt"]["producer"] = dict(spec["producer"])
        position = qualification._completed_sdk_original_consumer(spec, original)
        self.assertEqual({**spec["producer"], "runAttempt": spec["producer"]["runAttempt"] + 1}, position)
        qualification._require_collected_sdk_order(spec, original, *locators(early, late))
        for finish, start in ((late, early), (early, early), (None, late), (early, None),
                              (early[:-1], late), (early, "malformed")):
            with self.subTest(finish=finish, start=start), self.assertRaises(ValueError):
                qualification._require_collected_sdk_order(spec, original, *locators(finish, start))
        # Only a collector may admit its own attempt's worker.
        for role in ("plan", "resume", "sdk-collect-2", "sdk-collect-30", None):
            other = {**spec, "sourceRole": role}
            if role is None:
                del other["sourceRole"]
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "earlier producer"):
                qualification._observe_completed_sdk_original(original,
                    {"event": "pull_request", "repository": issuer.REPOSITORY},
                    qualification._completed_sdk_original_consumer(other, original), "fixture")

    def test_collected_request_keeps_only_fixed_phases_and_its_own_staging_roots(self):
        request = copy.deepcopy(self.fixture.spec["request"])
        fixed = qualification._phase_records(self.fixture.spec["expectedResult"]["phases"], "fixture")
        base = {field: request[field] for field in ("phaseAuthorities", "pullRequest", "repository",
            "repositoryRevision", "requestType", "schemaVersion", "versions")}
        rows = [{**{field: row[field] for field in (*qualification._PHASE_FIELDS, *qualification._OBJECT_FIELDS)},
                 "objectPath": f"build/runtime-next/handoff/runtime-state/{number}.zip"}
                for number, row in enumerate(fixed.values())]
        base.update(artifactRoot="/runner", repositoryRoot="/runner", availableObjects=rows, requested=[],
            catalogs={"stable": [], "promotedMain": None, "samePr": None, "local": None},
            nativeRuntimeProjectionSource="selected-aggregate",
            runtimeValidationEvidence=[{"product": "runtime", "component": "jvm", "phase": "metadata", "target": "jvm",
                "reports": ["build/runtime-next/handoff/runtime-state/report.json"]}],
            contractEvidence={"attestation": "build/runtime-input/original/product-resume-state/a.json",
                "publicKey": None, "expectedTrustDomain": "release"})
        outside = {"product": "sdk", "component": "sdk-ios", "phase": "binary", "target": "ios"}
        base["phaseAuthorities"] = [*base["phaseAuthorities"], outside]
        value = issuer._collected_frozen_request(base, fixed, "build/state")
        self.assertEqual(50, len(value["availableObjects"]))
        self.assertTrue(all(row["objectPath"].startswith("build/state/runtime-state/") for row in value["availableObjects"]))
        self.assertNotIn(outside, value["phaseAuthorities"])
        self.assertEqual(["build/state/runtime-state/report.json"], value["runtimeValidationEvidence"][0]["reports"])
        self.assertEqual({"attestation": "build/state/product-resume-state/a.json", "publicKey": None,
                          "expectedTrustDomain": "release"}, value["contractEvidence"])
        self.assertEqual("runtime-aggregate", value["requested"][0]["component"])
        for change in (lambda v: v["availableObjects"][0].update(objectPath="build/elsewhere/0.zip"),
                       lambda v: v["availableObjects"][0].update(objectPath="build/runtime-next/handoff/../0.zip"),
                       lambda v: v["catalogs"].update(stable=[{}]),
                       lambda v: v.update(sdkValidationEvidence=[])):
            wrong = copy.deepcopy(base)
            change(wrong)
            with self.assertRaises(ValueError):
                issuer._collected_frozen_request(wrong, fixed, "build/state")

    def test_collected_issuer_rejects_a_changed_root_before_any_download(self):
        import json
        root = Path(issuer.__file__).resolve().parents[1]
        spec = json.loads((root / issuer._REQUALIFIED_FROZEN_SPEC).read_bytes())
        self.assertNotIn("parent", spec["requalification"])
        def drop(v): v["requalification"]["currentOriginals"].pop()
        def repeat(v): v["requalification"]["currentOriginals"][1] = v["requalification"]["currentOriginals"][0]
        changes = {
            "role": lambda v: v["requalification"]["stateSource"].update(sourceRole="plan"),
            "owner": lambda v: v["request"].update(pullRequest=31),
            "baseline": lambda v: v.update(inventoryBaseline="a" * 40),
            "revision": lambda v: v["request"].update(repositoryRevision="a" * 40),
            "repository": lambda v: v["request"].update(repository="another/repository"),
            "signed owner": lambda v: v["requalification"]["signedSource"]["producer"].update(pullRequest=31),
            "missing": drop, "repeated": repeat,
            "receipt": lambda v: v["requalification"]["currentOriginals"][0]["receipt"]["producer"].update(runId=1),
            "scope": lambda v: v["expectedResult"]["phases"].pop(),
            "parent": lambda v: v["requalification"].update(aggregateOriginal={}),
        }
        for name, change in changes.items():
            wrong = copy.deepcopy(spec)
            change(wrong)
            with self.subTest(name), tempfile.TemporaryDirectory() as temporary, \
                    patch.object(issuer, "_ensure_native_issuer_commit") as git, \
                    self.assertRaises(ValueError):
                issuer._issue_collected_frozen(wrong, Path(temporary) / "work", root, "a" * 40, "fixture")
            git.assert_not_called()

    def test_qualification_archive_belongs_to_the_signers_own_pull_request(self):
        """The three specs agree on one owner, and that owner reaches the fresh run check."""
        import json
        data = Path(issuer.__file__).resolve().parent / "tests/data"
        frozen, original, sdk = (json.loads((data / name).read_bytes()) for name in (
            "requalified-frozen-reuse.json", "requalified-sdk-ios-qualification.json",
            "requalified-sdk-completed-resume.json"))
        owner = frozen["request"]["pullRequest"]
        if sdk["schemaVersion"] == 1:
            self.assertEqual(("sdk-collect-3", 51), (sdk["sourceRole"], sdk["retainedPhaseCount"]))
            self.assertEqual(original["receiptSha256"], sdk["completedPhase"]["receiptSha256"])
            issuers = (sdk["producer"], sdk["sdkInputs"]["source"]["producer"],
                       sdk["sdkInputs"]["runtimeSource"]["producer"])
        else:
            self.assertEqual(4, sdk["schemaVersion"])
            issuers = (sdk["source"]["producer"], sdk["contractControls"]["producer"])
        self.assertEqual({owner}, {value["pullRequest"] for value in (
            frozen["requalification"]["stateSource"]["producer"], frozen["requalification"]["signedSource"]["producer"],
            original["receipt"]["producer"], *issuers,
            *(row["receipt"]["producer"] for row in frozen["requalification"]["currentOriginals"]))})
        commit, tree = "c" * 40, "d" * 40
        answers = {"commits": {"sha": commit, "tree": {"sha": tree}},
            "attempts": {"id": 7, "run_attempt": 1, "path": ".github/workflows/portable-reuse-proof.yml",
                "event": "pull_request", "pull_requests": [{"number": owner}],
                "repository": {"full_name": issuer.REPOSITORY, "fork": False},
                "head_repository": {"full_name": issuer.REPOSITORY, "fork": False}}}
        def read(url, token):
            return answers["commits" if "/commits/" in url else "attempts"]
        class Reached(Exception):
            pass
        for number, outcome in ((owner, Reached), (owner + 1, ValueError)):
            with tempfile.TemporaryDirectory() as temporary, patch.object(products, "api_json", side_effect=read), \
                    patch.object(products, "paginated_items", return_value=[]), \
                    patch.object(products, "run_matches_pr", side_effect=lambda run, pull: pull == owner), \
                    patch.object(products, "_require_ci_workflow_reference", side_effect=Reached), \
                    self.assertRaises(outcome):
                qualification._fetch_qualification_archive(Path(temporary) / "q", artifact_id=1,
                    artifact_sha256="sha256:" + "a" * 64, run_id=7, run_attempt=1, signer_commit=commit,
                    source_commit=commit, token="fixture", owner_pull_request=number)


class CollectedRootTest(unittest.TestCase):
    """Small objects, real ZIP/shard/receipt checks and GitHub admission over local records."""
    signer, consumer = "b" * 40, "c" * 40

    @staticmethod
    def zipped(files):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as output:
            for path, raw in files.items():
                output.writestr(path, raw)
        return stream.getvalue()

    def upload(self, name, raw, job, *, run=7, start="10:00", end="10:10"):
        number = len(self.bodies) + 1
        self.bodies[number] = raw
        self.jobs[number] = dict(id=number, name=job, run_id=run, run_attempt=1, head_sha="f" * 40,
            status="completed", conclusion="success", started_at=f"2026-12-15T{start}:00Z",
            completed_at=f"2026-12-15T{end}:00Z")
        self.artifacts[number] = dict(id=number, name=name, digest=sha256_bytes(raw), size_in_bytes=len(raw),
            expired=False, created_at=f"2026-12-15T{start}:30Z", workflow_run=dict(id=run, head_sha="f" * 40),
            archive_download_url=f"https://api.github.com/repos/{issuer.REPOSITORY}/actions/artifacts/{number}/zip")
        return dict(artifactId=number, artifactSha256=sha256_bytes(raw))

    def api(self, url, token):
        repo = dict(full_name=issuer.REPOSITORY, fork=False)
        head = dict(sha="f" * 40, ref="fixture", repo=repo)
        base = dict(sha="1" * 40, ref="main", repo=repo)
        if "/actions/artifacts/" in url:
            return self.artifacts[int(url.split("/")[-1])]
        if "/git/commits/" in url:
            return dict(sha=url.split("/")[-1], tree={"sha": self.producer["tree"]}, parents=[base, head])
        if "/actions/runs/" in url:
            run = int(url.split("/runs/")[1].split("/")[0])
            path, workflow, sha = (("ci", ".github/workflows/product-validation.yml", self.workflow) if run == 7
                else ("portable-reuse-proof", issuer.ISSUER_WORKFLOW, self.signer))
            return dict(id=run, run_attempt=1, event="pull_request", path=f".github/workflows/{path}.yml",
                status="completed", conclusion="failure", head_sha=head["sha"], head_branch=head["ref"],
                repository=repo, head_repository=repo, pull_requests=[dict(number=self.owner, base=base, head=head)],
                referenced_workflows=[dict(path=f"{issuer.REPOSITORY}/{workflow}@{sha}", sha=sha)])
        if url.endswith("/pulls/40"):
            return dict(number=40, head=head, base=base, state="open", merged=False)
        if "/compare/" in url:
            ancestor = {"sha": url.split("/compare/")[1][:40]}
            return dict(base_commit=ancestor, merge_base_commit=ancestor, behind_by=0, status="identical")
        self.fail(url)

    def setUp(self):
        from products import inventory, restore, reuse, verified_evidence
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fixture = RequalifiedFrozenReuseTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.frozen = frozen = fixture.fixture.spec
        self.owner, self.workflow = 40, "7d380a87d16f84c738110b61d720e1ee929ee14e"
        self.producer = producer = dict(repository=issuer.REPOSITORY, event="pull_request", pullRequest=40,
            workflowPath=".github/workflows/ci.yml", runId=7, runAttempt=1, commit="d" * 40, tree="e" * 40)
        self.jobs, self.artifacts, self.bodies = {}, {}, {}
        request = frozen["request"]
        request.update(pullRequest=40, runtimeValidationEvidence=[], nativeRuntimeProjectionSource="selected-aggregate",
            artifactRoot=".", repositoryRoot=".")
        frozen["inventoryBaseline"] = producer["commit"]
        sdk, self.spec, controls, _ = fixture.collected_sdk_fixture()
        self.original = sdk["original"]
        self.original["receipt"]["outputs"] = fixtures.phase_receipt()["outputs"]
        self.spec.update(producer=producer, workflowSha=self.workflow)
        state, contract, originals = {}, {}, []
        stage = self.root / "stage"
        (stage / "payload").mkdir(parents=True)
        (stage / "payload/value.bin").write_bytes(b"a")
        suffix = producer["tree"] + "-attempt-1"
        result = frozen["expectedResult"]
        rows = result["phases"] + [controls["runtime-state/reuse-wave-result.json"]["phases"][-1]]
        for row in rows:
            instance = products._identity(row)
            receipt = (self.original["receipt"] if instance.product == "sdk" else fixture.fixture.receipts[instance])
            receipt["producer"] = producer
            raw = canonical_json_bytes(receipt)
            manifest = {"schemaVersion": 1, **{k: receipt[k] for k in (*fixtures.FIELDS, "productVersion", "outputs")}}
            write_canonical_json(stage / "output-manifest.json", manifest)
            body = self.root / "body.zip"
            restore._write_object(stage, raw, body)
            row.update(receiptSha256=sha256_bytes(raw), objectSha256=sha256_bytes(body.read_bytes()))
            path = restore.object_relative_path(row["buildKey"], row["receiptSha256"])
            desc = {k: row[k] for k in (*fixtures.FIELDS, *issuer._OBJECT_FIELDS)}
            member = "runtime-state/reused-carrier/" + path
            if instance.product != "sdk":
                state[member] = body.read_bytes()
                next(r for r in request["availableObjects"] if products._identity(r) == instance).update(
                    **desc, objectPath=issuer._COLLECTED_STATE_HANDOFF + member)
            if instance.product == "contract":
                prefix = f"inputs/predecessors/contract-contract-{instance.phase}-common/"
                contract.update({prefix + "phase-receipt.json": raw, prefix + "stage/payload/value.bin": b"a",
                                 prefix + "stage/output-manifest.json": canonical_json_bytes(manifest)})
                continue
            shard = {"shard/phase-receipt.json": raw, "shard/" + path: body.read_bytes(),
                     "shard/phase-object.json": canonical_json_bytes(dict(desc, schemaVersion=1, objectPath=path))}
            worker = "product-validation / " + "-".join(getattr(instance, k) for k in fixtures.FIELDS)
            pin = self.upload(products._worker_artifact_prefix(instance.product, instance) +
                row["buildKey"][7:] + "-" + suffix, self.zipped({**contract, **shard}), worker)
            if instance.product == "runtime":
                originals.append(dict(pin, receipt=receipt, workflowSha=self.workflow))
            else:
                self.original.update(**pin, receiptSha256=row["receiptSha256"], objectSha256=row["objectSha256"],
                                     workflowSha=self.workflow)
                self.spec["completedPhase"] = desc
                self.member, self.sdk_body = member, body.read_bytes()
        source = dict(workflowSha=self.workflow, producer=producer)
        trust = products.ReleaseTrust(self.root / "keyring", self.root / "keys")
        trust.keyring.write_bytes(b"fixture")
        trust.keys.mkdir()
        (trust.keys / "key.pub").write_bytes(b"key")
        evidence = request["contractEvidence"]
        for field in evidence.keys() - {"expectedTrustDomain"}:
            evidence[field] = issuer._COLLECTED_STATE_HANDOFF + "product-resume-state/" + field
        state.update({"product-resume-state/keyring": b"fixture", "product-resume-state/keysDirectory/key.pub": b"key",
            "runtime-state/producer.json": canonical_json_bytes(producer),
            "runtime-state/reuse-wave-request.json": canonical_json_bytes(request),
            "runtime-state/reuse-wave-result.json": canonical_json_bytes(result),
            "product-resume-inputs/plan/impact-plan.json": b"{}"})
        self.state = state
        raw = self.zipped(state)
        pin = self.upload("codex-agent-runtime-wave-5-state-" + suffix, raw, "product-validation / runtime-collect-5")
        self.state_source = dict(source, **pin, jobId=pin["artifactId"], artifactBytes=len(raw), sourceRole="runtime-collect-5")
        frozen["requalification"] = dict(stateSource=self.state_source, signedSource=source, currentOriginals=originals)
        frozen["request"] = issuer._collected_frozen_request(request, set(fixture.fixture.receipts), "build/collected-state")
        sdk_request = controls["runtime-state/reuse-wave-request.json"]
        sdk_request.update(repositoryRevision=producer["commit"], availableObjects=[*request["availableObjects"],
            dict(desc, objectPath=issuer._COLLECTED_STATE_HANDOFF + self.member)])
        controls["runtime-state/reuse-wave-result.json"]["phases"] = copy.deepcopy(rows)
        self.controls = controls
        self.bind_sdk()
        self.inputs = {"runtime-capture/plan/impact-plan.json": b"{}", "runtime-capture/capture-transport.json": b"{}"}
        for instance, receipt in fixture.fixture.receipts.items():
            if instance.product == "contract":
                name = f"sdk-inputs/inputs/contractAttestation/execution-closure/receipts/{instance.phase}.json"
                self.inputs[name] = canonical_json_bytes(receipt)
        inputs = self.zipped(self.inputs)
        pin = self.upload("codex-agent-sdk-inputs-" + suffix, inputs, "product-validation / sdk-inputs")
        self.spec["sdkInputs"].update(source=dict(source, **pin), jobId=pin["artifactId"], bytes=len(inputs))
        self.files = {issuer._REQUALIFIED_FROZEN_SPEC: frozen, "sdk.json": self.spec, "ios.json": self.original}
        self.authorities = issuer._phase_records(sdk_request["phaseAuthorities"], "fixture")
        def listing(url, key, token):
            run = int(url.split("/runs/")[1].split("/")[0])
            if key == "jobs":
                return [j for j in self.jobs.values() if j["run_id"] == run]
            self.assertEqual("artifacts", key)
            return list(self.artifacts.values())
        def blob(root, commit, path, **kwargs):
            self.assertEqual(self.signer, commit)
            return canonical_json_bytes(self.files[path])
        def read(path, **kwargs):
            return canonical_json_bytes(self.files[path.relative_to(Path(issuer.__file__).resolve().parents[1]).as_posix()])
        self.enterContext(patch.dict("os.environ", dict(GITHUB_RUN_ID="8", GITHUB_RUN_ATTEMPT="1",
            CODEX_AGENT_PINNED_READS="", QUALIFICATION_ISSUER_PATH=issuer.ISSUER_WORKFLOW,
            QUALIFICATION_ISSUER_REPOSITORY=issuer.REPOSITORY, QUALIFICATION_ISSUER_SHA=self.signer)))
        for target, name, value in (
                (issuer, "_compatible_verifier", True), (issuer, "_ensure_native_issuer_commit", None),
                (issuer, "_sdk_completed_spec_path", "sdk.json"), (issuer, "_sdk_original_spec_path", "ios.json"),
                (issuer, "_frozen_spec_path", issuer._REQUALIFIED_FROZEN_SPEC),
                (inventory, "tree_entries", ()), (products, "_versions", request["versions"]),
                (products, "_release_trust", trust), (verified_evidence, "_source_identity", fixtures.POLICY),
                (verified_evidence, "_authority_root", self.root / "authority"),
                (verified_evidence, "native_cache_root", self.root / "cache"),
                (products, "_validate_plan", dict(producer, remoteBuildAuthorized=True,
                    validationCommit=producer["commit"], validationTree=producer["tree"]))):
            self.enterContext(patch.object(target, name, return_value=value))
        self.enterContext(patch.object(products, "api_json", side_effect=self.api))
        self.enterContext(patch.object(products, "paginated_items", side_effect=listing))
        self.enterContext(patch.object(products, "_authorities", side_effect=lambda root, rev, phases:
            ([self.authorities[i] for i in phases], None)))
        self.enterContext(patch.object(inventory, "git_regular_blob_bytes", side_effect=blob))
        self.enterContext(patch.object(reuse, "_phase_git_inventories", side_effect=lambda root, rev, phases:
            {i: [] for i in phases}))
        self.advance = self.enterContext(patch.object(reuse, "advance_reuse", return_value=(result, {})))
        self.download = self.enterContext(patch.object(products, "download_artifact",
            side_effect=lambda artifact, token: self.bodies[artifact["id"]]))
        self.enterContext(patch.object(products, "download_artifact_to_file",
            side_effect=lambda artifact, token, destination, **kw: destination.write_bytes(self.bodies[artifact["id"]])))
        self.read = read

    def bind_sdk(self):
        if self.spec["jobId"] in self.jobs:
            self.jobs[self.spec["jobId"]]["name"] = "previous fixture job"
        files = {path: canonical_json_bytes(value) for path, value in self.controls.items()}
        self.spec["controls"] = [dict(relativePath=path, bytes=len(raw), sha256=sha256_bytes(raw))
                                 for path, raw in files.items()]
        raw = self.zipped({**files, self.member: self.sdk_body})
        pin = self.upload("codex-agent-sdk-wave-3-state-" + self.producer["tree"] + "-attempt-1", raw,
                          "product-validation / sdk-collect-3", start="10:11", end="10:20")
        self.spec.update(**pin, artifactBytes=len(raw), jobId=pin["artifactId"])

    def issue_runtime(self, name):
        work = self.root / name
        with patch.object(issuer, "subprocess") as git, redirect_stdout(io.StringIO()), \
                patch.object(issuer, "_requalified_signed_checkpoint", return_value=42):
            git.run.side_effect = lambda args, **kw: Path(args[-1]).mkdir() if "clone" in args else None
            git.check_output.return_value = self.producer["tree"]
            return issuer._issue_collected_frozen(self.frozen, work, self.root, self.signer, "fixture")

    def issue_sdk(self, name):
        with patch.object(issuer, "subprocess") as git, redirect_stdout(io.StringIO()), \
                patch.object(issuer, "read_regular_file_bytes", side_effect=self.read), \
                patch("sdk_handoff._ensure_observed_sdk_commit"), \
                patch.object(products, "_sdk_binding_source_inventory", return_value=(
                    [dict(relativePath=k, bytes=len(v), sha256=sha256_bytes(v)) for k, v in sorted(self.inputs.items())],
                    [], b"{}")):
            git.check_output.return_value = self.signer
            return issuer.issue_completed_sdk(self.root / name, "fixture")

    def native_proofs(self):
        report = self.issue_runtime("runtime")
        self.assertEqual(47, report["downloadedArtifactCount"])
        self.assertEqual(50, len(self.advance.call_args.args[2]))
        self.assertNotIn("completed_frozen", self.advance.call_args.kwargs)
        self.assertEqual(len(self.sdk_body), self.issue_sdk("sdk")["verifiedObjectBytes"])
        subjects = {}
        def publish(directory, name, job, run, subject):
            files = {p.name: p.read_bytes() for p in (self.root / directory).glob("*.json")
                     if not p.name.startswith("current-")}
            subjects[subject] = files[subject]
            files["bundle.jsonl"] = subject.encode()
            pin = self.upload(f"{name}-{run}-1", self.zipped(files), job, run=run)
            return dict(pin, runId=run, runAttempt=1, signerCommit=self.signer, sourceCommit=self.signer)
        frozen = publish("runtime", "reuse-qualification", "cold / qualify", 8, "qualification.json")
        sdk = publish("sdk", "sdk-completed-reuse", "completion / completed-sdk", 9, "completion.json")
        def verify(raw, bundle, name, *, signer_commit, source_commit):
            self.assertEqual((subjects[name], name.encode(), self.signer, self.signer),
                             (raw, bundle, signer_commit, source_commit))
        @contextmanager
        def opened(artifact, token):
            self.assertEqual(self.spec["sdkInputs"]["source"]["artifactId"], artifact["id"])
            with zipfile.ZipFile(io.BytesIO(self.bodies[artifact["id"]])) as archive:
                yield archive, None
        self.enterContext(patch.object(issuer, "_authenticate_native_subject", side_effect=verify))
        self.enterContext(patch("runtime_reference_archive.open_reference_archive", side_effect=opened))
        self.enterContext(patch("hydrated_evidence.copy", return_value=False))
        self.download.reset_mock()
        return frozen, sdk, sha256_bytes(subjects["completion.json"])

    def test_issue_and_fetch_collected_root(self):
        import completed_sdk_reuse as completed
        frozen, sdk, digest = self.native_proofs()
        def fetch(name):
            destination = self.root / name
            destination.mkdir()
            return issuer.fetch_completed_frozen(destination / "native", consumer_commit=self.consumer,
                verifier_policy_sha256=fixtures.POLICY, repository_root=self.root, revision=self.consumer,
                sdk_completion=sdk, requalification_baseline=self.signer, token="fixture",
                **issuer._native_pin_arguments(frozen))
        cap, report = fetch("good")
        self.assertEqual((50, 1, 0, [], self.signer), tuple(report[key] for key in (
            "completedFrozenPhases", "completedSdkPhases", "productBodiesDownloaded",
            "invalidatedPhases", "requalificationBaseline")))
        self.assertEqual(51, len(cap.completed_phases()))
        self.assertEqual(self.original["receipt"], cap.envelope(self.spec["completedPhase"])["receipt"])
        self.assertCountEqual([frozen["artifactId"], sdk["artifactId"]],
                              [c.args[0]["id"] for c in self.download.call_args_list])
        policy = dict(schemaVersion=1, kind="sdk-checkpoint-owner", issuerCommit=self.consumer,
            collectorWorkflowSha=self.consumer, parent=sdk, bootstrap=sdk, parentProofSha256=digest,
            bootstrapProofSha256=digest, collectors=["product-validation / sdk-collect-5"])
        self.assertEqual(policy, completed.validate_checkpoint_owner(policy))
        with self.assertRaisesRegex(ValueError, "different parent and bootstrap"):
            completed.validate_checkpoint_owner(dict(policy, parentProofSha256=fixtures.POLICY))
        self.owner = 31
        with self.assertRaisesRegex(ValueError, "issuer attempt"):
            fetch("wrong-owner")
        self.owner = 40
        consumer = dict(self.producer, runId=10)
        # PR 40's own pinned original passes the same admitted-scope gate as PR 31's.
        with patch.object(issuer.CompletedFrozenReuse, "check_consumer"), \
                patch.object(issuer.CompletedFrozenReuse, "admitted_pull_request", return_value=41), \
                self.assertRaisesRegex(ValueError, "admitted scope"):
            cap.observe_sdk(plan=self.producer, producer=consumer, token="fixture")
        with patch.object(issuer.CompletedFrozenReuse, "check_consumer"), \
                patch.object(issuer.CompletedFrozenReuse, "admitted_pull_request", return_value=40), \
                patch.dict(self.jobs[self.original["artifactId"]], run_attempt=2), \
                self.assertRaisesRegex(ValueError, "another attempt"):
            cap.observe_sdk(plan=self.producer, producer=consumer, token="fixture")
        # Attempt is deliberately absent from legacy serialized locators. Recheck the live jobs.
        for key, job in (("collector", self.spec["jobId"]), ("worker", self.original["artifactId"]),
                         ("inputs", self.spec["sdkInputs"]["jobId"]), ("issuer", sdk["artifactId"])):
            for attempt in (None, True, 2):
                with self.subTest(job=key, attempt=attempt), patch.dict(self.jobs[job], run_attempt=attempt), \
                        self.assertRaisesRegex(ValueError, "attempt"):
                    fetch(f"wrong-{key}-{attempt}")

    def test_collector_cannot_sign_an_unverified_object_or_different_receipt(self):
        # Even when all *outer* pins agree, the receipt inside the admitted object must match.
        with zipfile.ZipFile(io.BytesIO(self.sdk_body)) as z:
            files = {name: z.read(name) for name in z.namelist()}
        for name, member in (("receipt", "phase-receipt.json"), ("output", "stage/payload/value.bin")):
            self.sdk_body = self.zipped({**files, member: b"x"})
            digest = sha256_bytes(self.sdk_body)
            for row in (self.original, self.spec["completedPhase"],
                        self.controls["runtime-state/reuse-wave-result.json"]["phases"][-1],
                        self.controls["runtime-state/reuse-wave-request.json"]["availableObjects"][-1]):
                row["objectSha256"] = digest
            self.bind_sdk()
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, "receipt digest|allow-list"):
                self.issue_sdk(name)
            self.assertFalse((self.root / name / "completion.json").exists())

    def test_same_attempt_requires_exact_worker_workflow_and_strict_order_before_signing(self):
        worker = self.jobs[self.original["artifactId"]]
        with patch.dict(worker, completed_at="2026-12-15T10:11:00Z"), self.assertRaisesRegex(ValueError, "strictly"):
            self.issue_sdk("equal")
        with patch.dict(self.original, workflowSha="a" * 40), self.assertRaisesRegex(ValueError, "fixed workflow"):
            self.issue_sdk("fallback")
        with patch.dict("os.environ", CODEX_AGENT_PINNED_READS=str(self.root)):
            for issue in (self.issue_runtime, self.issue_sdk):
                with self.subTest(issue=issue), self.assertRaisesRegex(ValueError, "live GitHub"):
                    issue("offline")

    def test_sdk_fetch_rechecks_strict_order_even_if_the_signed_times_match_github(self):
        self.issue_sdk("sdk")
        proof = issuer.load_canonical_json_bytes((self.root / "sdk/completion.json").read_bytes())
        worker = self.jobs[self.original["artifactId"]]
        worker["completed_at"] = proof["original"]["job"]["completed_at"] = proof["source"]["job"]["started_at"]
        with self.assertRaisesRegex(ValueError, "strictly"):
            issuer._validate_completed_sdk(proof, {"signer_commit": self.signer}, root=self.root,
                revision=self.signer, frozen=self.frozen, token="fixture")

    def test_runtime_rejects_jobs_from_another_attempt(self):
        worker = self.frozen["requalification"]["currentOriginals"][0]["artifactId"]
        for number in (self.state_source["jobId"], worker):
            with self.subTest(job=number), patch.dict(self.jobs[number], run_attempt=2), \
                    self.assertRaisesRegex(ValueError, "another attempt"):
                self.issue_runtime(f"job-{number}")

    def test_runtime_rejects_owning_input_drift_before_any_transfer(self):
        from products import inventory
        with patch.object(inventory, "tree_entries", side_effect=[(), (("settings.gradle.kts", "changed"),)]), \
                self.assertRaisesRegex(ValueError, "owning inventory"):
            self.issue_runtime("changed")
        self.download.assert_not_called()
        self.advance.assert_not_called()

    def test_runtime_rejects_original_shard_with_a_different_receipt_or_object(self):
        original = self.frozen["requalification"]["currentOriginals"][0]
        number = original["artifactId"]
        with zipfile.ZipFile(io.BytesIO(self.bodies[number])) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        body = next(name for name in files if name.endswith(".zip"))
        for name, member, error in (("receipt", "shard/phase-receipt.json", "shard receipt digest"),
                                    ("body", body, "object SHA-256")):
            raw = self.zipped({**files, member: b"changed"})
            self.bodies[number] = raw
            self.artifacts[number].update(digest=sha256_bytes(raw), size_in_bytes=len(raw))
            original["artifactSha256"] = sha256_bytes(raw)
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, error):
                self.issue_runtime(name)
            self.assertFalse((self.root / name / "qualification.json").exists())

    def test_collected_state_rejects_changed_snapshot_oversized_plan_trust_or_body(self):
        from products import inventory
        real = inventory.verified_zip_contents
        def changed(*args, **kwargs):
            rows, controls, identity = real(*args, **kwargs)
            if mutation == "snapshot":
                identity["sha256"] = fixtures.POLICY
            else:
                next(row for row in rows if row["relativePath"].endswith("impact-plan.json"))["bytes"] = issuer.LIMIT + 1
            return rows, controls, identity
        for mutation, error in (("snapshot", "archive changed"), ("plan", "control bound")):
            if mutation == "snapshot":
                with patch.object(inventory, "verified_zip_contents", side_effect=changed), \
                        self.assertRaisesRegex(ValueError, error):
                    self.issue_sdk("sdk-snapshot")
            with self.subTest(mutation=mutation), patch.object(inventory, "verified_zip_contents", side_effect=changed), \
                    self.assertRaisesRegex(ValueError, error):
                self.issue_runtime(mutation)
        first = next(name for name in self.state if name.endswith(".zip"))
        for name, member, error in (("trust", "product-resume-state/keyring", "Contract trust"),
                                    ("body", first, "object SHA-256")):
            raw = self.zipped({**self.state, member: b"changed"})
            number = self.state_source["artifactId"]
            self.bodies[number] = raw
            self.artifacts[number].update(digest=sha256_bytes(raw), size_in_bytes=len(raw))
            self.state_source.update(artifactSha256=sha256_bytes(raw), artifactBytes=len(raw))
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, error):
                self.issue_runtime(name)
        self.advance.assert_not_called()

    def test_runtime_worker_cannot_use_reviewed_fallback_or_cached_upload(self):
        original = self.frozen["requalification"]["currentOriginals"][0]
        with patch.dict(original, workflowSha="a" * 40), self.assertRaisesRegex(ValueError, "fixed workflow"):
            self.issue_runtime("fallback")
        # The first run left a valid sealed original. A previous download cannot count for this phase.
        with self.assertRaisesRegex(ValueError, "fresh download"):
            self.issue_runtime("warm")
        for name in ("fallback", "warm"):
            self.assertFalse((self.root / name / "qualification.json").exists())


if __name__ == "__main__":
    unittest.main()
