"""Apple SDK reruns over real shard, ZIP and job gates with synthetic GitHub replies."""

from contextlib import nullcontext
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from ci.tests import test_sdk_apple_validation_bootstrap as bootstrap
from ci.tests import test_sdk_apple_preparation_capture as preparation
from ci.tests import test_sdk_apple_worker_collection as collection
from ci.tests import test_sdk_apple_prepared_release as signing
from ci.tests.test_product_resume_capture import archive
from products.inventory import regular_file_inventory, sha256_bytes, write_canonical_json
import sdk_apple_attestation_capture
import sdk_apple_upload_locator as locator
import sdk_ios_original_validation as validation


def start(attempt, day=11):
    return f"2026-09-{day:02d}T{5 + 2 * attempt:02d}:00:00Z"


class AppleRelayTest(unittest.TestCase):
    def fixture(self, kind):
        f = kind("runTest")
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def relay(self, source, fault=None):
        api = source.api
        def answer(url, token):
            if "/runs/71/artifacts?" in url:
                orphan = dict(source.artifact, id=702, name=source.artifact["name"].replace("-attempt-2", "-attempt-1"))
                return json.dumps({"artifacts": [orphan, source.artifact]}).encode()
            if "/attempts/" not in url:
                return api(url, token)
            n = int(url.split("/attempts/")[1].split("/")[0])
            run = dict(source.run, run_attempt=n, run_started_at=start(n))
            job = dict(source.jobs[0], id=79+n, run_attempt=n)
            if n == 3:
                if fault == "failure": job["conclusion"] = "failure"
                if fault == "window": job["started_at"] = "2026-09-11T10:02:00Z"
                if fault == "head": job["head_sha"] = "c"*40
                if fault == "wrong attempt": job["run_attempt"] = 2
                if fault == "workflow": run["referenced_workflows"] = []
                if fault == "missing clock": del run["run_started_at"]
            return json.dumps({"jobs": [job]} if "/jobs?" in url else run).encode()
        source.api = answer

    def locate(self, source, environment, mode, target, key=None):
        with patch.object(locator.products, "_validate_plan", return_value=source.plan), \
                patch("reuse.api_request", side_effect=source.api):
            return locator.locate_apple_upload(source.plan_path, source.root, mode=mode, target=target,
                trusted_workflow_sha=source.pin, expected_build_key=key,
                environ=environment, token="synthetic-token")

    def test_worker_retained_for_later_preparation(self):
        f = self.fixture(bootstrap.SdkAppleValidationBootstrapTest)
        f.environment["GITHUB_RUN_ATTEMPT"] = "4"
        self.relay(f.source)
        key = json.loads(f.original_receipt)["buildKey"]
        found = self.locate(f.source, f.environment, "validation", f.source.target, key)
        self.assertEqual(701, found["artifact_id"])
        result = f.call(**found)
        self.assertEqual(f.source.producer, result["captureProducer"])
        self.assertEqual(81, result["observed"][0]["jobs"][0]["id"])

    def test_preparation_retained_for_later_protected_signer(self):
        f = self.fixture(preparation.ApplePreparationCaptureTest)
        environment = {"GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "4"}
        self.relay(f.fixture)
        found = self.locate(f.fixture, environment, "preparation", f.target)
        self.assertEqual(701, found["artifact_id"])
        result = f.call(environ=environment, **found)
        self.assertEqual(f.fixture.producer, result["captureProducer"])
        self.assertEqual(81, result["observed"][0]["jobs"][0]["id"])

    def test_no_fallback_across_changed_intermediate_job_or_workflow(self):
        for fault in ("failure", "window", "head", "wrong attempt", "workflow", "missing clock"):
            f = self.fixture(preparation.ApplePreparationCaptureTest)
            self.relay(f.fixture, fault)
            environment = {"GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "4"}
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                f.call(environ=environment)
            self.assertFalse(f.fixture.output.exists())

    def test_issue_real_signature_for_retained_worker_and_preparation(self):
        # Synthetic Git, GitHub and semantic replay. Real capture, compact
        # binding, temporary release key, Ed25519 signature and signed upload.
        f = self.fixture(bootstrap.SdkAppleValidationBootstrapTest)
        s = f.source
        self.relay(s)
        f.environment["GITHUB_RUN_ATTEMPT"] = "3"
        transport = f.call()
        receipt_digest = transport["validationReceiptSha256"]
        prepared = s.work / "prepared"
        worker = dict(receiptBytes=s.receipt_bytes, receipt=json.loads(s.receipt_bytes), capture=s.output)
        with patch.object(validation, "verified_original_ios_validation", return_value=nullcontext(worker)):
            validation.prepare_ios_validation_signing_inputs(s.plan_path, s.receipt_path, prepared,
                target=s.target, expected_receipt_sha256=receipt_digest, artifact_id=701,
                artifact_sha256=s.artifact["digest"], trusted_workflow_sha=s.pin, repository_root=s.root,
                environ=f.environment, token="synthetic-token", policy_revision=s.producer["commit"],
                keyring=s.root, keys_directory=s.root, tooling_keyring=s.root, tooling_keys_directory=s.root,
                tooling_evidence=s.root, tooling_public_key=s.root, java_executable=s.root,
                required_trust_domain="release")
        signer = self.fixture(signing.ApplePreparedReleaseTest)
        current = {**s.producer, "runAttempt": 4}
        environment = {**signer.environment, "GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "4"}
        signer.context.return_value = (signer.trusted, current, "9"*40, {}, "synthetic authorization")
        signer.validate.side_effect = None
        signer.validate.return_value = s.plan
        signer.consumer.side_effect = locator.products._consumer
        signer.prepare.side_effect = preparation.capture.capture_apple_signing_preparation
        signer.original.side_effect = locator.products.capture_sdk_ios_validation_upload
        uploads = {701: s.artifact}
        bodies = {701: s.raw}
        jobs = {}
        def publish(index, attempt, job, name, files):
            bodies[index] = archive(files)
            hour = 6 + 2*attempt
            jobs[attempt] = dict(s.jobs[0], name="product-validation / " + job,
                started_at=f"2026-09-11T{hour}:00:00Z", completed_at=f"2026-09-11T{hour}:30:00Z")
            uploads[index] = dict(s.artifact, id=index, size_in_bytes=len(bodies[index]),
                digest=sha256_bytes(bodies[index]), created_at=f"2026-09-11T{hour}:15:00Z",
                name=f"codex-agent-{name}-{current['tree']}-attempt-{attempt}",
                archive_download_url=s.artifact["archive_download_url"].replace("/701/", f"/{index}/"))
        publish(703, 3, "sdk-apple-signing-prepare-ios-arm64", "sdk-apple-signing-preparation-ios-arm64",
                {path: (prepared / path).read_bytes() for path in (
                    "preparation.json", "capture/capture-transport.json", "capture/plan/impact-plan.json")})
        def api(url, token):
            if "/actions/artifacts/" in url:
                return json.dumps(uploads[int(url.rsplit("/", 1)[1])]).encode()
            data = s.api(url, token)
            if "/jobs?" not in url:
                return data
            n = int(url.split("/attempts/")[1].split("/")[0])
            page = json.loads(data)
            page["jobs"].extend(dict(job, id=100*i+n, run_attempt=n) for i, job in jobs.items() if i <= n)
            return json.dumps(page).encode()
        with patch("reuse.api_request", side_effect=api), \
                patch.object(locator.products, "_validate_plan", return_value=s.plan), \
                patch.object(locator.products, "download_artifact_to_file",
                    side_effect=lambda item, token, output, **kwargs: Path(output).write_bytes(bodies[item["id"]])):
            caller = signing.release.attest_prepared_apple_validation_ci(signer.trusted, s.root,
                s.plan_path, s.receipt_path, signer.destination, target=s.target, expected_receipt_sha256=receipt_digest,
                artifact_id=701, artifact_sha256=s.artifact["digest"], preparation_artifact_id=703,
                preparation_artifact_sha256=uploads[703]["digest"], trusted_source_sha="e"*40,
                trusted_workflow_sha=s.pin, transport_producer=current, event_payload={"number": 31},
                environment=environment, validation_archive=s.output / "transport.zip", token="synthetic-token")
            self.assertEqual(current, caller["transportProducer"])
            for role, attempt in (("validation", 2), ("preparation", 3)):
                path = signer.destination / f"{role}-transport/capture-transport.json"
                self.assertEqual(attempt, json.loads(path.read_bytes())["captureProducer"]["runAttempt"])
            publish(704, 4, "sdk-apple-validation-attestation-ios-arm64",
                f"sdk-apple-validation-evidence-ios-arm64-{receipt_digest[7:]}",
                {r["relativePath"]: (signer.destination / r["relativePath"]).read_bytes()
                 for r in regular_file_inventory(signer.destination, allow_empty=True)})
            signed = sdk_apple_attestation_capture.capture_apple_validation_attestation(
                s.plan_path, s.work / "signed", target=s.target, expected_receipt_sha256=receipt_digest,
                artifact_id=704, artifact_sha256=uploads[704]["digest"], trusted_workflow_sha=s.pin,
                repository_root=s.root, environ={**f.environment, "GITHUB_RUN_ATTEMPT": "5"},
                token="synthetic-token", original_run_attempt=4)
            self.assertEqual(current, signed["captureProducer"])

    def test_worker_signer_and_collector_in_three_attempts(self):
        for failed in (False, True):
            f = self.fixture(collection.AppleWorkerCollectionTest)
            instance, ready, raw = f.shard("ios-arm64")
            write_canonical_json(f.discovery / "producer.json", f.producer)
            f.environment["GITHUB_RUN_ATTEMPT"] = "4"
            with self.subTest(failed=failed), f.controls({instance: ready}, {instance: raw}) as controls:
                replay, listed, captured, admitted, artifacts = controls
                replay.return_value.producer = {**f.producer, "runAttempt": 4}
                artifact, = artifacts
                artifact.update(name=artifact["name"].replace("-attempt-2", "-attempt-3"),
                                created_at="2026-09-08T12:05:00Z")
                query = collection.adapter.api_json
                api, pages = query.side_effect, listed.side_effect
                def read(url, token):
                    if "/attempts/" not in url:
                        return api(url, token)
                    n = int(url.rsplit("/", 1)[1])
                    return dict(api(url[:-1]+"2", token), run_attempt=n, run_started_at=start(n, 8))
                def jobs(url, field, token):
                    if field != "jobs":
                        return pages(url, field, token)
                    n = int(url.split("/attempts/")[1].split("/")[0])
                    rows = pages(url.replace(f"/attempts/{n}/", "/attempts/2/"), field, token)
                    result = [dict(j, run_attempt=n, id=j["id"] + 10000*(n-2)) for j in rows]
                    signer = result[-1]
                    if n == 2 or n == 4 and failed:
                        signer["conclusion"] = "failure"
                    else:
                        signer.update(started_at="2026-09-08T12:00:00Z", completed_at="2026-09-08T12:10:00Z")
                    return result
                query.side_effect, listed.side_effect = read, jobs
                row, = f.collect(f.repository / "build/collected")["rows"]
                if failed:
                    self.assertEqual("failure", row["result"])
                    admitted.assert_not_called()
                else:
                    self.assertEqual("success", row["result"], row["reason"])
                    self.assertEqual(3, captured.call_args.kwargs["original_run_attempt"])
                    admitted.assert_called_once()
