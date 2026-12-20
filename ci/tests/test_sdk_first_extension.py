"""Exercise fresh collected roots, first extension, auto discovery and C14 in one fixture.

Git, GitHub, signatures and platform products are synthetic. Exercise real first
extension and checkpoint preparation, receipt and original body verification.
"""
from contextlib import contextmanager
from copy import deepcopy
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from ci.tests import test_requalified_frozen_reuse as roots, test_completed_sdk_reuse as incremental
from ci.tests.sdk_first_discovery import check_discovery
import completed_sdk_reuse as c
import product_reuse as p
import reuse_qualification as native
from products.inventory import canonical_json_bytes as canon, sha256_bytes as digest, write_canonical_json
from products.receipt import compute_build_key, write_output_manifest
from products.registry import PHASE_INSTANCE_IDS
from products.restore import PHASE_PLAN_KEYS, finalize_phase_object
from sdk_campaign_original_locator import fresh_sdk_worker_route

REQUEST = "runtime-state/reuse-wave-request.json"
RESULT = "runtime-state/reuse-wave-result.json"
TOKEN = "fixture"


class FirstExtensionTest(unittest.TestCase):
    def setUp(self):
        f = self.f = roots.CollectedRootTest()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.request = deepcopy(f.controls[REQUEST])
        self.rows = deepcopy(f.controls[RESULT]["phases"])
        self.receipts = [f.original["receipt"]]
        self.reads = []
        self.contract = incremental.ordinary_spec()["contractFiles"]
        raw = f.zipped({item["relativePath"]: b"{}" for item in self.contract})
        pin = f.upload("codex-agent-contract-release-controls-" + f.producer["tree"], raw,
            "product-validation / contract-validation / contract-attestation")
        self.contract_source = dict(pin, jobId=pin["artifactId"], artifactBytes=len(raw),
            producer=f.producer, workflowSha=f.workflow)

    def qualify(self, source, selector):
        # The producer has stopped. Re-read the two selectors before issuing either parent.
        f = self.f
        self.assertEqual("failure", f.api("/actions/runs/7/", TOKEN)["conclusion"])
        for pin in (source, selector):
            self.assertEqual(pin["artifactSha256"], digest(f.bodies[pin["artifactId"]]))
        frozen, self.parent_pin, self.parent_digest = f.native_proofs()
        self.runtime_pin = frozen
        cap, _ = native.fetch_completed_frozen(f.root/"native", consumer_commit=f.consumer,
            verifier_policy_sha256=roots.fixtures.POLICY, repository_root=f.root, revision=f.consumer,
            sdk_completion=self.parent_pin, requalification_baseline=f.signer, token=TOKEN,
            **native._native_pin_arguments(frozen))
        self.assertEqual(len(cap.completed_phases()), 51)
        self.parent = dict(proof=json.loads((f.root/"sdk/completion.json").read_bytes()),
                           original=f.original, spec=f.spec)

        def api(url, token):
            if "/actions/runs/11/" in url:
                run = f.api(url.replace("/runs/11/", "/runs/7/"), token)
                run.update(id=11, status="in_progress", conclusion=None)
                for path in sorted({r.workflow_path for r in c.CHECKPOINT_ROUTES.values() if r.child}):
                    run["referenced_workflows"].append(dict(
                        path=f"{native.REPOSITORY}/{path}@{f.workflow}", sha=f.workflow))
                return run
            return f.api(url, token)

        @contextmanager
        def archive(artifact, token, **kw):
            body = f.bodies[artifact["id"]]
            self.reads.append(artifact["id"])
            with zipfile.ZipFile(io.BytesIO(body)) as z:
                yield z, SimpleNamespace(transferred=len(body))

        self.enterContext(patch.object(p, "api_json", side_effect=api))
        self.enterContext(patch("runtime_reference_archive.open_reference_archive", side_effect=archive))
        self.enterContext(patch("sdk_handoff._ensure_observed_sdk_commit"))
        self.enterContext(patch.object(c, "_inventory_revision",
            side_effect=lambda spec, *a, **k: spec["source"]["inventoryCommit"]))
        self.enterContext(patch.object(native, "_sdk_parent_frozen_spec", return_value=f.frozen))
        self.enterContext(patch.object(c, "_contract_files"))

    def shard(self, ident, producer):
        f = self.f
        raw = dict(f.original["receipt"], **p._identity_record(ident))
        raw["buildKey"] = compute_build_key(**{k:raw[k] for k in (*c.IDENTITY, "inputs")})
        idx = len(self.receipts)
        stage, out = f.root/f"stage{idx}", f.root/f"shard{idx}"
        (stage/"outputs").mkdir(parents=True)
        (stage/"outputs/value").write_bytes(canon(p._identity_record(ident)))
        write_output_manifest(stage, "sdk", ident.component, ident.phase, ident.target,
                              raw["productVersion"], {"evidence":"outputs"})
        obj = finalize_phase_object(stage_root=stage, phase_plan={k:raw[k] for k in PHASE_PLAN_KEYS},
            producer=producer, product_version=raw["productVersion"], trust_domain="development", destination=out)
        receipt = obj["receipt"]
        self.receipts.append(receipt)
        phase = {k:obj[k] for k in c.IDENTITY+c.OBJECT}
        self.rows.append(dict(phase, state="retained"))
        self.request["availableObjects"].append(dict(phase, objectPath=obj["objectPath"]))
        authority = dict(p._identity_record(ident), **{k:receipt["inputs"][k] for k in
            ("toolchainProfileDigest", "flagsDigest", "outputSchemaVersion")})
        f.authorities[ident] = authority
        self.request["phaseAuthorities"].append(authority)
        job, name = fresh_sdk_worker_route(ident, receipt)
        body = f.zipped({"shard/"+obj["objectPath"]:(out/obj["objectPath"]).read_bytes(),
                         "shard/phase-receipt.json":canon(receipt)})
        pin = f.upload(name, body, job+" ("+obj["buildKey"]+", ...", run=producer["runId"])
        return dict(pin, **p._identity_record(ident), jobId=pin["artifactId"], workflowSha=f.workflow)

    def collect(self, wave, producer):
        f = self.f
        job, = [name for name, n in c._COLLECTED_WAVES.items() if n == wave]
        folder = f.root/f"collector{wave}"
        plan = dict(repository=native.REPOSITORY, event="pull_request", pullRequest=f.owner,
            validationCommit=producer["commit"], validationTree=producer["tree"], remoteBuildAuthorized=True)
        result = dict(phases=self.rows, matrices=dict(contract=[],runtime=[],sdk=[]))
        objects = c._records(self.request["availableObjects"], "available")
        for path, data in [(REQUEST, self.request), (RESULT, result), (c.SOURCE_PLAN,plan),
                           ("runtime-state/producer.json", producer)]:
            (folder/path).parent.mkdir(parents=True, exist_ok=True)
            write_canonical_json(folder/path, data)
        c.write_collector_receipts({"objects":[dict(objects[c._identity(r)], receipt=r, receiptBytes=canon(r))
            for r in self.receipts]}, result, folder/"runtime-state"/c.COLLECTOR_RECEIPTS)
        files = {path.relative_to(folder).as_posix():path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        inventory = [dict(relativePath=k,bytes=len(v),sha256=digest(v)) for k,v in sorted(files.items())]
        refs = dict(schemaVersion=1, base=dict(artifactId=f.spec["artifactId"],artifactSha256=f.spec["artifactSha256"],
            stateWave=0,sdkStateWave=3),inventory=inventory,
            references=[dict(inventory[0],sourcePath=inventory[0]["relativePath"])])
        self.files = files
        raw = f.zipped({**files,"runtime-references.json":canon(refs)})
        pin = f.upload(f"codex-agent-sdk-wave-{wave}-state-{producer['tree']}-attempt-{producer['runAttempt']}", raw,
            job, run=producer["runId"], start="10:21",end="10:30")
        source = dict(pin, jobName=job, jobId=pin["artifactId"], producer=producer, artifactBytes=len(raw),
            referenceControlSha256=digest(canon(refs)), workflowSha=f.workflow, inventoryCommit=producer["commit"])
        controls = c.collected_control_inputs(folder, refs)
        small = c.prepare_collector_controls(source, canon(refs), controls)
        selector = f.upload(c.collector_control_artifact_name(source), f.zipped(small), "transport",
            run=producer["runId"], start="10:22",end="10:30")
        for row in (pin, selector):
            f.jobs[row["artifactId"]]["run_attempt"] = producer["runAttempt"]
        return source, selector

    def test_from_cold_producer_to_core14(self):
        self._through_core14(attempt=1)

    def test_js1_collector_repeated_after_c5_c3_and_worker_success(self):
        f = self.f
        before = f.api
        def attempts(url, token):
            row = before(url,token)
            if "/runs/7/attempts/2" in url:
                row.update(run_attempt=2, run_started_at="2026-12-15T10:20:30Z")
            return row
        f.api = attempts
        self.enterContext(patch.object(p, "api_json", side_effect=attempts))
        listing = p.paginated_items
        def pages(url,key,token):
            rows = listing(url,key,token)
            if key != "jobs" or "/runs/7/" not in url:
                return rows
            if "/attempts/1/" in url:
                return [j for j in rows if j["run_attempt"] == 1]
            return [j if j["run_attempt"] == 2 else dict(j,run_attempt=2,id=j["id"]+1000) for j in rows]
        self.enterContext(patch.object(p,"paginated_items",side_effect=pages))
        self._through_core14(attempt=2)

    def _through_core14(self, *, attempt):
        f = self.f
        js, = [i for i in PHASE_INSTANCE_IDS if i.component == "javascript" and i.phase == "package"]
        first = self.shard(js, f.producer)
        origin = dict(f.producer,runAttempt=attempt)
        source, selector = self.collect(1, origin)
        self.qualify(source, selector)
        held = c.fetch_collector_controls(source,selector,f.root/"held", producer=origin,
            job_name=source["jobName"],workflow_sha=f.workflow,token=TOKEN)
        policy = dict(parent=self.parent_pin,parentProofSha256=self.parent_digest,
            contractFiles=self.contract, contractControls=self.contract_source)
        recipe, controls, report = c.prepare_collected_extension(policy, source, held["references"],
            held["controls"], [first], root=f.root, frozen=f.frozen, parent_sdk=self.parent,
            previous_sdk=None, first_extension=True)
        self.assertEqual(52, report["retainedPhases"])
        self.assertEqual(0, report["inheritedSdkObjects"])

        def capture(plan, raw_plan, producer, base, destination, *, wanted, **kw):
            for name in wanted:
                (destination/name).parent.mkdir(parents=True,exist_ok=True)
                (destination/name).write_bytes(self.files[name])
            return dict(artifact=f.artifacts[source["artifactId"]],rangeBytes=1)

        work = f.root/"extension"
        work.mkdir()
        with patch.object(native,"_fetch_completed_sdk", return_value=self.parent), \
                patch.object(p,"_capture_runtime_reference_members",side_effect=capture):
            issued = c.issue_extension(recipe,work,root=f.root,revision=f.consumer,frozen=f.frozen,token=TOKEN)
        self.assertEqual(self.reads, [first["artifactId"]])
        self.assertGreater(issued["verifiedObjectBytes"],0)
        raw = (work/"completion.json").read_bytes()
        proof = json.loads(raw)
        self.assertEqual(proof["controls"],controls)
        bootstrap = f.upload("sdk-completed-reuse-10-1", f.zipped({"completion.json":raw,
            "bundle.jsonl":b"fixture"}), "completion / completed-sdk",run=10)
        bootstrap.update(runId=10, runAttempt=1, signerCommit=f.consumer, sourceCommit=f.consumer)
        owner = dict(schemaVersion=1,kind="sdk-checkpoint-owner",issuerCommit=f.workflow,
            collectorWorkflowSha=f.workflow,parent=self.parent_pin,parentProofSha256=self.parent_digest,
            bootstrap=bootstrap,bootstrapProofSha256=digest(raw),collectors=[c._CORE14_COLLECTOR])
        later = dict(f.producer, runId=11)
        history, current, retained, selection = check_discovery(recipe,owner,later, runtime_pin=self.runtime_pin, root=f.root, proof=proof)
        self.assertEqual({js},set(retained))
        pending = [i for i in PHASE_INSTANCE_IDS if i.product=="sdk" and i.component!="sdk-android"
                   and i not in (js,c._identity(f.original["receipt"]))]
        fresh = [self.shard(i,later)["artifactId"] for i in sorted(pending)]
        source14, selector14 = self.collect(14,later)
        prior = dict(self.parent,extension=dict(spec=recipe,proof=proof))
        with patch.object(native,"_fetch_completed_sdk", return_value=prior) as fetched, \
                patch("products.inventory.git_regular_blob_bytes",return_value=canon(recipe)):
            result = c.issue_checkpoint(owner,source14,selector14,f.root/"checkpoint",root=f.root,
                revision=f.workflow,frozen=f.frozen,token=TOKEN,previous=selection)
        self.assertEqual(fetched.call_args.args[1],bootstrap)
        self.assertCountEqual(self.reads,[first["artifactId"], *fresh])
        self.assertEqual(108,result["checkpointPreparation"]["retainedPhases"])
        self.assertEqual(56,result["checkpointPreparation"]["newSdkObjectsRequiringQualification"])
        envelope=json.loads((f.root/"checkpoint/completion.json").read_bytes())
        c._require_core14_coverage(dict(envelope=envelope))
