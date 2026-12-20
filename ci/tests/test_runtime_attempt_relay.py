"""GitHub projects retained successes into a new attempt under a fresh job id."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from ci.tests import test_runtime_adapter_collection as collection
from ci.tests import test_runtime_resume_capture as resume
from ci.tests import test_runtime_aggregate_upload as aggregate
from ci.tests import test_runtime_supervisor_capture as supervisor

pr = collection.adapter
fixture = collection.fixture
PIN = collection.PIN


def _require_stable_verifier():
    from products.verified_evidence import _source_identity
    isolated = subprocess.check_output(
        [sys.executable, "-I", "-S", "-B", "-c",
         "import sys; sys.path.insert(0,sys.argv[1]); "
         "from products.verified_evidence import _source_identity; print(_source_identity(portable=True))",
         str(Path(pr.__file__).resolve().parent)], text=True, timeout=60).strip()
    if isolated != _source_identity(portable=True):
        raise AssertionError("Loaded relay verifier differs from its isolated source")


def setUpModule():
    _require_stable_verifier()


def tearDownModule():
    _require_stable_verifier()


class RelayTest(unittest.TestCase):
    def test_presence_in_every_wave_is_only_a_hint(self):
        f = resume.RuntimeResumeCaptureTest()
        f.setUp()
        self.addCleanup(f.doCleanups)
        with patch.object(pr, "_validate_plan", return_value=json.loads(f.plan_path.read_bytes())), \
                patch.object(pr, "_consumer", return_value={"producer": f.producer}), \
                patch.object(pr, "paginated_items") as listed:
            for wave in range(1, 6):
                phases = ([pr.PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate")]
                          if wave == 5 else [i for i in pr.PHASE_INSTANCE_IDS if pr._runtime_worker_instance(i)])
                def check():
                    pr.preflight_worker_uploads(f.plan_path, product="runtime", wave=wave,
                        trusted_workflow_sha=f.pin, token="fixture", repository_root=f.root, environ=f.environment)
                for attempt in (2, 3, 4):
                    listed.return_value = [{"name": pr._worker_artifact_prefix("runtime", i) +
                        "a"*64 + "-" + f.producer["tree"] + f"-attempt-{attempt}"} for i in phases]
                    if attempt > 3:
                        with self.assertRaisesRegex(ValueError, "No eligible"):
                            check()
                    else:
                        check()

    def test_aggregate_to_sdk_inputs_authenticates_the_actual_signer(self):
        for fault in ("failure", "rerun", "duplicate", "changed window", "late update", "workflow", None):
            with self.subTest(fault=fault):
                f = aggregate.RuntimeAggregateUploadTest()
                f.setUp()
                self.addCleanup(f.doCleanups)
                f.run["run_started_at"] = "2026-09-11T09:00:00Z"
                f.jobs[0]["run_attempt"] = 2
                projected = dict(f.jobs[0], id=881, run_attempt=3)
                current = dict(f.run, run_attempt=3, run_started_at="2026-09-11T11:00:00Z")
                if fault == "failure":
                    projected["conclusion"] = "failure"
                if fault == "rerun":
                    current["run_started_at"] = "2026-09-11T09:30:00Z"
                if fault == "changed window":
                    projected["started_at"] = "2026-09-11T10:01:00Z"
                if fault == "late update":
                    f.artifact["updated_at"] = "2026-09-11T10:31:00Z"
                if fault == "workflow":
                    f.run["referenced_workflows"] = []
                base = f.api
                def api(url, token):
                    if url.endswith("/runs/71/attempts/3"):
                        return json.dumps(current).encode()
                    if "/runs/71/attempts/3/jobs?" in url:
                        return json.dumps({"jobs": [projected]}).encode()
                    if "/runs/71/artifacts?" in url:
                        items = [f.artifact]
                        if fault == "duplicate":
                            items.append(dict(f.artifact, id=702))
                        return json.dumps({"artifacts": items}).encode()
                    return base(url, token)
                f.api = api
                opts = dict(environ={"GITHUB_RUN_ID": "71", "GITHUB_RUN_ATTEMPT": "3"})
                if fault:
                    with self.assertRaises(ValueError):
                        f.call(**opts)
                    self.assertFalse(f.output.exists())
                else:
                    result = f.call(**opts)
                    self.assertEqual(f.producer, result["captureProducer"])
                    self.assertEqual(f.jobs, result["observed"][0]["jobs"])
                    self.assertEqual(f.raw, (f.output / "transport.zip").read_bytes())

    def test_supervisor_unsuffixed_name_uses_projection_and_original_window(self):
        f = supervisor.RuntimeSupervisorCaptureTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        f.run["run_started_at"] = "2026-01-01T10:00:00Z"
        f.job.update(started_at="2026-01-01T10:00:00Z", completed_at="2026-01-01T10:10:00Z", run_attempt=3)
        f.artifact["created_at"] = "2026-01-01T10:06:00Z"
        current = dict(f.run, run_started_at="2026-01-01T11:00:00Z", run_attempt=4)
        later = dict(f.job, id=911, run_attempt=4)
        def query(url, token):
            if url in f.association:
                return f.association[url]
            if "/artifacts/" in url:
                return f.artifact
            if "/commits/" in url:
                return f.commit
            return current if url.endswith("/4") else f.run
        copies = [f.artifact]
        def listing(url, field, token):
            if field == "artifacts":
                return copies
            return [later if "/attempts/4/" in url else f.job]
        def collect():
            return pr.capture_runtime_supervisor_upload(f.plan_path, f.root / "build/supervisor-replay",
                artifact_id=101, artifact_sha256=f.artifact["digest"], expected_build_key=f.key,
                trusted_workflow_sha=f.pin, repository_root=f.root, token="fixture",
                environ={**f.environment, "GITHUB_RUN_ATTEMPT": "4"})
        with patch.object(pr, "api_json", side_effect=query), patch.object(pr, "paginated_items", side_effect=listing), \
                patch.object(pr, "download_artifact", return_value=f.raw):
            copies.append(dict(f.artifact, id=102))
            with self.assertRaises(ValueError):
                collect()
            copies[1]["created_at"] = "2025-12-31T10:05:00Z"
            later["conclusion"] = "failure"
            with self.assertRaises(ValueError):
                collect()
            later["conclusion"] = "success"
            self.assertEqual(f.producer, collect()["captureProducer"])


@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required")
class CollectedRelayTest(unittest.TestCase):
    setUpClass = classmethod(collection.RuntimeAdapterCollectionTest.setUpClass.__func__)
    control_seams = classmethod(collection.RuntimeAdapterCollectionTest.control_seams.__func__)
    setUp = collection.RuntimeAdapterCollectionTest.setUp
    tearDown = collection.RuntimeAdapterCollectionTest.tearDown
    names = collection.RuntimeAdapterCollectionTest.names
    resume = collection.RuntimeAdapterCollectionTest.resume
    binary_shard = collection.RuntimeAdapterCollectionTest.binary_shard
    official_api = collection.RuntimeAdapterCollectionTest.official_api
    collect = collection.RuntimeAdapterCollectionTest.collect

    def test_mixed_runtime_advance_requires_fresh_collection(self):
        resumed = self.resume()
        shard, descriptor = self.binary_shard(resumed, "original-jvm")
        original = self.producer["runAttempt"]
        now = original + 1
        self.environment = dict(self.environment, GITHUB_RUN_ATTEMPT=str(now), GITHUB_TOKEN="synthetic-token")
        ready = {i: collection.load_canonical_json(resumed /
            f"phase-plans/runtime-{i.component}-binary-{i.target}.json") for i in (fixture.JVM, fixture.NODE)}
        files = {"shard/" + p.relative_to(shard).as_posix(): p.read_bytes() for p in shard.rglob("*") if p.is_file()}
        raw = collection.archive(files)
        with self.official_api(ready, {fixture.JVM: raw}) as (query, listing, downloaded), self.control_seams():
            api, pages = query.side_effect, listing.side_effect
            def observe(url, token):
                if url.endswith(f"/attempts/{now}"):
                    return dict(api(url.rsplit("/", 1)[0]+f"/{original}", token),
                                run_attempt=now, run_started_at="2026-09-08T11:00:00Z")
                return api(url, token)
            def list_items(url, field, token):
                if field == "artifacts":
                    values = pages(url, field, token)
                    if fault == "duplicate":
                        values.append(dict(values[0], id=2000))
                    return values
                if f"/attempts/{now}/" not in url:
                    return pages(url, field, token)
                jobs = pages(url.replace(f"/{now}/jobs", f"/{original}/jobs"), field, token)
                jobs = [dict(j, run_attempt=now, id=j["id"] + 20) for j in jobs]
                for j in jobs:
                    if "node-js" in j["name"] or ("jvm" in j["name"] and fault == "later"):
                        j.update(started_at="2026-09-08T11:01:00Z", completed_at="2026-09-08T11:15:00Z")
                    if "jvm" in j["name"] and fault == "failed":
                        j["conclusion"] = "failure"
                return jobs
            query.side_effect = observe
            listing.side_effect = list_items
            def advance(path):
                return pr.advance_products(self.plan_path, resumed, None, [path], self.scratch/"next",
                    self.scratch/"github-output", repository_root=self.repository, environ=self.environment,
                    runtime_workers_only=True, sdk_original_workflow_sha=PIN, failed_instances=(fixture.NODE,))
            for fault in ("failed", "later", "duplicate", None):
                dest = self.scratch / f"collected-{fault}"
                with pr.verification_session():
                    report = self.collect(resumed, dest)
                    rows = {pr._identity(row): row for row in report["rows"]}
                    self.assertEqual("failure", rows[fixture.NODE]["result"])
                    jvm = rows[fixture.JVM]
                    if fault:
                        self.assertEqual("failure", jvm["result"])
                        downloaded.assert_not_called()
                        continue
                    self.assertEqual("success", jvm["result"], jvm["reason"])
                    collected = dest / jvm["shardDirectory"]
                    self.assertEqual(descriptor["receiptBytes"], (collected/"phase-receipt.json").read_bytes())
                    with self.assertRaisesRegex(ValueError, "fresh authenticated"):
                        advance(shard)
                    result = advance(collected)
                    phases = {pr._identity(p): p for p in result["phases"]}
                    self.assertEqual(descriptor["receiptSha256"], phases[fixture.JVM]["receiptSha256"])
                    self.assertEqual("build", phases[fixture.NODE]["state"])
