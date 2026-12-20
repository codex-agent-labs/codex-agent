"""Replayed original Contract output and Runtime PGP input. No real network or signing."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import textwrap
import unittest
from unittest.mock import patch

from ci import contract_phase10_maven_caller as pgp
from ci import product_reuse as parent
from ci import runtime_phase10_upload_locator as locator
from ci.tests import test_runtime_aggregate_upload as fixture


class ContractAttemptRelayTest(unittest.TestCase):
    def setUp(self):
        self.source = source = fixture.RuntimeAggregateUploadTest(methodName="runTest")
        self.addCleanup(source.doCleanups)
        source.setUp()
        source.run["run_started_at"] = "2026-09-11T09:00:00Z"
        source.jobs[0]["run_attempt"] = 2
        self.listed = [source.artifact]
        self.event = source.work / "event.json"
        self.event.write_text(json.dumps({"number": 31}))
        self.env = {"GITHUB_REPOSITORY": source.producer["repository"],
                    "GITHUB_SHA": source.producer["commit"], "VALIDATION_TREE": source.producer["tree"],
                    "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(self.event),
                    "GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "3", "GITHUB_TOKEN": "synthetic-token",
                    "OUTPUT_ID": "701", "OUTPUT_DIGEST": source.artifact["digest"],
                    "TRUSTED_WORKFLOW_SHA": source.pin}
        self.override = {}

    def api(self, url, token):
        if url.endswith("/attempts/3"):
            return json.dumps(dict(self.source.run,
                run_attempt=3, run_started_at="2026-09-11T11:00:00Z")).encode()
        if "/attempts/3/jobs?" in url:
            projected = {**self.source.jobs[0], "id": 82, "run_attempt": 3, **self.override}
            return json.dumps({"jobs": [projected]}).encode()
        if "/runs/71/artifacts?" in url:
            return json.dumps({"artifacts": self.listed}).encode()
        return self.source.api(url, token)

    def test_exact_runtime_aggregate_for_pgp_after_signer_only_interruption(self):
        source = self.source
        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/runtime-phase10-maven.yml"
        command = workflow.read_text().split("attempt=$(cd trusted-source && python3 -B - <<'PYTHON'\n", 1)[1]
        snippet = textwrap.dedent(command.split("          PYTHON\n", 1)[0])
        self.assertIn('--original-run-id "$GITHUB_RUN_ID" --original-run-attempt "$attempt"', command)
        with patch.dict("os.environ", self.env, clear=True), patch("reuse.api_request", side_effect=self.api), \
                patch.object(parent, "_validate_plan", return_value=source.plan), \
                patch.object(locator.products, "_validate_plan", return_value=source.plan), \
                patch.object(locator.products, "download_artifact_to_file",
                    side_effect=lambda a, t, dest, **kw: dest.write_bytes(source.raw)):
            output = StringIO()
            with redirect_stdout(output):
                exec(snippet, {})
            self.assertEqual("2", output.getvalue().strip())
            result = locator.capture_observed_runtime_phase10_upload(source.plan_path, source.root, source.output,
                trusted_workflow_sha=source.pin, expected_build_key=source.key,
                expected_metadata_receipt_sha256=source.digest, original_run_id=71,
                original_run_attempt=int(output.getvalue()), token="synthetic-token")
            self.assertEqual(source.producer, result["captureProducer"])
            self.assertEqual(source.raw, (source.output / "transport.zip").read_bytes())
            self.override["conclusion"] = "failure"
            with self.assertRaises(ValueError):
                exec(snippet, {})

    def test_runtime_pgp_does_not_forward_an_attempt_without_its_boundary(self):
        source = self.source
        run = dict(source.run)
        run.pop("run_started_at")
        jobs = [dict(source.jobs[0])]
        jobs[0].pop("run_attempt")
        with self.assertRaisesRegex(ValueError, "Contract relay requires the actual attempt boundary"):
            parent._contract_origin(source.producer, fixture.JOB, ".github/workflows/product-validation.yml",
                source.pin, "synthetic-token", {"run": run, "jobs": jobs})

    def test_carried_contract_sidecars_pin_one_successful_signer_before_forwarding(self):
        source = self.source
        source.run["referenced_workflows"][0]["path"] = (
            f"{source.producer['repository']}/.github/workflows/contract-phase10-maven.yml@{source.pin}")
        source.jobs[0]["name"] = "product-validation / contract-phase10-maven / contract-phase10-maven-sidecars"
        source.artifact["name"] = f"codex-agent-contract-phase10-maven-original-{source.producer['tree']}-attempt-2"
        with patch.dict("os.environ", self.env, clear=True), patch("reuse.api_request", side_effect=self.api), \
                patch.object(locator.products, "download_artifact_to_file",
                    side_effect=lambda a, t, dest, **kw: dest.write_bytes(source.raw)) as downloaded:
            for changes in ({"conclusion": "cancelled"}, {"head_sha": "1" * 40}, {"id": 0},
                            {"started_at": "2026-09-11T10:01:00Z"}, {"run_attempt": 2},
                            {"started_at": "2026-09-11T12:00:00Z", "completed_at": "2026-09-11T12:30:00Z"}):
                with self.subTest(changes=changes), patch.dict(self.override, changes), self.assertRaises(ValueError):
                    pgp.capture_sidecar_original(source.output)
                self.assertFalse(source.output.exists())
            for key, value in (("OUTPUT_ID", "702"), ("OUTPUT_DIGEST", "sha256:" + "5" * 64),
                               ("TRUSTED_WORKFLOW_SHA", "9" * 40), ("GITHUB_RUN_ID", "0")):
                with self.subTest(key=key), patch.dict("os.environ", {key: value}), self.assertRaises(ValueError):
                    pgp.capture_sidecar_original(source.output)
            self.listed.append(deepcopy(source.artifact))
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                pgp.capture_sidecar_original(source.output)
            self.listed.pop()
            downloaded.assert_not_called()
            pgp.capture_sidecar_original(source.output)
            downloaded.assert_called_once()
            for name, raw in source.files.items():
                self.assertEqual(raw, (source.output / name).read_bytes())
