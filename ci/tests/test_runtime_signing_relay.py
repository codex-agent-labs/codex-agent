"""GitHub reissues job rows on each attempt. Keep the actual Runtime executions."""

from copy import deepcopy
import io
import json
from pathlib import Path
import re
import unittest
from unittest.mock import patch
import zipfile

from ci import runtime_preparation_capture as capture
from ci import runtime_preparation_locator as locator
from ci.tests import test_runtime_preparation_locator as fixture
from products.inventory import canonical_json_bytes, sha256_bytes
from products.registry import NATIVE_TARGETS


class RuntimeSigningRelayTest(unittest.TestCase):
    def setUp(self):
        self.example = fixture.RuntimePreparationLocatorTest(methodName="runTest")
        self.addCleanup(self.example.doCleanups)
        self.example.setUp()
        self.f = self.example.f
        self.options = dict(trusted_workflow_sha=self.f.pin, token="synthetic-token",
            environ={"GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "3"})
        self.runs = {i: dict(self.f.run, run_attempt=i, run_started_at=f"2026-09-11T{9+i:02}:00:00Z")
                     for i in (1, 2, 3)}
        self.jobs = {n: [] for n in self.runs}
        self.uploads, self.archives = {}, {}
        self.enterContext(patch.object(capture.products, "_validate_plan", return_value=self.f.plan))
        self.enterContext(patch("reuse.api_request", side_effect=self.api))
        self.enterContext(patch.object(capture.products, "download_artifact_to_file", side_effect=self.download))

    def download(self, artifact, token, destination, *, max_bytes):
        raw = self.archives[artifact["id"]]
        self.assertLessEqual(len(raw), max_bytes)
        Path(destination).write_bytes(raw)

    def api(self, url, token):
        if match := re.search(r"/runs/71/attempts/(\d)(.*)$", url):
            attempt = int(match[1])
            value = {"jobs": self.jobs[attempt]} if match[2].startswith("/jobs?") else self.runs[attempt]
        elif "/runs/71/artifacts?" in url:
            value = {"artifacts": list(self.uploads.values())}
        elif match := re.search(r"/actions/artifacts/(\d+)$", url):
            value = self.uploads[int(match[1])]
        else:
            return self.f.api(url, token)
        return json.dumps(value).encode()

    def add(self, target, executed, *, native=False, changed_caller=False):
        identifier = 701 + len(self.uploads)
        name = "runtime-native-attestation" if native else "runtime-signing-prepare"
        upload = "runtime-release-handoff" if native else "runtime-signing-preparation"
        for attempt in range(executed, 4):
            self.jobs[attempt].append(dict(self.f.jobs[0], id=identifier + 100 * attempt,
                name=f"product-validation / {name}-{target}", run_attempt=attempt,
                started_at=f"2026-09-11T{9+executed:02}:01:00Z", completed_at=f"2026-09-11T{9+executed:02}:30:00Z"))
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            if native:
                caller = dict(transportProducer=dict(self.f.producer, runAttempt=executed),
                              trustedWorkflowSha=self.f.pin, target="forged" if changed_caller else target)
                archive.writestr("caller.json", canonical_json_bytes(caller))
                archive.writestr("runtime-input/attestation.json", target.encode())
                archive.writestr("original-evidence/other.bin", b"additional evidence")
            else:
                archive.writestr("preparation.json", b"{}\n")
                archive.writestr("selected-state-transport/reference.json", b"{}\n")
                archive.writestr("selected-inputs/selection.json", b"{}\n")
        self.archives[identifier] = raw.getvalue()
        self.uploads[identifier] = dict(self.f.artifact, id=identifier, size_in_bytes=len(raw.getvalue()),
            digest=sha256_bytes(raw.getvalue()), created_at=f"2026-09-11T{9+executed:02}:15:00Z",
            name=f"codex-agent-{upload}-{target}-{self.f.producer['tree']}-attempt-{executed}",
            archive_download_url=self.f.artifact["archive_download_url"].replace("701", str(identifier)))
        return self.uploads[identifier]

    def locate(self, target):
        return locator.locate_runtime_signing_preparation(self.f.plan_path, self.f.root, target=target, **self.options)

    def test_all_six_preparations_follow_actual_execution_and_independent_capture(self):
        for index, target in enumerate((*NATIVE_TARGETS, "aggregate")):
            with self.subTest(target=target):
                executed = index % 2 + 1
                upload = self.add(target, executed)
                args = self.locate(target)
                self.assertEqual(upload["id"], args["artifact_id"])
                self.assertEqual(upload["digest"], args["artifact_sha256"])
                result = capture.capture_runtime_signing_preparation(self.f.plan_path, self.f.work / target,
                    repository_root=self.f.root, target=target, **args, **self.options)
                self.assertEqual(dict(self.f.producer, runAttempt=executed), result["captureProducer"])
                self.assertEqual(executed, result["observed"][0]["run"]["run_attempt"])

    def test_carry_requires_consecutive_success_same_window_head_job_pin_unique_live_upload(self):
        target = "aggregate"
        self.add(target, 1)
        baseline = deepcopy((self.runs, self.jobs, self.uploads))
        for mutation in ("failed", "later", "missing", "pin", "attempt", "head", "time", "dup",
                         "job", "start", "window", "updated", "expired", "duplicated"):
            self.runs, self.jobs, self.uploads = deepcopy(baseline)
            if mutation == "failed": self.jobs[3][0]["conclusion"] = "failure"
            if mutation == "later":
                self.jobs[3][0].update(started_at="2026-09-11T12:01:00Z", completed_at="2026-09-11T12:15:00Z")
            if mutation == "missing": self.jobs[2].clear()
            if mutation == "pin": self.runs[1]["referenced_workflows"] = []
            if mutation == "attempt": self.jobs[3][0]["run_attempt"] = 1
            if mutation == "head": self.jobs[1][0]["head_sha"] = "e" * 40
            if mutation == "time": self.jobs[2][0]["started_at"] = "2026-09-11T10:02:00Z"
            if mutation == "dup": self.jobs[2].append(dict(self.jobs[2][0], id=82))
            if mutation == "job": self.jobs[1][0]["name"] += "-other"
            if mutation == "start":
                del self.runs[3]["run_started_at"], self.jobs[3][0]["run_attempt"]
                self.uploads[701]["name"] = self.uploads[701]["name"].replace("attempt-1", "attempt-3")
            if mutation == "window": self.uploads[701]["created_at"] = "2026-09-11T12:12:00Z"
            if mutation == "updated": self.uploads[701]["updated_at"] = "2026-09-11T12:12:00Z"
            if mutation == "expired": self.uploads[701]["expired"] = True
            if mutation == "duplicated": self.uploads[702] = dict(self.uploads[701], id=702)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.locate(target)

    def native(self):
        return capture.capture_current_native_handoffs(self.f.plan_path, self.f.root,
            destination=self.f.output, **self.options)

    def test_five_mixed_handoffs_bind_each_original_signer_and_project_only_consumed_files(self):
        for i, target in enumerate(NATIVE_TARGETS):
            self.add(target, i % 3 + 1, native=True)
        self.native()
        self.assertEqual(set(NATIVE_TARGETS), {path.name for path in self.f.output.iterdir()})
        for target in NATIVE_TARGETS:
            source = self.f.output / target
            self.assertEqual({"runtime-input"}, {path.name for path in source.iterdir()})
            self.assertEqual(target.encode(), (source / "runtime-input/attestation.json").read_bytes())

    def test_stale_forged_or_damaged_native_handoff_never_publishes_any(self):
        for mutation in ("failed", "newer", "dup", "body", "caller", "late"):
            self.jobs = {n: [] for n in self.runs}
            self.uploads.clear()
            for i, target in enumerate(NATIVE_TARGETS):
                self.add(target, i % 3 + 1, native=True, changed_caller=mutation == "caller" and i == 4)
            if mutation == "failed": self.jobs[3][-1]["conclusion"] = "failure"
            if mutation == "newer":
                self.jobs[3][-1].update(started_at="2026-09-11T12:01:00Z", completed_at="2026-09-11T12:15:00Z")
            if mutation == "dup": self.uploads[710] = dict(self.uploads[705], id=710)
            if mutation == "body": self.archives[705] = self.archives[705][:-1] + b"z"
            if mutation == "late": self.uploads[705]["created_at"] = "2026-09-11T12:25:00Z"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.native()
            self.assertFalse(self.f.output.exists())
