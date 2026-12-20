"""Run the protected boundary scripts and the actual guards on a cold serial plan."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from ci.tests.test_sdk_recovery_wiring import ROOT, evaluate, load_documents, scalar, _matrix_from_plans


def decision_context():
    head = "f"*40
    source = "40@" + head
    plan = dict.fromkeys(("event_authorized", "remote_build_authorized", "android_evidence_required",
                          "native_wrappers", "lane_ios_swift_tests_test", "retained_node_js", "merge_ready"), "true")
    plan.update(source_sha=head, validation_reused="false", retained_android="false")
    return dict(inputs={}, vars=dict(SDK_FIRST_EXTENSION_SOURCE=source,
                SDK_FIRST_EXTENSION_STOP=source, CODEX_AGENT_PRODUCT_TRUSTED_SOURCE_SHA=head),
                github=dict(event_name="pull_request", event=dict(pull_request=dict(number=40, head=dict(sha=head)))),
                needs=dict(plan=dict(result="success",outputs=plan)))


def execute(step, context):
    def expand(v):
        return scalar(evaluate(v[3:-2].strip(), context)) if v.startswith("$"+"{{") else v
    with tempfile.TemporaryDirectory() as tmp:
        out, summary = Path(tmp)/"output", Path(tmp)/"summary"
        out.touch()
        summary.touch()
        env = dict(PATH=os.environ["PATH"], GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=str(summary))
        env.update({k:expand(v) for k,v in step.get("env", {}).items()})
        proc = subprocess.run(["bash","-eo","pipefail","-c",step["run"]], env=env, cwd=tmp,
                              text=True, capture_output=True)
        return proc.returncode, out.read_text(), summary.read_text()


class FirstStopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs, cls.collect = load_documents([ROOT/".github/workflows/product-validation.yml",
                                                ROOT/".github/actions/collect-runtime-wave/action.yml"])
        cls.jobs = cls.jobs["jobs"]

    def decide(self, ctx, reject=False):
        signer = self.jobs["runtime-aggregate-attestation"]
        self.assertEqual("product-attestation", signer["environment"])
        step = signer["steps"][0]
        self.assertEqual("extension", step["id"])
        rc, output, _ = execute(step,ctx)
        if reject:
            self.assertNotEqual(0,rc)
            self.assertFalse(output)
            return
        self.assertEqual(0,rc)
        result = dict(line.split("=",1) for line in output.splitlines())
        expr = signer["outputs"]["after_export"]
        return evaluate(expr[3:-2],dict(steps={"extension":dict(outputs=result)}))

    def test_owner_both_pins_cold_only_and_default(self):
        for name, value in (("SDK_FIRST_EXTENSION_SOURCE",""),("SDK_FIRST_EXTENSION_STOP","true"),
                            ("SDK_FIRST_EXTENSION_STOP","41@"+"f"*40),
                            ("CODEX_AGENT_PRODUCT_TRUSTED_SOURCE_SHA","a"*40)):
            with self.subTest(name=name,value=value):
                ctx=decision_context()
                ctx["vars"][name]=value
                self.decide(ctx, reject=True)
        for key in ("sdkCheckpoints","sdkRecoveryOnly","runtimeRecoveryOnly","fullReuseAcceptanceOnly"):
            ctx=decision_context()
            ctx["inputs"][key]=True
            self.decide(ctx,reject=True)
        ctx=decision_context()
        ctx["needs"]["plan"]["outputs"]["source_sha"]="a"*40
        self.decide(ctx,reject=True)
        ctx=decision_context()
        ctx["vars"].clear()
        self.assertEqual("advance",self.decide(ctx))

    def boundary(self, stop=True, skipped=False, ids=("101","102")):
        ctx=decision_context()
        if not stop:
            ctx["vars"].pop("SDK_FIRST_EXTENSION_STOP")
        signer="runtime-aggregate-attestation"
        plan=self.jobs["sdk-plan"]
        self.assertIn(signer,plan["needs"])
        ctx["needs"][signer]=dict(result="skipped" if skipped else "success",
                                 outputs={} if skipped else dict(after_export=self.decide(ctx)))
        mode=evaluate(plan["outputs"]["after_export"][3:-2],ctx)
        self.assertEqual("stop" if stop and not skipped else "advance",mode)
        row=dict(product="sdk",component="javascript",target="node",phase="package",buildKey="sha256:"+"a"*64)
        sdk=dict(after_export=mode, sdk_state_wave="3",state_wave="0",ios_validation_direct="false",
                 sdk_workers_required="true",sdk_matrix=json.dumps(_matrix_from_plans([row])))
        col=self.jobs["sdk-collect-1"]
        steps={"collect":dict(outputs={"artifact-id":ids[0],"control-artifact-id":ids[1],
              "artifact-sha256":"sha256:"+"b"*64,"control-artifact-sha256":"sha256:"+"c"*64,
              "wave-failed":"false","sdk-workers-required":"true"})}
        outputs={k:evaluate(v[3:-2],dict(steps=steps)) for k,v in col["outputs"].items()}
        results={k:dict(result="success",outputs={}) for k in self.jobs}
        results.update(ctx["needs"])
        results["sdk-plan"]["outputs"]=sdk
        results["sdk-family-decision"]["outputs"]=dict(mode="serial")
        results["sdk-collect-1"]["outputs"]=outputs
        controls=next(s["with"]["checkpoint-controls"] for s in col["steps"] if s.get("id")=="collect")
        self.assertEqual("true",evaluate(controls[3:-2],dict(ctx,needs=results)))
        if stop and not skipped:
            for field in ("control-artifact-id","control-artifact-sha256"):
                self.assertIn(field,self.collect["outputs"])
        for name in list(self.jobs)[list(self.jobs).index("sdk-workers-2"):]:
            job=self.jobs[name]
            needs=job.get("needs",[])
            scope=dict(ctx,needs={k:results[k] for k in ([needs] if isinstance(needs,str) else needs)})
            active=bool(evaluate(job["if"],scope))
            if mode=="advance":
                self.assertTrue(active,name)
                if name=="sdk-collect-2":
                    return
            else:
                self.assertEqual(name in ("sdk-javascript","merge-gate"),active,name)
                results[name]["result"]="failure" if active else "skipped"
                if name=="sdk-javascript":
                    marker_ctx=scope
        return marker_ctx

    def test_export_alone_and_skipped_signer_do_not_cut(self):
        self.boundary(stop=False)
        self.boundary(stop=False,skipped=True)

    def test_ios_summaries_keep_their_exact_parents_and_report_failed_inputs(self):
        for job,parent in (("sdk-ios-validation-result","sdk-native-result"),
                           ("sdk-ios-metadata-result","sdk-ios-validation-result")):
            self.assertNotIn("sdk-plan",self.jobs[job]["needs"])
            self.assertIn(parent,self.jobs[job]["needs"])
            ctx=decision_context()
            for status in ("success","failure","skipped"):
                ctx["needs"][parent]=dict(result=status)
                self.assertEqual(status!="skipped",bool(evaluate(self.jobs[job]["if"],ctx)))

    def test_stop_and_merge_refusal(self):
        ctx=self.boundary()
        verify, marker=self.jobs["sdk-javascript"]["steps"][:2]
        self.assertEqual("Verify first extension export",verify["name"])
        self.assertEqual("FIRST_EXTENSION_EXPORTED",marker["name"])
        for step in (verify,marker):
            self.assertTrue(evaluate(step["if"],ctx))
        self.assertEqual(0,execute(verify,ctx)[0])
        rc,_,summary=execute(marker,ctx)
        self.assertEqual(78,rc)
        self.assertIn(marker["name"],summary)
        gate=self.jobs["merge-gate"]
        self.assertIn("sdk-javascript",gate["needs"])
        env=dict(EVENT_AUTHORIZED="true",REMOTE_BUILD_AUTHORIZED="true",MERGE_READY="true",
                 RECOVERY_ONLY="false",RESULTS="success failure skipped")
        verdict=subprocess.run(["bash","-e","-c",gate["steps"][0]["run"]],env=dict(os.environ,**env),
                               capture_output=True,text=True)
        self.assertEqual(1,verdict.returncode)
        self.assertIn("RESULTS",verdict.stdout)

    def test_no_marker_on_missing_selectors_or_wrong_election(self):
        verify,marker=self.jobs["sdk-javascript"]["steps"][:2]
        self.assertIn("success()",marker["if"])
        for key in ("artifact_id","artifact_digest","control_id","control_digest","wave_failed"):
            ctx=self.boundary()
            ctx["needs"]["sdk-collect-1"]["outputs"][key]=""
            self.assertNotEqual(0,execute(verify,ctx)[0],key)
        for key,value in (("sdk_state_wave","1"),("sdk_matrix",'{"include":[]}')):
            ctx=self.boundary()
            ctx["needs"]["sdk-plan"]["outputs"][key]=value
            self.assertNotEqual(0,execute(verify,ctx)[0],key)
