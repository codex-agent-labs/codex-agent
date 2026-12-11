"""Transport-only checks for observed original iOS package and binary uploads.

The local plan and official API responses are synthetic.  These tests exercise
the existing plan, observation, ZIP, and phase-shard gates, but deliberately do
not treat retained execution or descriptor bytes as package-content admission.
"""

from copy import deepcopy
from contextlib import contextmanager, nullcontext
import json
import io
from pathlib import Path
import unittest
import zipfile
from unittest.mock import patch

from ci.tests import test_runtime_aggregate_upload as fixture
from ci.tests.product_chain_support import write_receipt
from products.inventory import (
    canonical_json_bytes, publish_regular_tree, regular_file_inventory, sha256_bytes, snapshot_regular_tree,
)
from products.receipt import write_output_manifest
from products.restore import PHASE_PLAN_KEYS, finalize_phase_object


capture = fixture.capture


class SdkIosPackageUploadTest(unittest.TestCase):
    # Reuse only the compact synthetic official-API setup, not its test methods.
    api = fixture.RuntimeAggregateUploadTest.api
    archive = fixture.RuntimeAggregateUploadTest.archive
    phase = "package"
    target = "ios"

    def setUp(self):
        fixture.RuntimeAggregateUploadTest.setUp(self)
        self.jobs[0]["name"] = f"product-validation / sdk-sdk-ios-{self.phase}-{self.target}"
        stage = self.root / f"original-{self.phase}-stage"
        if self.phase == "package":
            (stage / "outputs/apple").mkdir(parents=True)
            (stage / "outputs/apple/CodexAgentPackage-0.3.0.zip").write_bytes(
                b"opaque original iOS package bytes\x00\xff"
            )
            output_roots = {"apple": "outputs/apple"}
        elif self.phase == "validation":
            (stage / "outputs/validation").mkdir(parents=True)
            (stage / "outputs/validation/apple-validation.json").write_bytes(b"opaque semantic content\n")
            output_roots = {"apple-validation-content": "outputs/validation"}
        else:
            for target, contents in (
                ("ios-arm64", b"original device framework\x00\xff"),
                ("ios-simulator-arm64", b"original simulator framework\x00\xff"),
            ):
                framework = stage / f"outputs/apple-binary/{target}/CodexAgent.framework"
                framework.mkdir(parents=True)
                (framework / "CodexAgent").write_bytes(contents)
            output_roots = {"apple-binary": "outputs/apple-binary"}
        manifest = write_output_manifest(
            stage, "sdk", "sdk-ios", self.phase, self.target, "0.3.0", output_roots,
        )
        selected = write_receipt(
            self.root / f"selected-{self.phase}-receipt.json",
            product="sdk", component="sdk-ios", phase=self.phase, target=self.target,
            outputs=manifest["outputs"], upstream=[], version="0.3.0",
            version_identity="0.3.0", context={"producer": self.producer},
        )
        phase = {name: selected[name] for name in PHASE_PLAN_KEYS}
        shard = self.root / "original-shard"
        descriptor = finalize_phase_object(
            stage_root=stage, phase_plan=phase, producer=self.producer,
            product_version="0.3.0", trust_domain="development", destination=shard,
        )
        self.receipt_path = shard / "phase-receipt.json"
        self.receipt_bytes = descriptor["receiptBytes"]
        self.files = {
            **{
                f"shard/{row['relativePath']}": (shard / row["relativePath"]).read_bytes()
                for row in regular_file_inventory(shard)
            },
            "worker/gradle.log": b"",
            "worker/stdout.bin": b"",
            "worker/stderr.bin": b"original stderr bytes\x00\xff",
        }
        if self.phase == "package":
            self.files.update({
                "package-execution/events/00-toolchain-before-xcode/combined.bin": b"",
                # Transport capture does not independently interpret this descriptor.
                "apple-package-execution.json": b"opaque descriptor retained for later admission\n",
            })
        elif self.phase == "validation":
            self.files.update({
                "context/execution-context.json": b"opaque context for independent replay\n",
                "execution/apple-validation-evidence.zip": b"opaque original execution archive\x00\xff",
                "originals/package/transport.zip": b"original package upload",
            })
        else:
            self.files.update({
                "native-original/ios-rust-device/codex-agent-ios-arm64.a":
                    b"!<arch>\noriginal native archive\x00\xff",
                "native-original/ios-rust-device/stdout.bin": b"",
                "native-original/ios-rust-simulator/stderr.bin": b"",
            })
        self.artifact["name"] = (
            f"codex-agent-sdk-worker-sdk-ios-{self.phase}-{self.target}-"
            f"{selected['buildKey'].removeprefix('sha256:')}-{self.producer['tree']}-attempt-2"
        )
        self.receipt_hash_field = f"{self.phase}ReceiptSha256"
        self.original_plan = self.plan_path.read_bytes()
        self.archive()

    def call(self, **changes):
        arguments = {
            f"{self.phase}_receipt_path": self.receipt_path,
            "artifact_id": 701,
            "artifact_sha256": self.artifact["digest"],
            "trusted_workflow_sha": self.pin,
            "repository_root": self.root,
            "environ": {"GITHUB_RUN_ID": "unrelated-current-run"},
            "token": "synthetic-token",
            **changes,
        }
        from ci.tests.range_archive_support import official_ranges
        with patch.object(capture, "_validate_plan", return_value=self.plan), \
                patch("reuse.api_request", side_effect=self.api), official_ranges(self), \
                patch.object(capture, "download_artifact_to_file",
                    side_effect=lambda artifact, token, destination, **kwargs:
                        Path(destination).write_bytes(self.raw)):
            return getattr(capture, f"capture_sdk_ios_{self.phase}_upload")(
                self.plan_path, self.output, **arguments,
            )

    def test_reviewed_original_workflow_rotation_keeps_exact_upload(self):
        original_pin = "de7be70f78755f05e91661c0c8405604cf4f63a2"
        current_pin = "65434c16fd01b00cf51cf41def0e4d7e7ab70821"
        self.run["referenced_workflows"] = [{
            "path": "codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority",
            "sha": original_pin, "ref": "refs/heads/reuse-authority"}]
        with patch.object(self, "api", wraps=self.api) as http:
            result = self.call(trusted_workflow_sha=current_pin)
        self.assertEqual(self.producer, result["captureProducer"])
        self.assertEqual(self.run, result["observed"][0]["run"])
        self.assertEqual(self.receipt_bytes, (self.output / "original/shard/phase-receipt.json").read_bytes())
        self.assertEqual(self.raw, (self.output / "transport.zip").read_bytes())
        self.assertEqual(1, sum(call.args[0].endswith("/runs/71/attempts/2") for call in http.call_args_list))
        self.assertIsNone(capture._CI_OBSERVATIONS.get())

    def test_rotated_original_still_rejects_unreviewed_or_failed_source_before_download(self):
        original_pin = "de7be70f78755f05e91661c0c8405604cf4f63a2"
        current_pin = "65434c16fd01b00cf51cf41def0e4d7e7ab70821"
        self.run["referenced_workflows"] = [{
            "path": "codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority",
            "sha": original_pin, "ref": "refs/heads/reuse-authority"}]
        baseline = deepcopy((self.run, self.jobs))
        for change in ("unknown-pin", "wrong-path", "failed-job", "wrong-attempt", "invalid-caller"):
            self.run, self.jobs = deepcopy(baseline)
            if change == "unknown-pin": self.run["referenced_workflows"][0]["sha"] = "d" * 40
            elif change == "wrong-path": self.run["referenced_workflows"][0]["path"] = "other/workflow"
            elif change == "failed-job": self.jobs[0]["conclusion"] = "failure"
            elif change == "wrong-attempt": self.run["run_attempt"] += 1
            with self.subTest(change=change), patch.object(capture, "_reuse_contract_ci_upload") as download, \
                    self.assertRaises(ValueError):
                self.call(trusted_workflow_sha=None if change == "invalid-caller" else current_pin)
            download.assert_not_called()
            self.assertFalse(self.output.exists())

    def test_native_original_uses_one_fresh_job_listing_and_keeps_exact_job_identity(self):
        import completed_sdk_reuse as completed
        receipt = json.loads(self.receipt_bytes)
        base = self.jobs[0]['name']
        rendered = f"{base} ({receipt['buildKey']}, ..."
        self.jobs[0]['name'] = rendered[:118] + '...' if len(rendered) > 121 else rendered
        original = {'artifactId': self.artifact['id'], 'artifactSha256': self.artifact['digest'],
                    'jobId': self.jobs[0]['id'], 'workflowSha': self.pin}
        with patch('reuse.api_request', side_effect=self.api) as http, \
                patch.object(capture, '_download_contract_ci_upload', side_effect=AssertionError('body')):
            artifact, observed, locator = completed.observe_original(original, receipt, 'synthetic-token')
            self.assertEqual(self.artifact, artifact)
            self.assertEqual(self.jobs, observed[0]['jobs'])
            queries = [call.args[0] for call in http.call_args_list if '/jobs?' in call.args[0]]
            self.assertEqual(1, len(queries))
            with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                completed.observe_original({**original, 'jobId': original['jobId'] + 1}, receipt, 'synthetic-token')
            self.jobs.append({**self.jobs[0], 'id': self.jobs[0]['id'] + 1})
            with self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                completed.observe_original(original, receipt, 'synthetic-token')

    def test_retained_upload_consistency_preserves_bytes_without_observation(self):
        self.call()
        before = regular_file_inventory(self.output, allow_empty=True)
        with patch.object(capture, "_observe_ci_producer_jobs", side_effect=AssertionError("network")), \
                patch.object(capture, "_download_contract_ci_upload", side_effect=AssertionError("network")):
            capture.verify_retained_sdk_ios_upload(self.output, self.receipt_bytes)
        self.assertEqual(before, regular_file_inventory(self.output, allow_empty=True))

    def test_historical_package_plan_uses_exact_original_git_without_changing_checkout(self):
        if self.phase != 'package':
            self.skipTest('historical selection is package-only')
        import shutil
        import subprocess
        from ci.tests.test_product_reuse_adapter import impact_plan
        def git(*args):
            return subprocess.check_output(['git', '-C', str(self.root), *args], stderr=subprocess.PIPE).decode().strip()
        git('init', '-q')
        git('config', 'user.name', 'Fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        shutil.copytree(Path(__file__).resolve().parents[1] / 'lanes', self.root / 'ci/lanes')
        git('add', 'ci/lanes')
        git('commit', '-qm', 'original source')
        original, tree = git('rev-parse', 'HEAD'), git('rev-parse', 'HEAD^{tree}')
        git('commit', '-qm', 'later orchestration', '--allow-empty')
        current = git('rev-parse', 'HEAD')
        producer = {**self.producer, 'commit': original, 'tree': tree}
        receipt = {**json.loads(self.receipt_bytes), 'producer': producer}
        self.receipt_path.write_bytes(canonical_json_bytes(receipt))
        plan = {**impact_plan(changed=[]), 'validationCommit': original, 'validationTree': tree}
        from impact import _legacy_lane_states
        lanes, full, unknown = _legacy_lane_states(self.root, [], force_full=False,
            remote_authorized=True, remote_reason='pull-request-final')
        plan.update(lanes=lanes, full=full, unknownPaths=unknown)
        self.plan_path.write_bytes(canonical_json_bytes(plan))
        arguments = dict(package_receipt_path=self.receipt_path, artifact_id=701,
            artifact_sha256=self.artifact['digest'], trusted_workflow_sha=self.pin,
            repository_root=self.root, environ={}, token='synthetic-token')
        class PlanValidated(Exception): pass
        with patch.object(capture, 'api_json', side_effect=PlanValidated) as observe, \
                patch.object(capture, '_reuse_contract_ci_upload', side_effect=AssertionError('body')):
            with self.assertRaisesRegex(ValueError, 'Checkout commit'):
                capture.capture_sdk_ios_package_upload(self.plan_path, self.output, **arguments)
            observe.assert_not_called()
            with self.assertRaises(PlanValidated):
                capture.capture_sdk_ios_package_upload(self.plan_path, self.output,
                    expected_plan_revision=original, **arguments)
            self.assertEqual(1, observe.call_count)
            observe.reset_mock()
            with self.assertRaisesRegex(ValueError, 'exact selected package revision'):
                capture.capture_sdk_ios_package_upload(self.plan_path, self.output,
                    expected_plan_revision=current, **arguments)
            for field, value, message in (('validationTree', 'b' * 40, 'Checkout tree'),
                    ('pullRequest', 32, 'selected package producer')):
                with self.subTest(field=field):
                    self.plan_path.write_bytes(canonical_json_bytes({**plan, field: value}))
                    with self.assertRaisesRegex(ValueError, message):
                        capture.capture_sdk_ios_package_upload(self.plan_path, self.output,
                            expected_plan_revision=original, **arguments)
            observe.assert_not_called()
        self.assertEqual(current, git('rev-parse', 'HEAD'))
        self.assertFalse(self.output.exists())

    def test_package_original_is_downloaded_once_per_private_verification_session(self):
        if self.phase != 'package':
            self.skipTest('package-only immutable original archive reuse')
        from products.restore import verification_session
        with verification_session(), patch.object(capture, '_download_contract_ci_upload_bytes',
                wraps=capture._download_contract_ci_upload_bytes) as download:
            self.call()
            first = self.output
            self.output = self.work / 'second-original-package-capture'
            self.call()
            self.assertEqual(1, download.call_count)
            self.assertEqual((first/'transport.zip').read_bytes(), (self.output/'transport.zip').read_bytes())

    def test_private_package_archive_mutation_is_not_reused(self):
        if self.phase != 'package':
            self.skipTest('package-only immutable original archive reuse')
        from products.restore import verification_session
        with verification_session() as session:
            self.call()
            retained = next(iter(session['iosPackageUploads'].values()))[0]
            retained.write_bytes(retained.read_bytes()+b'tamper')
            self.output = self.work/'tampered-original-package-capture'
            with self.assertRaisesRegex(ValueError,'Private original iOS package archive changed'):
                self.call()

    @contextmanager
    def held_package(self, environ=None):
        with patch.object(capture, "_validate_plan", return_value=self.plan), \
                patch("reuse.api_request", side_effect=self.api), \
                patch.object(capture, "download_artifact_to_file",
                    side_effect=lambda artifact, token, destination, **kwargs: Path(destination).write_bytes(self.raw)), \
                capture.captured_sdk_ios_package_for_admission(self.plan_path, self.output,
                    package_receipt_path=self.receipt_path, artifact_id=701,
                    artifact_sha256=self.artifact["digest"], trusted_workflow_sha=self.pin,
                    repository_root=self.root, environ={} if environ is None else environ,
                    token="synthetic-token") as held:
            yield held

    def test_held_admission_budgets_archive_snapshot_then_exact_extraction(self):
        if self.phase != "package":
            self.skipTest("held admission is package-only")
        import runtime_reference_transport as transport
        events = []

        def headroom(root, required, *, stage):
            # Before download nothing is on disk; before extraction only the authenticated archive is;
            # before verification only the extraction is.
            capture_root = Path(root) / "capture"
            events.append((stage, required, (capture_root / "transport.zip").is_file(),
                           (capture_root / "original").exists()))
            return required
        environment = {"GITHUB_ACTIONS": "true", "GITHUB_JOB": "sdk-collect-5", "SDK_FAMILY": "ios-package"}
        for clones, verification in ((False, ("apple-package-held-verification-byte-copy", 66 * 1024**3)),
                                     (True, ("apple-package-held-verification", 41 * 1024**3))):
            events.clear()
            reclaims = []
            with self.subTest(clones=clones), \
                    patch.object(transport, "require_volume_headroom", side_effect=headroom), \
                    patch.object(transport, "reclaim_hosted_linux_toolchains",
                                 side_effect=lambda root, required, *, stage, environ: reclaims.append(
                                     (stage, required, environ))), \
                    patch.object(transport, "native_clone_capable", return_value=clones):
                with self.held_package(environment) as held:
                    extracted = sum(len(raw) for raw in self.files.values())
                    self.assertEqual(extracted, sum(row["bytes"] for row in regular_file_inventory(held / "original", allow_empty=True)))
                # S81: never the 4S byte-copy publication budget; exact members after authentication.
                # S89: then, with only the extraction left, the whole verification still to run.
                self.assertEqual([("apple-package-held-capture", 2 * len(self.raw) + transport._HEADROOM_RESERVE,
                                   False, False),
                                  ("apple-package-held-extraction", extracted + transport._HEADROOM_RESERVE,
                                   True, False),
                                  (*verification, False, True)], events)
                # Each check may first reclaim hosted space for exactly its own budget, as this job.
                self.assertEqual([(stage, required, environment) for stage, required, _, _ in events], reclaims)

    def test_published_capture_keeps_the_copy_budget_and_held_flag_is_package_only(self):
        if self.phase != "package":
            self.skipTest("held admission is package-only")
        import runtime_reference_transport as transport
        stages = []
        with patch.object(transport, "require_volume_headroom",
                          side_effect=lambda root, required, *, stage: stages.append(stage)), \
                patch.object(transport, "native_clone_capable", return_value=False):
            self.call(environ={"GITHUB_RUN_ID": "unrelated-current-run", "GITHUB_ACTIONS": "true"})
        self.assertEqual(["apple-package-capture-byte-copy"], stages)
        for changes in ({"phase": "binary", "receipt_path": self.receipt_path},
                        {"phase": "package", "receipt_path": self.receipt_path, "compact_recovery": True},
                        {"phase": "package", "receipt_path": self.receipt_path, "held": 1}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "Held Apple capture"):
                with capture._captured_sdk_ios_upload(self.plan_path, self.work / "unused-held",
                        artifact_id=701, artifact_sha256=self.artifact["digest"], trusted_workflow_sha=self.pin,
                        repository_root=self.root, environ={}, token="synthetic-token",
                        **{"held": True, **changes}):
                    pass

    def test_held_admission_uses_exact_capture_without_publication_or_retained_archive(self):
        if self.phase != "package":
            self.skipTest("cold admission is package-only")
        from products.restore import verification_session
        with verification_session() as session, patch.object(capture, "clone_publish_regular_tree",
                side_effect=AssertionError("duplicate publication")):
            with self.held_package() as held:
                self.assertFalse(self.output.exists())
                self.assertFalse((held / "transport.zip").exists())
                self.assertEqual({}, session["iosPackageUploads"])
                for relative, raw in self.files.items():
                    self.assertEqual(raw, (held / "original" / relative).read_bytes())
            self.assertFalse(held.exists())

    def test_held_admission_rejects_changed_consumed_original_on_exit(self):
        if self.phase != "package":
            self.skipTest("cold admission is package-only")
        with self.assertRaisesRegex(ValueError, "capture changed during use"):
            with self.held_package() as held:
                (held / "original/worker/stderr.bin").write_bytes(b"tampered")
        self.assertFalse(held.exists())

    def test_held_admission_volume_scope_includes_consumer_and_temporary_cleanup(self):
        if self.phase != "package":
            self.skipTest("held admission is package-only")
        class ConsumerFailure(Exception):
            pass
        for failed in (False, True):
            events, held_parents = [], []
            @contextmanager
            def measured_volume(operation, root):
                self.assertEqual("_captured_sdk_ios_upload", operation)
                self.assertEqual(capture.tempfile.gettempdir(), root)
                events.append("start")
                try:
                    yield
                finally:
                    self.assertEqual(1, len(held_parents))
                    self.assertFalse(held_parents[0].exists())
                    events.append("after-cleanup")
            with self.subTest(failed=failed), \
                    patch.object(capture, "measured_volume", side_effect=measured_volume) as measure:
                with self.assertRaisesRegex(ConsumerFailure, "consumer failed") if failed else nullcontext():
                    with self.held_package() as held:
                        held_parents.append(held.parent)
                        self.assertTrue(held.parent.is_dir())
                        self.assertEqual(["start"], events)
                        events.append("consumer")
                        if failed:
                            raise ConsumerFailure("consumer failed")
                measure.assert_called_once()
                self.assertEqual(["start", "consumer", "after-cleanup"], events)
                self.assertFalse(self.output.exists())

    def test_fresh_and_retained_outer_bounds_are_phase_specific(self):
        # Only outer transport differs: native-input copies make the binary
        # worker upload larger than its independently bounded phase object.
        expected = capture._ios_upload_zip_limits(self.phase)
        with patch.object(capture, "verified_zip_contents", wraps=capture.verified_zip_contents) as verify:
            self.call()
            capture.verify_retained_sdk_ios_upload(self.output, self.receipt_bytes)
        self.assertEqual(2, verify.call_count)
        for invocation in verify.call_args_list:
            self.assertEqual("transport.zip", Path(invocation.args[0]).name)
            self.assertEqual({**expected, "retained_paths": (), "allow_empty_members": True},
                             invocation.kwargs)
        self.assertEqual((32 if self.phase == "package" else 16 if self.phase == "binary" else 8) * 1024**3,
                         expected["max_archive_bytes"])
        self.assertEqual(8 * 1024**3, expected["max_entry_bytes"])
        self.assertEqual(8 * 1024**3, capture.OBJECT_ZIP_LIMITS["max_archive_bytes"])
        self.assertEqual(self.receipt_bytes, (self.output / "original/shard/phase-receipt.json").read_bytes())

    def test_retained_upload_rejects_archive_materialization_and_identity_mutations(self):
        self.call()
        for index, mutation in enumerate(("archive", "original", "plan-extra", "root-extra", "producer", "receipt", "name", "id")):
            copied = self.work / f"retained-upload-{index}"
            snapshot_regular_tree(self.output, copied, allow_empty=True)
            if mutation in {"archive", "original", "plan-extra", "root-extra"}:
                path = {"archive": "transport.zip", "original": "original/worker/gradle.log",
                        "plan-extra": "plan/extra", "root-extra": "extra"}[mutation]
                (copied / path).write_bytes(b"changed")
            else:
                path = copied / "capture-transport.json"
                value = json.loads(path.read_bytes())
                if mutation == "producer":
                    value["captureProducer"]["runAttempt"] += 1
                elif mutation == "receipt":
                    value[self.receipt_hash_field] = "sha256:" + "0" * 64
                elif mutation == "name":
                    value["artifact"]["name"] = "another-artifact"
                else:
                    value["artifact"]["id"] = False
                path.write_bytes(canonical_json_bytes(value))
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                capture.verify_retained_sdk_ios_upload(copied, self.receipt_bytes)

    def test_exact_original_archive_plan_shard_and_empty_streams_are_preserved(self):
        source_before = regular_file_inventory(self.root, allow_empty=True)
        result = self.call()
        self.assertEqual(self.producer, result["captureProducer"])
        self.assertEqual(self.artifact, result["artifact"])
        self.assertEqual(self.run, result["observed"][0]["run"])
        self.assertEqual(sha256_bytes(self.receipt_bytes), result[self.receipt_hash_field])
        self.assertEqual(result, json.loads((self.output / "capture-transport.json").read_bytes()))
        self.assertEqual(self.raw, (self.output / "transport.zip").read_bytes())
        self.assertEqual(self.original_plan, (self.output / "plan/impact-plan.json").read_bytes())
        self.assertEqual(
            sorted(self.files),
            [row["relativePath"] for row in regular_file_inventory(self.output / "original", allow_empty=True)],
        )
        for name, raw in self.files.items():
            self.assertEqual(raw, (self.output / "original" / name).read_bytes(), name)
        self.assertEqual(source_before, regular_file_inventory(self.root, allow_empty=True))

    def test_exact_key_bound_matrix_job_preserves_original_upload(self):
        key = json.loads(self.receipt_bytes)['buildKey']
        self.jobs[0]['name'] += f' ({key}, ...'
        result = self.call()
        self.assertEqual(self.producer, result['captureProducer'])
        self.assertEqual(self.receipt_bytes, (self.output / 'original/shard/phase-receipt.json').read_bytes())
        self.assertEqual(self.raw, (self.output / 'transport.zip').read_bytes())

    def test_wrong_key_or_ambiguous_matrix_job_rejects_before_publication(self):
        baseline = deepcopy(self.jobs)
        key = json.loads(self.receipt_bytes)['buildKey']
        for ambiguous in (False, True):
            self.jobs = deepcopy(baseline)
            base = self.jobs[0]['name']
            self.jobs[0]['name'] = f"{base} ({key if ambiguous else 'sha256:' + 'f' * 64}, ..."
            if ambiguous:
                self.jobs.append({**self.jobs[0], 'name': base})
            with self.subTest(ambiguous=ambiguous), self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                self.call()
            self.assertFalse(self.output.exists())

    def test_job_attempt_pin_window_digest_and_name_are_exact(self):
        baseline = deepcopy((self.run, self.jobs, self.artifact, self.commit))
        for case in ("job", "job-failed", "attempt", "pin", "artifact-run", "artifact-head",
                     "name", "digest", "before", "after", "tree"):
            self.run, self.jobs, self.artifact, self.commit = deepcopy(baseline)
            if case == "job":
                other = "binary" if self.phase == "package" else "package"
                self.jobs[0]["name"] = f"product-validation / sdk-sdk-ios-{other}-ios"
            elif case == "job-failed": self.jobs[0]["conclusion"] = "failure"
            elif case == "attempt": self.run["run_attempt"] = 1
            elif case == "pin": self.run["referenced_workflows"][0]["sha"] = "d" * 40
            elif case == "artifact-run": self.artifact["workflow_run"]["id"] = 72
            elif case == "artifact-head": self.artifact["workflow_run"]["head_sha"] = "e" * 40
            elif case == "name": self.artifact["name"] += "-wrong"
            elif case == "digest": self.artifact["digest"] = "sha256:" + "d" * 64
            elif case == "before": self.artifact["created_at"] = "2026-09-11T09:59:59Z"
            elif case == "after": self.artifact["created_at"] = "2026-09-11T10:30:01Z"
            else: self.commit["tree"]["sha"] = "e" * 40
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.call()
            self.assertFalse(self.output.exists())

    def test_selected_and_uploaded_receipts_must_be_the_same_exact_phase(self):
        changed = canonical_json_bytes({**json.loads(self.receipt_bytes), "trustDomain": "release"})
        self.receipt_path.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "selected original"):
            self.call()
        self.assertFalse(self.output.exists())
        self.receipt_path.write_bytes(self.receipt_bytes)

        uploaded = self.files["shard/phase-receipt.json"]
        self.files["shard/phase-receipt.json"] = canonical_json_bytes(
            {**json.loads(uploaded), "result": "failure"}
        )
        self.archive()
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.output.exists())

    def test_other_ios_phase_receipt_rejects_before_observation(self):
        other = "binary" if self.phase == "package" else "package"
        wrong_path = self.root / f"wrong-{other}-receipt.json"
        wrong = write_receipt(
            wrong_path, product="sdk", component="sdk-ios", phase=other, target="ios",
            outputs=json.loads(self.receipt_bytes)["outputs"], upstream=[], version="0.3.0",
            version_identity="0.3.0", context={"producer": self.producer},
        )
        original = self.receipt_path.read_bytes()
        self.receipt_path.write_bytes(wrong_path.read_bytes())
        try:
            with patch.object(capture, "_observe_ci_producer_jobs") as observe, \
                    self.assertRaisesRegex(ValueError, f"original {self.phase} receipt"):
                self.call()
            observe.assert_not_called()
            self.assertEqual(other, wrong["phase"])
            self.assertFalse(self.output.exists())
        finally:
            self.receipt_path.write_bytes(original)

    def test_phase_incompatible_target_rejects_before_observation(self):
        receipt = json.loads(self.receipt_bytes)
        receipt["target"] = "ios" if self.phase == "validation" else "ios-arm64"
        self.receipt_path.write_bytes(canonical_json_bytes(receipt))
        with patch.object(capture, "_observe_ci_producer_jobs") as observe, self.assertRaises(ValueError):
            self.call()
        observe.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_late_plan_receipt_and_archive_mutations_never_publish(self):
        gate = capture._require_artifact_job_window
        for case in ("plan", "receipt"):
            def mutate(*arguments):
                gate(*arguments)
                path = {"plan": self.plan_path, "receipt": self.receipt_path}[case]
                path.write_bytes(path.read_bytes() + b"changed after initial verification\n")

            try:
                with self.subTest(case=case), patch.object(
                    capture, "_require_artifact_job_window", side_effect=mutate,
                ), self.assertRaises(ValueError):
                    self.call()
                self.assertFalse(self.output.exists())
            finally:
                self.plan_path.write_bytes(self.original_plan)
                self.receipt_path.write_bytes(self.receipt_bytes)
                self.archive()

        extract = capture.safe_extract

        def mutate_archive(archive, destination, *arguments, **keywords):
            result = extract(archive, destination, *arguments, **keywords)
            archive = Path(archive)
            archive.write_bytes(archive.read_bytes() + b"changed after extraction")
            return result

        with patch.object(capture, "safe_extract", side_effect=mutate_archive), self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.output.exists())

    def test_late_original_member_mutation_rejects_before_publication(self):
        def mutate_before_copy(source, destination, **kwargs):
            member = source / "original/worker/gradle.log"
            member.write_bytes(b"late mutation\n")
            return publish_regular_tree(source, destination, **kwargs)

        with patch.object(capture, "clone_publish_regular_tree", side_effect=mutate_before_copy), \
                self.assertRaisesRegex(ValueError, "pinned inventory"):
            self.call()
        self.assertFalse(self.output.exists())

    def test_unauthorized_inputs_and_overlapping_or_existing_outputs_reject_before_http(self):
        for changes in ({"artifact_id": True}, {"artifact_sha256": "bad"}, {"token": ""}):
            with self.subTest(changes=changes), patch.object(
                capture, "_observe_ci_producer_jobs",
            ) as observe, self.assertRaises(ValueError):
                self.call(**changes)
            observe.assert_not_called()

        self.plan["remoteBuildAuthorized"] = False
        with patch.object(capture, "_observe_ci_producer_jobs") as observe, self.assertRaises(ValueError):
            self.call()
        observe.assert_not_called()

        self.plan["remoteBuildAuthorized"] = True
        for destination in (self.root / "nested-output", self.receipt_path):
            self.output = destination
            with self.subTest(destination=destination), patch.object(
                capture, "_observe_ci_producer_jobs",
            ) as observe, self.assertRaises(ValueError):
                self.call()
            observe.assert_not_called()

        self.output = self.work / "existing-output"
        self.output.mkdir()
        with patch.object(capture, "_observe_ci_producer_jobs") as observe, self.assertRaises(ValueError):
            self.call()
        observe.assert_not_called()


