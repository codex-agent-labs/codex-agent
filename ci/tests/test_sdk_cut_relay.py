"""Authenticated 50/51/52 export after an interrupted worker run."""
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from ci.tests import test_sdk_first_extension as extension
from ci.tests import test_sdk_first_stop as stop
import product_reuse as p
from products.inventory import canonical_json_bytes as canon, sha256_bytes as digest
from products.restore import verification_session

P = "product-validation / "


class ColdExportTest(unittest.TestCase):
    def setUp(self):
        fixture = extension.FirstExtensionTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = self.f = fixture.f
        js = p.PhaseInstanceId("sdk", "javascript", "package", "node")
        js_pin = fixture.shard(js, f.producer)
        self.receipts = {}
        self.selectors = {}
        for role, record in (("runtime", next(r for r in f.frozen["requalification"]["currentOriginals"]
                                                if r["receipt"]["component"] == "runtime-aggregate")),
                             ("ios", f.original), ("js", dict(js_pin, receipt=fixture.receipts[-1]))):
            idx = record["artifactId"]
            upload = f.artifacts[idx]
            receipt = self.receipts[role] = record["receipt"]
            if role == "js":
                with ZipFile(BytesIO(f.bodies[idx])) as archive:
                    contents = {path: archive.read(path) for path in archive.namelist()}
                descriptor = dict(fixture.request["availableObjects"][-1], schemaVersion=1)
                contents["shard/phase-object.json"] = canon(descriptor)
                f.bodies[idx] = f.zipped(contents)
                upload.update(digest=digest(f.bodies[idx]), size_in_bytes=len(f.bodies[idx]))
            self.selectors[role] = dict(producer=f.producer, jobId=idx, artifactId=idx,
                artifactSha256=upload["digest"], artifactBytes=upload["size_in_bytes"],
                buildKey=receipt["buildKey"], workflowSha=f.workflow, head="f"*40)
        self.current = dict(f.producer, runId=12)
        self.environment = dict(GITHUB_RUN_ID="12", GITHUB_RUN_ATTEMPT="1",
            CODEX_AGENT_CUT_ORIGINALS=canon(self.selectors).decode().strip(),
            CODEX_AGENT_CUT_WORKER_RESULT="skipped")
        self.opts = dict(token="fixture", trusted_workflow_sha=f.workflow,
                         repository_root=f.root, environ=self.environment)
        self.plan = f.upload("codex-agent-ci-plan-control-" + f.producer["tree"], b"plan", P+"plan")
        self.release = f.upload("codex-agent-runtime-aggregate-release-handoff-" + f.producer["tree"]+"-attempt-2",
            b"release", P+"runtime-aggregate-attestation", start="11:01", end="11:20")
        f.jobs[self.release["artifactId"]]["run_attempt"] = 2
        self.selectors["runtime"]["release"] = dict(self.release, jobId=self.release["artifactId"],
                runAttempt=2, artifactBytes=len(b"release"))
        self.environment["CODEX_AGENT_CUT_ORIGINALS"] = canon(self.selectors).decode().strip()
        f.upload("resume", b"resume", P+"product-resume", run=12)
        for a in f.artifacts.values():
            a["updated_at"] = a["created_at"]
        self.variant = ""
        def api(url, token):
            if "/runs/" not in url:
                return f.api(url, token)
            rid = int(url.split("/runs/")[1].split("/")[0])
            n = int(url.split("/attempts/")[1]) if "/attempts/" in url else 2
            row = f.api("/actions/runs/7/", token)
            if self.variant == "wrong workflow":
                row["referenced_workflows"][0]["sha"] = "b"*40
            info = dict(row, id=rid, run_attempt=n, run_started_at=f"2026-12-15T{9+n}:00:00Z")
            if self.variant == "missing boundary" and n == 2:
                info.pop("run_started_at")
            return info
        def listing(url, key, token):
            rid = int(url.split("/runs/")[1].split("/")[0])
            if key == "artifacts":
                items = [row for row in f.artifacts.values() if row["workflow_run"]["id"] == rid]
                return items + items if self.variant == "duplicate" else items
            self.assertEqual(key, "jobs")
            n = int(url.split("/attempts/")[1].split("/")[0])
            rows = []
            for j in f.jobs.values():
                if j["run_id"] == rid and j["run_attempt"] <= n:
                    row = dict(j)
                    if j["run_attempt"] < n:
                        row.update(run_attempt=n, id=1000+j["id"])
                        if self.variant == "failed":
                            row.update(conclusion="failure")
                        elif self.variant == "later":
                            row.update(started_at="2026-12-15T11:02:00Z",completed_at="2026-12-15T11:07:00Z")
                        elif self.variant == "changed":
                            row.update(completed_at="2026-12-15T10:09:00Z")
                    if self.variant == "missing boundary" and n == 2:
                        row.pop("run_attempt")
                    rows.append(row)
            if self.variant == "js2":
                rows.append(dict(name=P+"sdk-javascript-validation-node", conclusion="success"))
            return rows
        self.enterContext(patch.object(p, "api_json", side_effect=api))
        self.enterContext(patch.object(p, "paginated_items", side_effect=listing))

    def test_preflight_actual_collection_and_live_session(self):
        f = self.f
        discovery = f.root/"build"/"discovery"
        discovery.mkdir(parents=True)
        for role, wave, product, scope in (("runtime", 5, "runtime", "runtime_aggregate_only"),
                                          ("ios", 3, "sdk-ios-binary", "sdk_ios_binary_only"),
                                          ("js", 1, "sdk", "sdk_javascript_only")):
            with self.subTest(role=role):
                receipt = self.receipts[role]
                instance = p._identity(receipt)
                p.preflight_worker_uploads(discovery/"plan", product=product, wave=wave, **self.opts)
                target = f.root/"build"/role
                state = SimpleNamespace(plan=self.current, producer=self.current, prior_ready_plans={instance:receipt},
                    expected_fixed={"versions": f.frozen["request"]["versions"]})
                with verification_session(), patch.object(p, "_verified_product_state", return_value=state):
                    result = p.collect_runtime_workers(discovery/"plan", discovery, discovery, target,
                        **{scope: True}, **self.opts)
                    row, = result["rows"]
                    self.assertEqual("success", row["result"], row["reason"])
                    self.assertEqual(row["artifact"]["id"], self.selectors[role]["artifactId"])
                    shard = target/row["shardDirectory"]
                    verified = p.verify_phase_shard(shard, instance)
                    self.assertEqual(verified["receiptBytes"], canon(receipt))
                    owner = {"producer": self.current}
                    self.assertEqual(f.producer, p._require_collected_sdk_original(shard, verified, owner, f.workflow))
                    with self.assertRaises(ValueError):
                        p._require_collected_sdk_original(shard, verified, owner, "c"*40)
                with self.assertRaises(ValueError):
                    p._require_collected_sdk_original(shard, verified, owner, f.workflow)

    def test_missing_wrong_or_superseded_worker_refuses(self):
        for role, original in self.selectors.items():
            for case in ("duplicate", "later", "failed", "changed", "wrong workflow", "js2", "late",
                         "sha", "size", "job", "key", "scope", "tree", "head"):
                with self.subTest(role=role, case=case):
                    self.variant = case
                    row = deepcopy(original)
                    if case == "sha": row["artifactSha256"] = "sha256:"+"0"*64
                    if case == "size": row["artifactBytes"] += 1
                    if case == "job": row["jobId"] += 1
                    if case == "key": row["buildKey"] = "sha256:"+"0"*64
                    if case == "scope": row["producer"]["pullRequest"] += 1
                    if case == "tree": row["producer"]["tree"] = "a"*40
                    if case == "head": row["head"] = "a"*40
                    upload = self.f.artifacts[original["artifactId"]]
                    with patch.dict(upload, updated_at="2026-12-15T11:30:00Z" if case == "late" else upload["updated_at"]):
                        with self.assertRaises(ValueError):
                            rows = p._cut_originals(dict(CODEX_AGENT_CUT_ORIGINALS=canon({role:row}).decode().strip()),
                                                   self.current, self.f.workflow)
                            p._observe_cut_original(next(iter(rows)), original["buildKey"], row, producer=self.current,
                                                    token="fixture", workflow=self.f.workflow)

    def test_reserved_metadata_keeps_its_receipt_and_independent_original_signer(self):
        import runtime_signing_preparation as signing
        receipt = self.receipts["runtime"]
        root = self.f.root
        raw = canon(receipt)
        (root/"aggregate-receipt.json").write_bytes(raw)
        selection = dict(metadata=dict(buildKey=receipt["buildKey"], receiptSha256=digest(raw)),
                         aggregateReceipt="aggregate-receipt.json", producer=self.current)
        def recover():
            env = dict(self.environment, CODEX_AGENT_CUT_ORIGINALS=canon(self.selectors).decode().strip())
            return signing.recover_original_aggregate_release(root/"plan", root, selection, root/"out",
                keyring=root, keys_directory=root, repository_root=root, environment=env, scratch=root,
                token="fixture", trusted_workflow_sha=self.f.workflow)
        with patch.object(p,"capture_runtime_aggregate_release_upload") as capture, \
                patch("runtime_reference_transport.require_volume_headroom"), \
                patch("products.runtime_aggregate_inputs.stage_runtime_aggregate_release_evidence",
                      return_value=[dict(receiptSha256=digest(raw), handoffRoot="original")]):
            self.assertEqual(root/"out"/"original", recover())
            self.assertEqual(dict(self.f.producer,runAttempt=2), capture.call_args.kwargs["original_producer"])
            self.assertEqual(self.release["artifactId"], capture.call_args.kwargs["artifact_id"])
            self.assertEqual(self.f.producer, receipt["producer"])
            row = self.selectors["runtime"]
            pin = row["release"]
            for field, value in (("jobId",9000), ("runAttempt",1), ("artifactId",9000),
                                 ("artifactBytes",9000), ("artifactSha256",digest(b"substitution"))):
                row["release"] = dict(pin, **{field:value})
                with self.assertRaises(ValueError):
                    recover()
            del row["release"]
            with self.assertRaises(ValueError):
                recover()
            self.f.jobs[pin["jobId"]]["conclusion"] = "failure"
            self.assertIsNone(recover())
            row["release"] = pin
            with self.assertRaises(ValueError):
                recover()
            capture.assert_called_once()

    def test_release_forwarder_never_mixes_five_variants(self):
        import subprocess
        stop.FirstStopTest.setUpClass()
        steps = stop.FirstStopTest().jobs["runtime-aggregate-attestation"]["steps"]
        step, = [s for s in steps if "CUT_RELEASE" in s.get("env",{})]
        command = step["run"].split("python3 -B trusted-source/ci/runtime_release.py",1)[0] + 'echo "$#"'
        for release, status, count in (("true","success",0),("true","skipped",0),("false","success",10),
                                       ("true","failure",None)):
            result = subprocess.run(["bash","-c",command], capture_output=True, text=True,
                env=dict(CUT_RELEASE=release,NATIVE_RESULT=status,RETAINED_NATIVE_ID="",VALIDATION_TREE="a"*40,
                         RUNNER_TEMP="/tmp",GITHUB_RUN_ATTEMPT="2"))
            if count is None:
                self.assertNotEqual(0,result.returncode)
            else:
                self.assertEqual(0,result.returncode,result.stderr)
                self.assertEqual(str(count),result.stdout.strip())

    def test_plan_and_release_have_independent_attempts(self):
        f = self.f
        def call(attempt):
            return p._cut_validation_sources(dict(f.producer, runAttempt=attempt), head="f"*40,
                workflow=f.workflow, plan_pin=tuple(self.plan.values()),
                aggregate_pin=tuple(self.release.values()), token="fixture")
        plan, run, pin = call(2)
        self.assertEqual((1,1,self.plan["artifactId"]), (plan["runAttempt"],run["run_attempt"],pin["id"]))
        with self.assertRaises(ValueError):
            call(1)
        self.variant = "missing boundary"
        with self.assertRaisesRegex(ValueError, "attempt boundary"):
            call(2)
        for case in ("duplicate", "later", "changed", "failed", "wrong workflow"):
            self.variant = case
            with self.assertRaises(ValueError):
                call(2)

    def test_reserved_workers_skip_but_authenticated_collectors_still_run(self):
        stop.FirstStopTest.setUpClass()
        view = stop.FirstStopTest()
        ctx = stop.decision_context()
        raw = self.environment["CODEX_AGENT_CUT_ORIGINALS"]
        ctx["vars"]["SDK_FIRST_EXTENSION_ORIGINALS"] = raw
        plan = next(s for s in view.jobs["plan"]["steps"] if s.get("id") == "cut")
        rc, output, _ = stop.execute(plan,ctx)
        self.assertEqual(rc,0)
        values = dict(line.split("=",1) for line in output.splitlines())
        self.assertEqual(values["selectors"], raw)
        self.assertEqual(values["release"], "true")
        ctx["needs"]["plan"]["outputs"].update({"cut_"+s:values[s] for s in ("runtime","ios","js")},cut_originals=raw)
        view.decide(ctx, reject=True)
        ctx["vars"]["SDK_FIRST_EXTENSION_ORIGINALS_SHA256"] = digest(raw.encode())
        self.assertEqual("stop",view.decide(ctx))
        for name in ("runtime-continuation", "runtime-native-attestation", "sdk-ios-binary-plan", "apple",
                     "sdk-family-decision", "sdk-plan","sdk-inputs"):
            ctx["needs"][name] = dict(result="success",outputs=dict(sdk_workers_required="true",
                aggregate_required="true", native_tests_artifact_id="3",rust_device_artifact_id="4",
                rust_simulator_artifact_id="5"))
        for worker, collector in (("runtime-aggregate","runtime-collect-5"),("sdk-ios-binary","sdk-collect-3"),
                                  ("sdk-workers-1","sdk-collect-1")):
            self.assertFalse(stop.evaluate(view.jobs[worker]["if"], ctx))
            self.assertTrue(stop.evaluate(view.jobs[collector]["if"],ctx))
        # Normal campaigns explicitly emit false for each role. A missing
        # decision must not turn a reserved worker back on after a repeat.
        ctx["vars"]["SDK_FIRST_EXTENSION_ORIGINALS"] = ""
        status, outputs, _ = stop.execute(plan, ctx)
        self.assertEqual(status, 0)
        fresh = dict(line.split("=", 1) for line in outputs.splitlines())
        for role, worker in (("runtime","runtime-aggregate"), ("ios","sdk-ios-binary"), ("js","sdk-workers-1")):
            key = "cut_" + role
            self.assertEqual(fresh[role], "false")
            ctx["needs"]["plan"]["outputs"][key] = fresh[role]
            self.assertTrue(stop.evaluate(view.jobs[worker]["if"], ctx), worker)
            ctx["inputs"]["fullReuseAcceptanceOnly"] = True
            self.assertFalse(stop.evaluate(view.jobs[worker]["if"], ctx), worker)
            ctx["inputs"]["fullReuseAcceptanceOnly"] = False
            del ctx["needs"]["plan"]["outputs"][key]
            self.assertFalse(stop.evaluate(view.jobs[worker]["if"], ctx), worker)
            ctx["needs"]["plan"]["outputs"][key] = "true"
        ctx["vars"]["SDK_FIRST_EXTENSION_ORIGINALS"] = raw
        ctx["vars"]["SDK_FIRST_EXTENSION_ORIGINALS_SHA256"] = digest(b"tamper")
        view.decide(ctx, reject=True)
