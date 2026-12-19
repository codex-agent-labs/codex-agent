import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))

import reuse  # noqa: E402
import runtime_reference_transport as transport  # noqa: E402
pins = transport

API = "https://api.github.com/repos/codex-agent-labs/codex-agent/"
SHA = "a" * 40


def body(value):
    return json.dumps(value).encode()


ATTEMPT = API + "actions/runs/45493386510/attempts/1"
JOBS = API + "actions/runs/45493386510/attempts/1/jobs?per_page=100&page=1"
JOB = API + "actions/jobs/7"
COMMIT = API + f"git/commits/{SHA}"
PULL = API + "pulls/31"
LIVE = {
    ATTEMPT: body({"id": 45493386510, "run_attempt": 1, "status": "completed", "conclusion": "success"}),
    JOBS: body({"total_count": 1, "jobs": [{"id": 7, "run_id": 45493386510, "run_attempt": 1,
                                             "status": "completed", "conclusion": "success"}]}),
    JOB: body({"id": 7, "run_id": 45493386510, "run_attempt": 1, "status": "completed", "conclusion": "failure"}),
    COMMIT: body({"sha": SHA, "tree": {"sha": "b" * 40}}),
}


class PinnedReadsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pinned-reads-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "pinned-reads"
        self.addCleanup(patch.stopall)
        patch.object(pins, "_pinned_loaded", None).start()
        patch.object(pins, "_pinned_reported", set()).start()

    def configure(self, entries=LIVE):
        pins.build_pinned_reads(dict(entries), self.root)
        self.authorize_manifest()

    def authorize_manifest(self):
        digest = hashlib.sha256((self.root / pins.PINNED_READS_MANIFEST).read_bytes()).hexdigest()
        # Synthetic approved verifier for fixture-only response sets.
        patch.object(pins, "PINNED_READS_SHA256", digest).start()
        patch.dict("os.environ", {pins.PINNED_READS_ENVIRONMENT: str(self.root),
                                  "CODEX_AGENT_PINNED_READS_SHA256": digest}).start()

    def test_every_pinned_shape_is_served_exactly_and_without_a_request(self):
        self.configure()
        with patch.object(reuse, "api_request", side_effect=AssertionError("network")):
            for url, raw in LIVE.items():
                self.assertEqual(json.loads(raw), transport.api_json(url, "token"))

    def test_merged_pull_with_changed_base_is_always_live(self):
        old = {"number": 31, "state": "closed", "merged": True,
               "merge_commit_sha": SHA, "base": {"ref": "main"}}
        with self.assertRaisesRegex(ValueError, "not a pinnable"):
            pins.check_immutable_read(PULL, body(old))
        self.configure()
        fresh = dict(old, base={"ref": "changed"})
        with patch.object(reuse, "api_request", return_value=body(fresh)) as live:
            self.assertEqual(fresh, transport.api_json(PULL, "token"))
        live.assert_called_once_with(PULL, "token")

    def test_a_pinned_hit_chooses_no_credential(self):
        self.configure()
        with patch.object(transport, "token_for", side_effect=AssertionError("credential")), \
                patch.object(reuse, "api_request", side_effect=AssertionError("network")):
            self.assertEqual(json.loads(LIVE[JOB]), transport.api_json(JOB, "token"))

    def test_unconfigured_jobs_read_live_and_report_nothing(self):
        patch.dict("os.environ", {pins.PINNED_READS_ENVIRONMENT: ""}).start()
        stderr = io.StringIO()
        with patch.object(reuse, "api_request", return_value=LIVE[ATTEMPT]) as live, patch("sys.stderr", stderr):
            transport.api_json(ATTEMPT, "token")
        live.assert_called_once()
        self.assertEqual("", stderr.getvalue())

    def test_a_miss_reads_live_and_reports_the_path_once_for_harvest(self):
        self.configure({COMMIT: LIVE[COMMIT]})
        stderr = io.StringIO()
        with patch.object(reuse, "api_request", return_value=LIVE[ATTEMPT]) as live, patch("sys.stderr", stderr):
            transport.api_json(ATTEMPT, "token")
            transport.api_json(ATTEMPT, "token")
        self.assertEqual(2, live.call_count)
        self.assertEqual("github-pinnable-miss path=/repos/codex-agent-labs/codex-agent/actions/runs/45493386510"
                         "/attempts/1\n", stderr.getvalue())

    def test_mutable_or_foreign_reads_are_never_pinnable(self):
        for url in (API + "actions/artifacts/5", API + f"compare/{SHA}...main", API + f"commits/{SHA}/pulls",
                    API + "actions/runs/45493386510", API + "actions/runs/1/attempts/1/jobs",
                    API + "actions/runs/1/attempts/1/jobs?per_page=100&page=1&filter=latest",
                    "https://api.github.com/repos/other/repo/git/commits/" + SHA,
                    "http://api.github.com/repos/codex-agent-labs/codex-agent/pulls/31",
                    "https://uploads.github.com/repos/codex-agent-labs/codex-agent/pulls/31"):
            self.assertIsNone(pins.pinnable_key(url), url)
        self.configure()
        with patch.object(reuse, "api_request", return_value=b"{}") as live:
            transport.api_json(API + "actions/artifacts/5", "token")
        live.assert_called_once()

    def test_only_immutable_responses_can_be_pinned(self):
        mutable = {
            ATTEMPT: {"id": 45493386510, "run_attempt": 1, "status": "in_progress", "conclusion": None},
            JOBS: {"total_count": 1, "jobs": [{"id": 7, "run_id": 45493386510, "run_attempt": 1,
                                                "status": "queued", "conclusion": None}]},
            JOB: {"id": 8, "status": "completed", "conclusion": "success"},
            COMMIT: {"sha": "d" * 40},
            PULL: {"number": 31, "state": "open", "merged": False, "merge_commit_sha": "c" * 40},
        }
        for url, value in mutable.items():
            with self.assertRaises(ValueError, msg=url):
                pins.check_immutable_read(url, body(value))
        with self.assertRaises(ValueError):
            pins.check_immutable_read(API + "actions/runs/45493386510/attempts/2",
                                 body({"id": 45493386510, "run_attempt": 1, "status": "completed",
                                       "conclusion": "success"}))
        self.assertFalse(self.root.exists())

    def test_a_tampered_pinned_body_is_rejected_not_read_live(self):
        self.configure()
        digest = hashlib.sha256(LIVE[COMMIT]).hexdigest()
        (self.root / f"{digest}.json").write_bytes(body({"sha": SHA, "tree": {"sha": "e" * 40}}))
        with patch.object(reuse, "api_request", side_effect=AssertionError("network")), \
                self.assertRaisesRegex(ValueError, "differs from its authority digest"):
            transport.api_json(COMMIT, "token")

    def test_a_malformed_manifest_or_location_fails_closed(self):
        self.configure()
        manifest = json.loads((self.root / pins.PINNED_READS_MANIFEST).read_text())
        manifest["reads"][f"/repos/codex-agent-labs/codex-agent/actions/artifacts/5"] = "f" * 64
        (self.root / pins.PINNED_READS_MANIFEST).write_text(json.dumps(manifest))
        self.authorize_manifest()
        with self.assertRaisesRegex(ValueError, "manifest is malformed"):
            pins.pinned_read(COMMIT)
        patch.object(pins, "_pinned_loaded", None).start()
        patch.dict("os.environ", {pins.PINNED_READS_ENVIRONMENT: "relative/pinned-reads"}).start()
        with self.assertRaisesRegex(ValueError, "exact absolute directory"):
            pins.pinned_read(COMMIT)

    def test_paginated_job_listings_use_the_pinned_pages(self):
        self.configure()
        with patch.object(reuse, "api_request", side_effect=AssertionError("network")):
            self.assertEqual(json.loads(LIVE[JOBS])["jobs"],
                             transport.paginated_items(API + "actions/runs/45493386510/attempts/1/jobs", "jobs", "t"))

    def test_finished_jobs_on_a_page_do_not_prove_the_attempt_is_finished(self):
        self.configure({JOBS: LIVE[JOBS]})
        live = body({"total_count": 2, "jobs": [{"id": 7}, {"id": 8, "status": "in_progress"}]})
        with patch.object(reuse, "api_request", return_value=live) as request:
            self.assertEqual(json.loads(live), transport.api_json(JOBS, "token"))
        request.assert_called_once()

    def test_truncated_job_page_cannot_fabricate_an_end_of_listing(self):
        short = dict(json.loads(LIVE[JOBS]), total_count=2)
        with self.assertRaisesRegex(ValueError, "job page"):
            pins.check_immutable_read(JOBS, body(short))

    def test_current_run_including_relay_always_uses_live_observations(self):
        self.configure(dict(LIVE, **{JOB: body(dict(json.loads(LIVE[JOB]), run_id=45493386510))}))
        with patch.dict("os.environ", {"GITHUB_RUN_ID": "45493386510", "GITHUB_RUN_ATTEMPT": "2"}), \
                patch.object(reuse, "api_request", return_value=b'{"fresh":true}') as live:
            for url in (ATTEMPT, JOBS, JOB):
                self.assertEqual({"fresh": True}, transport.api_json(url, "token"))
            self.assertEqual(3, live.call_count)

    def test_a_completed_attempt_cannot_freeze_a_live_pr_association(self):
        raw = dict(json.loads(LIVE[ATTEMPT]), pull_requests=[{"number": 40}])
        with self.assertRaisesRegex(ValueError, "association"):
            pins.check_immutable_read(ATTEMPT, body(raw))
        raw["pull_requests"] = []
        self.assertEqual(raw, pins.check_immutable_read(ATTEMPT, body(raw)))

    def test_job_without_a_run_cannot_bypass_the_live_run_exception(self):
        for field in ("run_id", "run_attempt"):
            incomplete = json.loads(LIVE[JOB])
            incomplete.pop(field)
            with self.assertRaisesRegex(ValueError, "exact completed job"):
                pins.check_immutable_read(JOB, body(incomplete))

    def test_self_consistent_replacement_of_the_manifest_is_rejected(self):
        self.configure()
        manifest = self.root / "manifest.json"
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        with patch.dict("os.environ", {"CODEX_AGENT_PINNED_READS_SHA256": digest}):
            self.assertEqual(json.loads(LIVE[COMMIT]), transport.pinned_read(COMMIT))
        # Same directory, different approval, even with an in-process read.
        with patch.dict("os.environ", {"CODEX_AGENT_PINNED_READS_SHA256": "0"*64}), \
                self.assertRaisesRegex(ValueError, "manifest differs"):
            transport.pinned_read(COMMIT)
        manifest.write_bytes(body(dict(json.loads(manifest.read_bytes()), reads={})))
        patch.object(pins, "_pinned_loaded", None).start()
        with patch.dict("os.environ", {"CODEX_AGENT_PINNED_READS_SHA256": digest}), \
                self.assertRaisesRegex(ValueError, "manifest differs"):
            transport.pinned_read(COMMIT)

    def test_the_action_exports_only_the_authority_checkout_pins(self):
        action = (ROOT / ".github/actions/restore-reuse-qualification/action.yml").read_text()
        export = action.split("    - name: Serve authority-pinned", 1)[1].split("    - name:", 1)[0]
        self.assertIn("if: steps.native.outputs.supported == 'true' && inputs.artifact-id == ''", export)
        self.assertIn('pinned="$source_root/.reuse/pinned-reads"', action)
        self.assertIn('source_root=$(cd "$GITHUB_ACTION_PATH/../../.." && pwd -P)', action)
        self.assertEqual(1, action.count("CODEX_AGENT_PINNED_READS="))
        self.assertIn('resolve.contents(".reuse/pinned-reads/manifest.json", revision', action)
        self.assertIn('CODEX_AGENT_PINNED_READS_SHA256=', action)


if __name__ == "__main__":
    unittest.main()