class SdkIosBinaryUploadTest(SdkIosPackageUploadTest):
    phase = "binary"

    def test_compact_recovery_authenticates_full_upload_but_materializes_only_shard(self):
        with patch.object(capture, "safe_extract", side_effect=AssertionError("full extraction")), \
                patch.object(capture, "clone_publish_regular_tree", wraps=publish_regular_tree) as publish:
            transport = self.call(compact_recovery=True)
        files = regular_file_inventory(self.output)
        self.assertEqual({"capture-transport.json",
            *("original/" + name for name in self.files if name.startswith("shard/"))},
            {row["relativePath"] for row in files})
        for name, contents in self.files.items():
            if name.startswith("shard/"):
                self.assertEqual(contents, (self.output / "original" / name).read_bytes())
        self.assertEqual(self.producer, transport["captureProducer"])
        self.assertEqual(self.artifact["digest"], transport["artifact"]["digest"])
        self.assertEqual(1, publish.call_count)
        self.assertEqual(files, publish.call_args.kwargs["expected_inventory"])

    def test_hosted_compact_recovery_budgets_archive_then_exact_shard_projection(self):
        # S55 (47163376752): a 16.5 GB compact binary capture on a Linux runner
        # was charged 4x the archive (full extraction + byte-copy publication)
        # although only the shard is ever materialized.
        import runtime_reference_transport
        with patch.object(runtime_reference_transport, "apple_capture_preflight") as preflight:
            self.call(compact_recovery=True,
                      environ={"GITHUB_RUN_ID": "unrelated-current-run", "GITHUB_ACTIONS": "true"})
        shard = sum(len(contents) for name, contents in self.files.items() if name.startswith("shard/"))
        self.assertEqual([(len(self.raw), {"phase": "binary", "compact": True}),
                          (shard, {"phase": "binary-projection"})],
                         [(call.args[2], call.kwargs) for call in preflight.call_args_list])

    def test_hosted_full_binary_capture_keeps_the_whole_upload_budget(self):
        import runtime_reference_transport
        with patch.object(runtime_reference_transport, "apple_capture_preflight") as preflight:
            self.call(environ={"GITHUB_RUN_ID": "unrelated-current-run", "GITHUB_ACTIONS": "true"})
        self.assertEqual([(len(self.raw), {"phase": "binary", "compact": False})],
                         [(call.args[2], call.kwargs) for call in preflight.call_args_list])

    def test_windows_compact_binary_recovery_streams_only_the_shard(self):
        # S71 (47586790629): Windows runners (28-31 GB free) stored the 16.5 GB binary upload and
        # its full verification snapshot and ran out of disk. There the compact binary capture uses
        # the streamed shard projection; other hosts keep the stored path under a 2x preflight.
        class Streamed(Exception):
            pass

        with patch.object(capture, "_project_sdk_ios_package_upload", side_effect=Streamed) as streamed:
            with patch.object(capture, "_windows_runner", return_value=True):
                with self.assertRaises(Streamed):
                    self.call(compact_recovery=True)
            self.assertEqual(1, streamed.call_count)
            self.call(compact_recovery=True)
            self.assertEqual(1, streamed.call_count)

    def test_streamed_projection_file_is_sparse_on_windows_only(self):
        with patch.object(capture.subprocess, "run") as run:
            capture._mark_sparse(Path("projected-transport.zip"))
            run.assert_not_called()
            with patch.object(capture.os, "name", "nt"):
                capture._mark_sparse(Path("projected-transport.zip"))
        self.assertEqual(["fsutil", "sparse", "setflag", "projected-transport.zip"], run.call_args.args[0])
        self.assertTrue(run.call_args.kwargs["check"])

    def test_compact_recovery_rejects_corrupt_unselected_member_crc(self):
        # Official whole digest matches the deliberately corrupted fixture, but
        # every member CRC must still pass, including unextracted native input.
        member = "native-original/ios-rust-device/codex-agent-ios-arm64.a"
        with zipfile.ZipFile(io.BytesIO(self.raw)) as archive:
            entry = archive.getinfo(member)
        raw = bytearray(self.raw)
        offset = entry.header_offset
        data = offset + 30 + int.from_bytes(raw[offset + 26:offset + 28], "little") + \
            int.from_bytes(raw[offset + 28:offset + 30], "little")
        raw[data] ^= 1
        self.raw = bytes(raw)
        self.artifact["digest"] = sha256_bytes(self.raw)
        with self.assertRaisesRegex(ValueError, "malformed or unsafe") as raised, \
                patch.object(capture, "clone_publish_regular_tree") as publish:
            self.call(compact_recovery=True)
        self.assertIsInstance(raised.exception.__cause__, zipfile.BadZipFile)
        self.assertIn("CRC", str(raised.exception.__cause__))
        publish.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_compact_recovery_rejects_wrong_whole_upload_digest(self):
        self.artifact["digest"] = "sha256:" + "0" * 64
        with self.assertRaises(ValueError), patch.object(capture, "clone_publish_regular_tree") as publish:
            self.call(compact_recovery=True)
        publish.assert_not_called()
        self.assertFalse(self.output.exists())


class SdkIosValidationUploadTest(SdkIosPackageUploadTest):
    phase = "validation"
    target = "ios-arm64"

    def test_other_validation_target_job_and_artifact_are_rejected(self):
        other = "ios-simulator-arm64" if self.target == "ios-arm64" else "ios-arm64"
        original_job = self.jobs[0]["name"]
        self.jobs[0]["name"] = f"product-validation / sdk-sdk-ios-validation-{other}"
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.output.exists())
        self.jobs[0]["name"] = original_job
        self.artifact["name"] = self.artifact["name"].replace(f"validation-{self.target}-", f"validation-{other}-")
        with self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.output.exists())


class SdkIosSimulatorValidationUploadTest(SdkIosValidationUploadTest):
    target = "ios-simulator-arm64"


if __name__ == "__main__":
    unittest.main()
