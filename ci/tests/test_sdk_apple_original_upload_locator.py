"""Receipt-first official metadata routing, never original content admission.

Real receipt and official metadata parsers run over synthetic mocked HTTP;
caller selection/authentication and full original replay remain separate gates.
"""

from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

from ci import sdk_apple_upload_locator as locator
from ci.tests import test_runtime_aggregate_upload as fixture
from ci.tests.product_chain_support import output, write_receipt
from products.inventory import canonical_json_bytes


class OriginalAppleUploadLocatorTest(unittest.TestCase):
    def test_retained_signatures_bind_exact_election_and_fresh_original_job_window(self):
        consumer = {"repository": "codex-agent-labs/codex-agent", "workflowPath": ".github/workflows/ci.yml",
                    "event": "pull_request", "pullRequest": 31, "runId": 38660614467, "runAttempt": 1}
        from ci.tests.test_sdk_apple_upload_locator import PR31_UPLOADS, PR31_ATTESTATIONS
        self.enterContext(patch.dict(locator.RETAINED_VALIDATION_UPLOADS, PR31_UPLOADS))
        self.enterContext(patch.dict(locator.RETAINED_VALIDATION_ATTESTATIONS, PR31_ATTESTATIONS))
        for target, row in PR31_UPLOADS.items():
            origin = locator.retained_validation_attestation_origin(target, row[0], consumer)
            self.assertIsNotNone(origin)
            for changes in ({"runId": 38660614466}, {"runId": True}, {"pullRequest": 32},
                            {"repository": "other/repository"}, {"event": "push"}):
                self.assertIsNone(locator.retained_validation_attestation_origin(target, row[0], {**consumer, **changes}))
            self.assertIsNone(locator.retained_validation_attestation_origin(target, "sha256:" + "0" * 64, consumer))
            job = {"id": origin["job_id"], "name": f"product-validation / sdk-apple-validation-attestation-{target}",
                   "started_at": "2026-10-15T00:54:00Z", "completed_at": "2026-10-15T01:10:00Z"}
            artifact = {"size_in_bytes": origin["artifact_bytes"], "created_at": "2026-10-15T01:08:00Z"}
            with patch.object(locator.products, "_observe_ci_producer_jobs", return_value=[{"run": {}, "jobs": [job]}]) as observe, \
                    patch.object(locator.products, "_contract_ci_upload_metadata", return_value=artifact) as metadata:
                result = locator.observe_retained_validation_attestation(target, row[0], consumer, token="synthetic")
                self.assertEqual(origin["producer"], observe.call_args.args[0]["attestation"])
                self.assertEqual(origin["workflow_sha"], observe.call_args.kwargs["trusted_workflow_sha"])
                self.assertEqual((origin["artifact_id"], origin["artifact_sha256"]), metadata.call_args.args[:2])
                self.assertEqual(origin["receipt_sha256"], result["receipt_sha256"])
                for change in ("job", "size", "window"):
                    old_job, old_artifact = deepcopy(job), deepcopy(artifact)
                    if change == "job": job["id"] += 1
                    elif change == "size": artifact["size_in_bytes"] += 1
                    else: artifact["created_at"] = "2026-10-15T02:00:00Z"
                    with self.subTest(target=target, change=change), self.assertRaises(ValueError):
                        locator.observe_retained_validation_attestation(target, row[0], consumer, token="synthetic")
                    job.clear(); job.update(old_job)
                    artifact.clear(); artifact.update(old_artifact)

    def setUp(self):
        self.f = fixture.RuntimeAggregateUploadTest(methodName="runTest")
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.environment = {"GITHUB_RUN_ID": "999", "GITHUB_RUN_ATTEMPT": "8", "GITHUB_SHA": "e" * 40,
                            "GITHUB_REPOSITORY": "different/current-repository"}
        self.requests = []
        self.receipts = {}
        for phase in ("binary", "package"):
            path = self.f.work / f"{phase}-receipt.json"
            value = write_receipt(path, product="sdk", component="sdk-ios", phase=phase, target="ios",
                outputs=[output("synthetic", "outputs/original.bin", b"synthetic fixture")], upstream=[],
                version="0.8.0", version_identity="0.8.0", context={"producer": self.f.producer})
            self.receipts[phase] = (path, value)
        self.configure("binary")

    def configure(self, phase):
        self.phase = phase
        self.receipt_path, self.receipt = self.receipts[phase]
        self.f.jobs[0]["name"] = f"product-validation / sdk-sdk-ios-{phase}-ios"
        self.f.artifact["name"] = (f"codex-agent-sdk-worker-sdk-ios-{phase}-ios-"
            f"{self.receipt['buildKey'].removeprefix('sha256:')}-{'b' * 40}-attempt-2")
        self.listing = [deepcopy(self.f.artifact)]

    def api(self, url, token):
        self.requests.append(url)
        if "/actions/runs/71/artifacts?" in url:
            self.assertEqual("synthetic-token", token)
            return json.dumps({"artifacts": self.listing}).encode()
        self.assertFalse(url.endswith("/zip"), "Locator must not download original product bytes")
        return self.f.api(url, token)

    def call(self, **changes):
        with patch("reuse.api_request", side_effect=self.api):
            return locator.locate_original_apple_upload(self.receipt_path, **{
                "trusted_workflow_sha": self.f.pin, "token": "synthetic-token",
                "environ": self.environment, **changes})

    def test_binary_and_package_use_exact_original_not_current_producer(self):
        for phase in self.receipts:
            self.configure(phase)
            raw = self.receipt_path.read_bytes()
            self.listing += [{**self.f.artifact, "id": 702, "expired": True},
                             {**self.f.artifact, "id": 703, "name": self.f.artifact["name"].replace("attempt-2", "attempt-8")}]
            self.requests.clear()
            with self.subTest(phase=phase), patch.object(locator.products, "_consumer", side_effect=AssertionError("must not elect current producer")), \
                    patch.object(locator.products, "_validate_plan", side_effect=AssertionError("must not replay current plan")):
                self.assertEqual({"artifact_id": 701, "artifact_sha256": self.f.artifact["digest"]}, self.call())
            self.assertTrue(any("/runs/71/attempts/2" in url for url in self.requests))
            self.assertFalse(any("/runs/999" in url for url in self.requests))
            self.assertEqual(1, sum("/runs/71/artifacts?" in url for url in self.requests))
            self.assertEqual(raw, self.receipt_path.read_bytes())

    def test_reviewed_original_workflow_rotation_keeps_binary_package_and_one_run_read(self):
        original_pin = "de7be70f78755f05e91661c0c8405604cf4f63a2"
        current_pin = "65434c16fd01b00cf51cf41def0e4d7e7ab70821"
        self.f.run["referenced_workflows"] = [{
            "path": "codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority",
            "sha": original_pin, "ref": "refs/heads/reuse-authority"}]
        for phase in self.receipts:
            self.configure(phase)
            raw = self.receipt_path.read_bytes()
            self.requests.clear()
            with self.subTest(phase=phase):
                self.assertEqual({"artifact_id": 701, "artifact_sha256": self.f.artifact["digest"]},
                                 self.call(trusted_workflow_sha=current_pin))
                self.assertEqual(raw, self.receipt_path.read_bytes())
                self.assertEqual(1, sum(url.endswith("/runs/71/attempts/2") for url in self.requests))
                self.assertIsNone(locator.products._CI_OBSERVATIONS.get())

    def test_rotated_original_retains_exact_workflow_job_and_attempt_checks(self):
        original_pin = "de7be70f78755f05e91661c0c8405604cf4f63a2"
        current_pin = "65434c16fd01b00cf51cf41def0e4d7e7ab70821"
        self.f.run["referenced_workflows"] = [{
            "path": "codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority",
            "sha": original_pin, "ref": "refs/heads/reuse-authority"}]
        baseline = deepcopy((self.f.run, self.f.jobs, self.f.commit))
        for mutation in ("unknown-pin", "wrong-path", "wrong-ref", "duplicate", "failed-job", "attempt", "tree"):
            self.f.run, self.f.jobs, self.f.commit = deepcopy(baseline)
            reference = self.f.run["referenced_workflows"][0]
            if mutation == "unknown-pin": reference["sha"] = "d" * 40
            elif mutation == "wrong-path": reference["path"] = reference["path"].replace("product-validation", "other")
            elif mutation == "wrong-ref": reference["ref"] = "refs/heads/other"
            elif mutation == "duplicate": self.f.run["referenced_workflows"].append(deepcopy(reference))
            elif mutation == "failed-job": self.f.jobs[0]["conclusion"] = "failure"
            elif mutation == "attempt": self.f.run["run_attempt"] = 1
            else: self.f.commit["tree"]["sha"] = "d" * 40
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.call(trusted_workflow_sha=current_pin)
            self.assertIsNone(locator.products._CI_OBSERVATIONS.get())

    def test_invalid_caller_pin_and_ineligible_original_fail_before_http(self):
        for pin in (None, "", "a" * 39, "A" * 40, 1):
            self.requests.clear()
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                self.call(trusted_workflow_sha=pin)
            self.assertEqual([], self.requests)
        raw = self.receipt_path.read_bytes()
        for field, value in (("repository", "other/repository"), ("workflowPath", ".github/workflows/other.yml"),
                             ("event", "workflow_dispatch")):
            changed = {**self.receipt, "producer": {**self.receipt["producer"], field: value}}
            self.receipt_path.write_bytes(canonical_json_bytes(changed))
            self.requests.clear()
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.call()
            self.assertEqual([], self.requests)
        self.receipt_path.write_bytes(raw)

    def test_missing_duplicate_expired_or_wrong_key_attempt_tree_never_falls_back(self):
        baseline = deepcopy(self.f.artifact)
        for mutation in ("missing", "duplicate", "expired", "key", "attempt", "tree", "id", "digest"):
            self.listing = [deepcopy(baseline)]
            if mutation == "missing": self.listing = []
            elif mutation == "duplicate": self.listing.append(deepcopy(baseline))
            elif mutation == "expired": self.listing[0]["expired"] = True
            elif mutation == "key": self.listing[0]["name"] = baseline["name"].replace(
                self.receipt["buildKey"].removeprefix("sha256:"), "d" * 64)
            elif mutation == "attempt": self.listing[0]["name"] = baseline["name"].replace("attempt-2", "attempt-8")
            elif mutation == "tree": self.listing[0]["name"] = baseline["name"].replace("b" * 40, "e" * 40)
            elif mutation == "id": self.listing[0]["id"] = True
            else: self.listing[0]["digest"] = "bad"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.call()

    def test_exact_keyed_matrix_names_preserve_original_binary_and_package(self):
        for phase in self.receipts:
            self.configure(phase)
            raw = self.receipt_path.read_bytes()
            base = self.f.jobs[0]["name"]
            self.f.jobs[0]["name"] = f"{base} ({self.receipt['buildKey']}, ..."
            with self.subTest(phase=phase):
                self.assertEqual({"artifact_id": 701, "artifact_sha256": self.f.artifact["digest"]}, self.call())
                self.assertEqual(raw, self.receipt_path.read_bytes())
                self.f.jobs.append({**self.f.jobs[0], "name": base})
                with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                    self.call()
                self.f.jobs.pop()
                self.f.jobs[0]["name"] = f"{base} (sha256:{'0' * 64}, ..."
                with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                    self.call()

    def test_official_job_pin_run_detail_and_window_checks_remain_mandatory(self):
        baseline = deepcopy((self.f.run, self.f.jobs, self.f.artifact))
        for mutation in ("job", "failed", "pin", "attempt", "run", "head", "window", "detail", "url"):
            self.f.run, self.f.jobs, self.f.artifact = deepcopy(baseline)
            if mutation == "job": self.f.jobs[0]["name"] += "-other"
            elif mutation == "failed": self.f.jobs[0]["conclusion"] = "failure"
            elif mutation == "pin": self.f.run["referenced_workflows"][0]["sha"] = "d" * 40
            elif mutation == "attempt": self.f.run["run_attempt"] = 1
            elif mutation == "run": self.f.artifact["workflow_run"]["id"] = 999
            elif mutation == "head": self.f.artifact["workflow_run"]["head_sha"] = "e" * 40
            elif mutation == "window": self.f.artifact["created_at"] = "2026-09-11T09:15:00Z"
            elif mutation == "url": self.f.artifact["archive_download_url"] = "https://elsewhere.invalid/archive"
            self.listing = [deepcopy(self.f.artifact)]
            if mutation == "detail": self.f.artifact["digest"] = "sha256:" + "d" * 64
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.call()

    def test_noncanonical_malformed_or_non_ios_binary_package_receipts_fail_before_http(self):
        raw = self.receipt_path.read_bytes()
        for field, value in (("product", "runtime"), ("component", "javascript"),
                             ("phase", "validation"), ("target", "ios-arm64"),
                             ("schemaVersion", True), ("buildKey", "sha256:" + "0" * 64)):
            self.receipt_path.write_bytes(canonical_json_bytes({**self.receipt, field: value}))
            with self.subTest(field=field), patch.object(locator.products, "_observe_ci_producer_jobs") as observe, \
                    self.assertRaises(ValueError):
                self.call()
            observe.assert_not_called()
        for invalid in (json.dumps(self.receipt, indent=2).encode(), b'{"schemaVersion":1,"schemaVersion":1}\n'):
            self.receipt_path.write_bytes(invalid)
            with self.assertRaises(ValueError):
                self.call()
        self.receipt_path.write_bytes(raw)

    def test_no_secret_entry_and_exit_and_no_empty_token(self):
        for live in (False, True):
            selected = os.environ if live else self.environment
            selected["CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"] = ""
            try:
                with patch.object(locator, "read_regular_file_bytes") as read, self.assertRaises(ValueError):
                    self.call()
                read.assert_not_called()
            finally:
                del selected["CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"]
        with patch.object(locator, "read_regular_file_bytes") as read, self.assertRaises(ValueError):
            self.call(token="")
        read.assert_not_called()
        gate = locator.products._require_artifact_job_window
        def mutate(*args):
            gate(*args)
            self.environment["CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"] = ""
        with patch.object(locator.products, "_require_artifact_job_window", side_effect=mutate), self.assertRaises(ValueError):
            self.call()

    def test_original_raw_and_parsed_receipt_mutations_reject_but_current_run_changes_do_not_relabel(self):
        raw = self.receipt_path.read_bytes()
        validate = locator.products.validate_phase_receipt
        gate = locator.products._require_artifact_job_window
        for selected in ("raw", "parsed", "current-environment"):
            self.receipt_path.write_bytes(raw)
            parsed = []
            def receipt(value):
                result = validate(value)
                parsed.append(result)
                return result
            def mutate(*args):
                gate(*args)
                if selected == "raw": self.receipt_path.write_bytes(raw + b" ")
                elif selected == "parsed": parsed[0]["productVersion"] = "0.9.0"
                else: self.environment["GITHUB_RUN_ID"] = "1000"
            with self.subTest(selected=selected), patch.object(locator.products, "validate_phase_receipt", side_effect=receipt), \
                    patch.object(locator.products, "_require_artifact_job_window", side_effect=mutate):
                if selected == "current-environment":
                    self.assertEqual({"artifact_id": 701, "artifact_sha256": self.f.artifact["digest"]}, self.call())
                else:
                    with self.assertRaisesRegex(ValueError, "changed during observation"):
                        self.call()


if __name__ == "__main__":
    unittest.main()
