import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import ci.tests.test_product_restore as fixtures
from ci.tests.upload_retry_shape import collapse

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "storage_diagnostic", ROOT / ".github/actions/run-ci-lane/storage-diagnostic.py")
diagnostic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostic)


class HostedStorageDiagnosticTest(unittest.TestCase):
    def fixture(self):
        value = fixtures.ProductRestoreTest()
        value.setUp()
        self.addCleanup(value.tearDown)
        stored = value.store()
        envelope = dict(receipt=value.receipt, receiptBytes=value.receipt_bytes,
                        receiptSha256=value.receipt_sha256, objectSha256=stored["objectSha256"])
        return value, stored, envelope

    def test_retired_pr31_labels_cannot_claim_current_storage_authority(self):
        workflow = collapse((ROOT / ".github/workflows/portable-reuse-proof.yml").read_text())
        storage = workflow.split("  storage-diagnostics:\n", 1)[1].split(
            "  phase9-native-artifact-validation:\n", 1)[0]
        self.assertEqual({"ci:storage-diagnostics"},
                         set(re.findall(r"github.event.label.name == '([^']+)'",
                                        storage.split("    strategy:\n", 1)[0])))
        for retired in ('ci:storage-consumer-diagnostics', 'ci:storage-consumer-macos-x64',
                        'restore-reuse-qualification', 'storage-diagnostic.py', 'secrets.'):
            self.assertNotIn(retired, storage)
        self.assertIn('STORAGE_OUTCOME: ${{ steps.storage.outcome }}', storage)
        self.assertIn("assert os.environ['STORAGE_OUTCOME'] == 'success'", storage)
        self.assertEqual(['macos-26', 'macos-26-intel', 'ubuntu-24.04-arm', 'ubuntu-24.04', 'windows-2025'],
                         re.findall(r'runner: ([\w.-]+)', storage))

    def test_retired_pr31_diagnostic_stops_before_requesting_authority(self):
        self.assertIsNone(diagnostic.ORIGINAL)
        with mock.patch.object(diagnostic, 'current_consumer') as consumer:
            with self.assertRaisesRegex(ValueError, 'retired'):
                diagnostic.run(ROOT, ROOT/'missing', ROOT, {})
            consumer.assert_not_called()

    def test_current_consumer_accepts_only_two_exact_consumer_labels(self):
        import product_reuse as products
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            event_file = root / "event.json"
            repository = "codex-agent-labs/codex-agent"
            event = {"action": "labeled", "number": 31, "label": {},
                     "pull_request": {"head": {"sha": "a" * 40,
                         "repo": {"full_name": repository, "fork": False}}}}
            environ = {"GITHUB_EVENT_PATH": str(event_file), "GITHUB_ACTIONS": "true",
                       "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": repository,
                       "EXPECTED_SOURCE": "a" * 40, "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1",
                       "GITHUB_WORKFLOW_REF": repository + "/.github/workflows/portable-reuse-proof.yml@refs/pull/31/merge"}
            with mock.patch.object(products, "_git_value", side_effect=lambda *args:
                                   "b" * 40 if args[-1] == "HEAD^{tree}" else "a" * 40), \
                    mock.patch.object(products, "_runtime_worker_checkout") as checkout:
                for label in ("ci:storage-consumer-diagnostics", "ci:storage-consumer-macos-x64"):
                    event["label"]["name"] = label
                    event_file.write_text(json.dumps(event))
                    consumer = diagnostic.current_consumer(root, environ)
                    self.assertEqual(".github/workflows/portable-reuse-proof.yml",
                                     consumer["producer"]["workflowPath"])
                self.assertEqual(2, checkout.call_count)
                checkout.reset_mock()
                for label in ("ci:storage-diagnostics", "ci:storage-consumer-macos-x64-extra",
                              "ci:storage-consumer-diagnostics-extra"):
                    event["label"]["name"] = label
                    event_file.write_text(json.dumps(event))
                    with self.subTest(label=label), self.assertRaises(ValueError):
                        diagnostic.current_consumer(root, environ)
                checkout.assert_not_called()

    def test_first_repeat_reference_and_independent_stage_exit_without_changing_original(self):
        value, stored, envelope = self.fixture()
        archive = stored["path"]
        before = archive.read_bytes()
        with diagnostic.verification_session():
            first = diagnostic.consume("first", archive, envelope,
                                       value.remote_transport()["consumer"], value.root)
            repeat = diagnostic.consume("repeat", archive, envelope,
                                        value.remote_transport()["consumer"], value.root)
        self.assertEqual(first["stagedInventorySha256"], repeat["stagedInventorySha256"])
        for result in (first, repeat):
            self.assertEqual(0, result["forwardedObjectBytes"])
            self.assertTrue(result["independentInodes"])
            self.assertTrue(result["absentAfterExit"])
            for field in ("freeBytesAfterRestore", "freeBytesAfterReference", "freeBytesAfterStaging"):
                self.assertIsInstance(result[field], int)
                self.assertGreaterEqual(result[field], 0)
        self.assertEqual(before, archive.read_bytes())
        self.assertFalse(list(value.root.glob("first-*")))
        self.assertFalse(list(value.root.glob("repeat-*")))

    def test_ordinary_fallback_and_permission_failure_keep_cleanup_and_original(self):
        from products import sdk_apple_content
        value, stored, envelope = self.fixture()
        before = stored["path"].read_bytes()
        with diagnostic.verification_session(), mock.patch.object(
                sdk_apple_content, "_apple_clone_operation", return_value=None):
            result = diagnostic.consume("fallback", stored["path"], envelope,
                                        value.remote_transport()["consumer"], value.root)
        self.assertTrue(result["independentInodes"])
        def denied(*args):
            raise PermissionError("test permission failure")
        with diagnostic.verification_session(), mock.patch.object(
                sdk_apple_content, "_apple_clone_operation", return_value=denied):
            with self.assertRaises(PermissionError):
                diagnostic.consume("denied", stored["path"], envelope,
                                   value.remote_transport()["consumer"], value.root)
        self.assertFalse(list(value.root.glob("denied-*")))
        self.assertEqual(before, stored["path"].read_bytes())

    @mock.patch.object(diagnostic, "ORIGINAL", dict(diagnostic.IDENTITY, artifactId=13220870283))
    def test_selected_original_rejects_wrong_identity_or_bulk_member_before_capture(self):
        extension = {"spec": {"schemaVersion": 4, "completedPhases": [diagnostic.OBJECT],
                              "originals": [diagnostic.ORIGINAL]},
                     "proof": {"members": [{"sha256": diagnostic.OBJECT["objectSha256"],
                                             "bytes": diagnostic.OBJECT_BYTES}]}}
        capability = mock.Mock()
        capability.completed_phases.return_value = diagnostic.PHASE_INSTANCE_IDS
        for field in ("object", "original", "size"):
            changed = copy.deepcopy(extension)
            if field == "object":
                changed["spec"]["completedPhases"][0]["objectSha256"] = "sha256:" + "0" * 64
            elif field == "original":
                changed["spec"]["originals"][0]["artifactId"] += 1
            else:
                changed["proof"]["members"][0]["bytes"] += 1
            capability.sdk_extension.return_value = changed
            with self.subTest(field=field), self.assertRaises(ValueError):
                diagnostic.selected_original(capability)
        capability.envelope.assert_not_called()
        capability.capture_object.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Unix block-operation observation")
    def test_io_observation_does_not_convert_unix_block_counts_into_bytes(self):
        with mock.patch.object(diagnostic.sys, "platform", "darwin"):
            value = diagnostic.io_observation()
        self.assertIsNone(value["storageWriteBytes"])
        self.assertIsNone(value["descendantStorageBytes"])
        if os.name != "nt":
            self.assertIn("selfBlockOperations", value)

