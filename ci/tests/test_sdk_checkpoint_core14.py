"""Wave 14 issuer and all five consumers. Git, API and signature boundaries are fixtures."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from copy import deepcopy
import unittest
from unittest.mock import patch
import zipfile

import completed_sdk_reuse as c
import product_reuse as p
import reuse_qualification as native
from products.inventory import canonical_json_bytes as canon, sha256_bytes as digest
from ci.tests import test_sdk_checkpoint_consumer as base, test_sdk_checkpoint_issuer as issuance

ROOT = Path(__file__).resolve().parents[2]
CORE = "product-validation / sdk-core-metadata-wave / "
C14 = CORE + "sdk-collect-14"
SIGNER = CORE + "sdk-checkpoint-14 / completed-sdk-checkpoint"
RESULT = CORE + "sdk-core-metadata-result"
METADATA = ".github/workflows/sdk-core-metadata-validation.yml"
PARENT = ".github/workflows/product-validation.yml"
PHASES = {
    "sdk-android-binary": "binary",
    "sdk-collect-15": "binary",
    "sdk-android-package": "package",
    "sdk-collect-16": "package",
    "sdk-collect-17": "validation",
}
KEY = "sha256:0b0c9cbe3f546d9bbfa27810fb008091784f23a22e03d25910396a17d31a9102"


class Core14Test(unittest.TestCase):
    def make(self, kind):
        t = kind()
        t.setUp()
        self.addCleanup(t.doCleanups)
        return t

    def add_coverage(self, t):
        from products.restore import object_relative_path
        from sdk_campaign_original_locator import fresh_sdk_worker_route

        f = t.f
        proof = f.envelope["completion"]
        controls = proof["controls"]
        from products.receipt import compute_build_key
        from products.registry import PHASE_INSTANCE_IDS

        # The 94 preceding phase locators need no product bodies. Give the
        # issuer a fresh receipt for every Core role and a single ready binary.
        req = deepcopy(controls["runtime-state/reuse-wave-request.json"])
        req.update(repositoryRevision=f.producer["commit"], availableObjects=[], phaseAuthorities=[])
        plan = dict(phases=[], matrices=dict(contract=[], runtime=[], sdk=[]))
        receipts = []
        for ident in sorted(PHASE_INSTANCE_IDS):
            fields = p._identity_record(ident)
            if ident.component == "sdk-android":
                if ident.phase == "binary":
                    plan["phases"].append(dict(fields, state="build", buildKey=KEY))
                continue
            receipt = dict(t.issued.receipt, **fields, producer=f.producer)
            build = compute_build_key(**{key: receipt[key] for key in (*c.IDENTITY, "inputs")})
            receipt["buildKey"] = build
            row = dict(
                fields,
                buildKey=build,
                receiptSha256=digest(canon(receipt)),
                objectSha256=digest(build.encode()),
            )
            req["availableObjects"].append(
                dict(row, objectPath=object_relative_path(build, row["receiptSha256"]))
            )
            plan["phases"].append(dict(row, state="retained"))
            req["phaseAuthorities"].append(
                dict(
                    fields,
                    **{
                        key: receipt["inputs"][key]
                        for key in ("toolchainProfileDigest", "flagsDigest", "outputSchemaVersion")
                    },
                )
            )
            if ident.component == "sdk-core":
                receipts.append(receipt)
        available = c._records(req["availableObjects"], "fixture")
        phases = c._records(plan["phases"], "fixture")
        controls.clear()
        controls.update(
            {
                c.SOURCE_PLAN: f.spec["sourcePlan"],
                "runtime-state/producer.json": f.producer,
                "runtime-state/reuse-wave-request.json": req,
                "runtime-state/reuse-wave-result.json": plan,
            }
        )
        f.spec.update(
            completedPhases=[],
            originals=[],
            receiptObjects=[],
            sourcePredecessors=[
                {k: row[k] for k in c.IDENTITY + c.OBJECT}
                for ident, row in available.items()
                if ident.component != "sdk-core"
            ],
        )
        proof.update(originals=[], members=[])
        self.assertEqual(len(available), 108)
        self.assertEqual(len(f.spec["sourcePredecessors"]), 94)
        for route in c.CHECKPOINT_ROUTES.values():
            if route.wave in (11, 12, 13):
                f.run["referenced_workflows"].append(
                    dict(
                        path=native.REPOSITORY
                        + "/"
                        + route.workflow_path
                        + "@"
                        + f.policy["collectorWorkflowSha"],
                        sha=f.policy["collectorWorkflowSha"],
                    )
                )
        for idx, r in enumerate(
            sorted((row for row in receipts if row["component"] == "sdk-core"), key=c._identity), 10000
        ):
            ident = c._identity(r)
            r["producer"] = f.producer
            path = "runtime-state/collector-receipts/" + str(idx) + ".json"
            controls[path] = r
            receipt_sha = digest(canon(r))
            obj = object_relative_path(r["buildKey"], receipt_sha)
            available[ident].update(receiptSha256=receipt_sha, objectPath=obj)
            phases[ident]["receiptSha256"] = receipt_sha
            phase = {k: available[ident][k] for k in c.IDENTITY + c.OBJECT}
            f.spec["completedPhases"].append(dict(phase, receiptPath=path))
            label, name = fresh_sdk_worker_route(ident, r)
            if r["phase"] != "validation":
                label += " (" + r["buildKey"] + ", ..."
            original = dict(t.issued.job, name=label, id=idx)
            f.jobs.append(original)
            artifact = f.artifact(idx, name, digest(name.encode()), 18000, "10:05:00")
            f.artifacts[idx] = artifact
            f.spec["originals"].append(
                dict(
                    p._identity_record(ident),
                    artifactId=idx,
                    artifactSha256=artifact["digest"],
                    jobId=idx,
                    workflowSha=f.source["workflowSha"],
                )
            )
            proof["members"].append(
                dict(relativePath="shard/" + obj, bytes=10000, sha256=phase["objectSha256"])
            )
            proof["originals"].append(
                p._runtime_original_locator(artifact, f.source["workflowSha"], ident, original)
            )
        f.spec["controls"] = []
        for path, val in sorted(controls.items()):
            raw = val.encode() if path == c.SOURCE_PLAN else canon(val)
            f.spec["controls"].append(dict(relativePath=path, bytes=len(raw), sha256=digest(raw)))
        self.assertEqual(len(f.spec["completedPhases"]), 14)

    def fixture(self, job):
        t = self.make(base.SdkCheckpointConsumerTest)
        f = t.f
        f.policy["collectors"] = sorted(set(f.policy["collectors"]) | {C14})
        f.source["jobName"] = f.collector["name"] = C14
        f.issuer["name"] = SIGNER
        f.envelope["sourceCheckpoint"]["source"] = f.source
        f.artifacts[f.source["artifactId"]][
            "name"
        ] = f"codex-agent-sdk-wave-14-state-{f.producer['tree']}-attempt-{f.producer['runAttempt']}"
        f.artifacts[992]["name"] = c.collector_control_artifact_name(f.source)
        proof = f.envelope["completion"]
        proof["source"] = p._runtime_original_locator(
            f.artifacts[f.source["artifactId"]],
            f.source["workflowSha"],
            c.PhaseInstanceId("sdk", "javascript", "metadata", "node"),
            f.collector,
        )
        self.add_coverage(t)
        proof["specSha256"] = digest(canon(f.spec))
        f.envelope["ownerPolicySha256"] = digest(canon(f.policy))
        stage = PHASES[job]
        current = "product-validation / sdk-android-" + stage + "-result / " + job
        if not job.startswith("sdk-collect"):
            current += "-android"
        if job == "sdk-android-binary":
            current += " (" + KEY + ", ..."
        t.current.update(name=current, started_at="2026-10-24T10:42:00Z")
        t.result = dict(
            f.issuer,
            id=995,
            name=RESULT,
            started_at="2026-10-24T10:40:05Z",
            completed_at="2026-10-24T10:40:20Z",
        )
        f.jobs.append(t.result)
        t.child = (
            ".github/workflows/sdk-android-"
            + stage
            + ("" if stage == "validation" else "-validation")
            + ".yml"
        )
        t.wiring = {path: (ROOT / path).read_bytes() for path in (PARENT, METADATA, t.child)}
        for path in (METADATA, t.child):
            f.run["referenced_workflows"].append(
                dict(
                    path=native.REPOSITORY + "/" + path + "@" + f.policy["collectorWorkflowSha"],
                    sha=f.policy["collectorWorkflowSha"],
                )
            )
        t.job = job
        self.sign(t)
        return t

    def sign(self, t):
        f = t.f
        f.identity = c.checkpoint_archive_identity(
            f.policy,
            f.source,
            **{
                k: v
                for k, v in native._native_pin_arguments(f.selector).items()
                if k in ("signer_commit", "source_commit", "run_id", "run_attempt")
            },
        )
        self.assertEqual(SIGNER, f.identity["jobName"])
        f.upload()
        t.output.update(source=f.source, native=f.selector, subjectSha256=digest(f.subject))

    @contextmanager
    def open(self, t):
        f = t.f
        f.number += 1
        with t.boundaries(), patch(
            "products.inventory.git_regular_blob_bytes",
            side_effect=lambda root, revision, path, **kw: t.wiring[path],
        ), c.checkpoint_consumer(
            f.policy,
            t.output,
            f.root / str(f.number),
            root=f.root,
            consumer=t.consumer,
            job=t.job,
            token="synthetic",
        ) as witness:
            yield witness

    def use(self, t):
        with self.open(t) as witness:
            cap = t.capability(witness)
            cap.check_consumer(t.consumer)
            p._require_core14_state(
                t.f.envelope["completion"]["controls"]["runtime-state/reuse-wave-result.json"],
                dict(GITHUB_JOB=t.job, CODEX_AGENT_SDK_CHECKPOINT=canon(t.output).decode().strip()),
                cap,
            )
            self.assertEqual(t.f.downloads, [990])
            self.assertEqual(1, len(t.f.verified))
        with self.assertRaisesRegex(ValueError, "closed"):
            cap.completed_phases()

    def test_controls_survive_preissuance_signer_outage(self):
        # A long full replay can exhaust a worker budget. Preserve a new
        # qualification route from collect-14, even if the signer is offline.
        text = (ROOT / METADATA).read_text()
        collect, after = text.split("\n  sdk-collect-14:\n", 1)[1].split("\n  sdk-checkpoint-14:\n", 1)
        signer, result = after.split("\n  sdk-core-metadata-result:\n", 1)
        self.assertIn("checkpoint-controls: ${{ (inputs.sdkCheckpoints || startsWith(github.head_ref, 'phase95/6-products')) && 'true' || 'false' }}", collect)
        self.assertIn("inputs.sdkCheckpoints && vars.SDK_CHECKPOINT_14_UNAVAILABLE != 'true'", signer)
        self.assertIn("inputs.sdkCheckpoints && vars.SDK_CHECKPOINT_14_UNAVAILABLE != 'true'", result)
        self.assertIn("needs.sdk-checkpoint-14.result == 'success'", result)

    def test_consumers(self):
        for job in PHASES:
            with self.subTest(job=job):
                self.use(self.fixture(job))

    def test_require_complete_core(self):
        t = self.fixture("sdk-collect-16")
        signed = t.f.spec["completedPhases"]
        controls = t.f.envelope["completion"]["controls"]
        for index in range(len(signed)):
            with self.subTest(phase=index):
                removed = signed.pop(index)
                with self.assertRaisesRegex(ValueError, "full Core closure"):
                    c._require_core14_coverage({"envelope": t.f.envelope})
                signed.insert(index, removed)
        control = next(
            row
            for row in controls["runtime-state/reuse-wave-request.json"]["availableObjects"]
            if row["component"] == "sdk-core"
        )
        control["objectSha256"] = digest(b"wrong")
        self.sign(t)
        with self.assertRaisesRegex(ValueError, "full Core closure"), self.open(t):
            self.fail("accepted altered input")
        t.output = {
            "kind": "existing-sdk-completion",
            "native": t.f.policy["bootstrap"],
            "subjectSha256": t.f.policy["bootstrapProofSha256"],
        }
        with self.assertRaisesRegex(ValueError, "live signed checkpoint"), self.open(t):
            self.fail("no-op bootstrap on the C14 fast path")

    def test_issue_all_fourteen(self):
        from products.receipt import write_output_manifest
        from products.restore import PHASE_PLAN_KEYS, finalize_phase_object
        from types import SimpleNamespace
        import io

        t = self.fixture("sdk-collect-16")
        f = t.f
        runner = t.issued
        old = runner.fixture
        old.source.update(f.source)
        old.previous["extension"]["spec"].update(completedPhases=[], originals=[])
        old.previous["extension"]["proof"].update(members=[], originals=[])
        runner.policy.update(
            collectors=f.policy["collectors"],
            bootstrapProofSha256=digest(canon(old.previous["extension"]["proof"])),
        )
        controls = f.envelope["completion"]["controls"]
        req = controls["runtime-state/reuse-wave-request.json"]
        res = controls["runtime-state/reuse-wave-result.json"]
        old.base["expectedResult"]["phases"] = [
            r for r in res["phases"] if r["state"] in ("retained", "reused") and r["component"] != "sdk-core"
        ]
        old.base["request"]["phaseAuthorities"] = [
            r for r in req["phaseAuthorities"] if r["component"] != "sdk-core"
        ]
        self.assertEqual(len(old.base["expectedResult"]["phases"]), 94)
        blobs = {}
        for i, row in enumerate(f.spec["completedPhases"], 10000):
            receipt = controls[row["receiptPath"]]
            stage = runner.root / ("stage" + str(i))
            (stage / "outputs").mkdir(parents=True)
            (stage / "outputs/value").write_bytes(
                canon({"target": receipt["target"], "phase": receipt["phase"]})
            )
            write_output_manifest(
                stage,
                "sdk",
                "sdk-core",
                receipt["phase"],
                receipt["target"],
                receipt["productVersion"],
                {"evidence": "outputs"},
            )
            shard = runner.root / ("shard" + str(i))
            obj = finalize_phase_object(
                stage_root=stage,
                phase_plan={k: receipt[k] for k in PHASE_PLAN_KEYS},
                producer=f.producer,
                product_version=receipt["productVersion"],
                trust_domain="development",
                destination=shard,
            )
            self.assertEqual(obj["buildKey"], receipt["buildKey"])
            controls[row["receiptPath"]] = obj["receipt"]
            for record in [*req["availableObjects"], *res["phases"]]:
                if c._identity(record) == c._identity(row):
                    record.update({k: obj[k] for k in (*c.OBJECT, "objectPath")})
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.write(shard / obj["objectPath"], "shard/" + obj["objectPath"])
            blobs[i] = stream.getvalue()
            f.artifacts[i].update(size_in_bytes=len(blobs[i]), digest=digest(blobs[i]))
        inventory = []
        for path, val in sorted(controls.items()):
            raw = val.encode() if path == c.SOURCE_PLAN else canon(val)
            inventory.append(dict(relativePath=path, bytes=len(raw), sha256=digest(raw)))
        refs = dict(
            schemaVersion=1,
            base=dict(artifactId=1, artifactSha256=digest(b"base"), stateWave=0),
            inventory=inventory,
            references=[dict(inventory[0], sourcePath=inventory[0]["relativePath"])],
        )
        old.source["referenceControlSha256"] = digest(canon(refs))
        runner.collected.update(source=old.source, controls=controls, references=refs)
        runner.run = f.run
        original = runner.api

        def api(url, token):
            if "/actions/artifacts/" in url:
                return f.artifacts[int(url.rsplit("/", 1)[1])]
            return original(url, token)

        def listing(url, key, token):
            if key == "jobs":
                return f.jobs
            if key == "artifacts":
                return [f.artifacts[i] for i in blobs]
            raise AssertionError((url, key))

        @contextmanager
        def member(artifact, token, **kw):
            runner.member_reads.append(artifact["id"])
            data = blobs[artifact["id"]]
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                yield archive, SimpleNamespace(transferred=len(data))

        runner.api, runner.listing, runner.member = api, listing, member
        runner.member_reads.clear()
        report, work = runner.issue()
        envelope = json.loads((work / "completion.json").read_bytes())
        c._require_core14_coverage(dict(envelope=envelope))
        self.assertEqual(runner.member_reads, sorted(blobs))
        self.assertEqual(report["checkpointPreparation"]["retainedPhases"], 108)
        self.assertEqual(report["checkpointPreparation"]["newSdkObjectsRequiringQualification"], 14)

        # Retry the protected issuer against the exact successful collector,
        # projected by GitHub under a new ID with the original job times.
        k = runner.producer["runAttempt"]
        runner.run.update(run_started_at="2026-10-24T09:50:00Z", status="completed", conclusion="failure")
        f.collector["run_attempt"] = k

        def retry_api(url, token):
            if url.endswith(f"/attempts/{k+1}"):
                return dict(runner.run, run_attempt=k+1, status="in_progress", conclusion=None,
                            run_started_at="2026-10-24T10:42:00Z")
            return api(url, token)

        def retry_listing(url, key, token):
            if key == "jobs" and f"/attempts/{k+1}/jobs" in url:
                return [dict(f.collector, run_attempt=k+1, id=5001)]
            return listing(url, key, token)

        runner.api, runner.listing = retry_api, retry_listing
        runner.member_reads.clear()
        report, work = runner.issue(issuer_attempt=k + 1)
        result = json.loads((work / "completion.json").read_bytes())
        self.assertEqual(result["sourceCheckpoint"]["issuerAttempt"], k + 1)
        self.assertEqual(result["sourceCheckpoint"]["source"], old.source)
        self.assertEqual(result["completion"], envelope["completion"])
        self.assertEqual(runner.member_reads, sorted(blobs))
        self.assertEqual(
            report["checkpointArtifactName"],
            f"sdk-completed-checkpoint-14-{runner.producer['runId']}-{k+1}-state-{old.source['artifactId']}",
        )

    def test_issuer_refuses_otherwise_valid_extension_without_core(self):
        # The generic fixture has a genuine SDK package but no Core tuple.
        t = self.make(issuance.SdkCheckpointIssuerTest)
        t.fixture.source["jobName"] = C14
        t.policy["collectors"] = [C14]
        with self.assertRaisesRegex(ValueError, "full Core closure"):
            t.issue()
        self.assertFalse((t.root / str(t.number) / "completion.json").exists())

    def test_explicit_historical_selector_cannot_reuse_core14(self):
        # Even with the original owner independently approved, an explicit
        # locator must not bypass the wave filter in automatic discovery.
        h = self.make(base.HistoricalCheckpointConsumerTest)
        t = self.fixture("sdk-collect-16")
        h.fixture, h.f = t, t.f
        original = {"sha256": digest(canon(t.f.policy)), "policy": deepcopy(t.f.policy)}
        h.history["historicalPolicies"] = [original]
        h.selection = {"ownerPolicySha256": original["sha256"], "checkpoint": t.output}
        h.bind_current()
        with self.assertRaisesRegex(ValueError, "direct same-run"), h.open():
            self.fail("Core14 escaped its authorized Android consumers")

    def test_discovery_ignores_core14_and_retains_android17(self):
        h = self.make(base.AndroidCheckpointConsumerTest).historical(17)
        f = h.f
        current = {
            key: {field: row[field] for field in c.IDENTITY + c.OBJECT}
            for key, row in c._records(f.spec["completedPhases"], "fixture phases").items()
        }
        baseline = dict(list(current.items())[:1])
        reads = []

        def download(artifact, token, path, *args):
            reads.append(artifact["id"])
            Path(path).write_bytes(f.raw)
            return artifact, path

        skipped = self.fixture("sdk-collect-16").f.artifacts[990]
        self.assertIn("checkpoint-14-", skipped["name"])
        artifacts = [dict(skipped, id=1002), f.artifacts[990]]
        with h.boundaries(), patch(
            "products.inventory.git_regular_blob_bytes", return_value=canon(f.spec)
        ), patch.object(c, "_current_checkpoint_baseline", side_effect=[baseline, current]), patch.object(
            p, "_download_contract_ci_upload_bytes", side_effect=download
        ):
            selector, raw = c.discover_historical_checkpoint(
                h.history, h.policy, root=f.root, consumer=h.consumer, token="synthetic",
                _artifact_listing=lambda api, token: artifacts,
            )
        self.assertEqual((h.selection, f.raw, [990]), (selector, raw, reads))

    def test_negative_edges(self):
        for fault in (
            "key",
            "missing-edge",
            "env",
            "stale",
            "window",
            "producer",
            "sibling",
            "issuer",
            "subject",
        ):
            with self.subTest(fault=fault):
                t = self.fixture("sdk-android-binary")
                if fault == "key":
                    t.current["name"] = t.current["name"].replace(KEY, KEY.replace("4", "5"))
                elif fault == "missing-edge":
                    t.wiring[METADATA] = t.wiring[METADATA].replace(
                        b"needs: [sdk-collect-14]", b"needs: [different]"
                    )
                elif fault == "env":
                    t.wiring[t.child] = t.wiring[t.child].replace(
                        b"CODEX_AGENT_SDK_CHECKPOINT:", b"BROKEN_CHECKPOINT:"
                    )
                elif fault == "stale":
                    t.result["conclusion"] = "failure"
                elif fault == "window":
                    t.result["completed_at"] = "2026-10-24T10:43:00Z"
                elif fault == "producer":
                    t.f.run["referenced_workflows"][-1]["sha"] = "8" * 40
                elif fault == "sibling":
                    t.f.jobs.append(dict(t.current, id=2001))
                elif fault == "issuer":
                    t.f.issuer["conclusion"] = "failure"
                elif fault == "subject":
                    t.output["subjectSha256"] = digest(b"wrong")
                with self.assertRaises(ValueError), self.open(t):
                    self.fail(fault)

    def relay(self, job, reissue=False, signed=True, changed=False):
        t = self.fixture(job)
        f = t.f
        current = dict(f.producer, runAttempt=f.producer["runAttempt"] + 1)
        k = current["runAttempt"]
        t.consumer = dict(kind="ci", producer=current)
        f.jobs.remove(t.current)
        for row in f.jobs:
            row["run_attempt"] = k - 1
        f.run.update(status="completed", conclusion="failure", run_started_at="2026-10-24T09:00:00Z")
        run = dict(
            f.run, run_attempt=k, status="in_progress", conclusion=None, run_started_at="2026-10-24T10:40:30Z"
        )
        projected = [dict(row, id=100000 + row["id"], run_attempt=k) for row in f.jobs]
        if changed:
            projected[0]["conclusion"] = "failure"
        projected.append(dict(t.current, run_attempt=k))
        if reissue:
            f.jobs.remove(t.result)
            f.issuer.update(
                conclusion="failure", completed_at="2026-10-24T10:30:25Z", started_at="2026-10-24T10:30:01Z"
            )
            run["run_started_at"] = "2026-10-24T10:30:30Z"
            f.selector["runAttempt"] = k
            if signed:
                f.envelope["sourceCheckpoint"]["issuerAttempt"] = k
            self.sign(t)
        before = f.api

        def api(url, token):
            if url.endswith(f"/attempts/{k}"):
                return json.dumps(run).encode()
            if f"/attempts/{k}/jobs?" in url:
                return json.dumps({"jobs": projected}).encode()
            return before(url, token)

        f.api = api
        with patch.dict(
            os.environ,
            GITHUB_RUN_ID=str(current["runId"]),
            GITHUB_RUN_ATTEMPT=str(k),
            GITHUB_EVENT_NAME="pull_request",
            GITHUB_REF="refs/pull/31/merge",
            GITHUB_SHA=current["commit"],
            GITHUB_REPOSITORY=native.REPOSITORY,
        ):
            self.use(t)

    def test_relay(self):
        for job in PHASES:
            for reissue in (True, False):
                with self.subTest(job=job, reissue=reissue):
                    self.relay(job, reissue)

    def test_issuer_attempt_and_origin_required(self):
        for failure in (dict(reissue=True, signed=False), dict(changed=True)):
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                self.relay("sdk-android-binary", **failure)

    def test_enforce_before_projection(self):

        for job in PHASES:
            t = self.fixture(job)
            env = dict(CODEX_AGENT_SDK_CHECKPOINT="signed", GITHUB_JOB=job)
            control = t.f.envelope["completion"]["controls"]["runtime-state/reuse-wave-result.json"]
            with self.open(t) as witness:
                cap = t.capability(witness)
                p._require_core14_state(control, env, cap)
                with self.assertRaises(ValueError):
                    p._require_core14_state(control, env, None)
                for k, r in enumerate(control["phases"]):
                    if r["component"] != "sdk-core":
                        continue
                    for field in c.OBJECT:
                        with self.subTest(role=job, field=field, phase=k):
                            rows = list(control["phases"])
                            rows[k] = dict(r, **{field: digest(b"changed")})
                            with self.assertRaisesRegex(ValueError, "exact proved identity"):
                                p._require_core14_state(dict(control, phases=rows), env, cap)
                    rows.pop(k)
                    with self.assertRaisesRegex(ValueError, "authenticated Core14"):
                        p._require_core14_state(dict(control, phases=rows), env, cap)
            with self.assertRaisesRegex(ValueError, "closed"):
                p._require_core14_state(control, env, cap)
            p._require_core14_state(control, dict(env, CODEX_AGENT_SDK_CHECKPOINT=""), None)
