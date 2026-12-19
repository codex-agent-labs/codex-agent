"""Opt-in offline control rehearsal. Run from ci/tests with PYTHONPATH=../..:..
and SDK_BOOT pointing at the local native/, sdk-native/, prov/ fixture.

No live API or signatures of synthetic checkpoints. Fresh shards exercise the
receipt and ZIP contracts only, not platform evidence or release admission.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import completed_sdk_reuse as checkpoint
from impact import native_wrappers_required
import product_reuse as products
import reuse_qualification as native
import runtime_reference_transport as transport
from runtime_workflow import ios_validation_outcome
import sdk_native_continuation as route
from ci.sdk_completion_state import select_sdk_completion_state
from ci.sdk_completion import require_sdk_completion
from ci.tests.runner_scope import pin_runner_scope, PR_31_RUNNER
from ci.tests import test_producer_scope as api
from ci.tests.test_sdk_completion_state import handoff, job, locator
from products import inventory, registry, restore, reuse
from products.inventory import canonical_json_bytes as encode, sha256_bytes as digest, write_canonical_json
from products.plan import plan_phase, sdk_validation_dependencies
from products.receipt import write_output_manifest
from products.sdk_validation import VerifiedSdkValidationProjection, _VERIFIED, _checked_native_content
from sdk_android_upload_locator import retained_android_evidence_origin
from sdk_campaign_original_locator import fresh_sdk_worker_route, retained_core_origin
from sdk_native_metadata_workflow import _completed_validation_content
from sdk_phase import SDK_FAMILY_ROUTES

ROOT = Path(__file__).resolve().parents[2]
REQUEST = "runtime-state/reuse-wave-request.json"
RESULT = "runtime-state/reuse-wave-result.json"
PHASES = tuple(registry.PHASE_INSTANCE_IDS)
ISSUERS = (8, 9, 10, 11, 17, 18)
PREVIOUS = {10: 9, 11: 10, 12: 11, 18: 17}


def blob(revision, name):
    return json.loads(inventory.git_regular_blob_bytes(ROOT, revision, "ci/tests/data/" + name + ".json",
                                                       max_bytes=checkpoint.LIMIT))


class RecoveryRehearsal(unittest.TestCase):
    def setUp(self):
        boot = Path(os.environ["SDK_BOOT"]).resolve()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        pin_runner_scope(self, {**PR_31_RUNNER, "GITHUB_REF": "refs/pull/40/merge"})
        self.enterContext(restore.verification_session())
        self.policy = checkpoint.validate_checkpoint_owner(json.loads(
            (boot / "prov/checkpoint-owner-policy.json").read_bytes()))
        # Simulate the publisher's one-role approval on the historical X3 fixture.
        if self.checkpoint14:
            self.policy = checkpoint.validate_checkpoint_owner(dict(self.policy, collectors=sorted(
                set(self.policy["collectors"]) | {checkpoint._CORE14_COLLECTOR})))
        current = json.loads((boot / "prov/completed-reuse-policy.json").read_bytes())
        self.assertEqual(current["sdkCompletion"], self.policy["bootstrap"])
        self.revision = current["consumerCommit"]
        self.workflow = self.policy["collectorWorkflowSha"]
        root = self.policy["parent"]["signerCommit"]
        self.frozen = blob(root, "requalified-frozen-reuse")
        self.parent = dict(spec=blob(root, "requalified-sdk-completed-resume"),
                           original=blob(root, "requalified-sdk-ios-qualification"))
        raw = (boot / "sdk-native/completion.json").read_bytes()
        self.assertEqual(self.policy["bootstrapProofSha256"], digest(raw))
        proof = json.loads(raw)
        self.parent["proof"] = proof["parentProof"]
        self.base = checkpoint._base(self.frozen, self.parent)
        x3 = blob(self.policy["bootstrap"]["signerCommit"], "requalified-sdk-completed-resume")
        self.assertEqual(proof["specSha256"], digest(encode(x3)))
        self.prior = {0: dict(self.parent, extension=dict(spec=x3, proof=proof))}
        self.request, added, receipts = checkpoint.validate_controls(x3, proof["controls"], self.base)
        self.request = deepcopy(self.request)
        self.request.update(repositoryRevision=self.revision, sdkValidationEvidence=[])
        self.originals = json.loads((boot / "native/qualification.json").read_bytes())["originals"]
        self.receipts = {products._identity(r): r for r in [
            *json.loads((boot / "native/proof.json").read_bytes())["contractReceipts"],
            *(row["receipt"] for row in self.originals), self.parent["original"]["receipt"], *receipts]}
        self.assertEqual(90, len(self.receipts))
        self.plan = json.loads(proof["controls"][checkpoint.SOURCE_PLAN])
        self.plan.update(validationCommit=self.revision,
                         validationTree=inventory.run_git(ROOT, "rev-parse", self.revision+"^{tree}").strip())
        self.env = {"GITHUB_RUN_ID": "99000000105", "GITHUB_RUN_ATTEMPT": "1"}
        self.consumer = products._consumer(self.plan, self.env)
        self.producer = self.consumer["producer"]
        self.expected = dict(self.producer, workflowSha=self.workflow, planId="105")
        self.result = deepcopy(proof["controls"][RESULT])
        self.misses = next(r["misses"] for r in self.result["phases"] if r["state"] == "build")
        self.jobs, self.artifacts, self.workflows = [], [], {}
        self.mock_github()
        self.authorities = {products._identity(r): r for r in self.request["phaseAuthorities"]}
        self.inventory = reuse._phase_git_inventories(ROOT, self.revision, PHASES)
        self.initial = deepcopy(self.request)
        self.discovery = deepcopy(self.result)
        self.caps = {0: self.capability(0)}
        self.assertEqual(90, len(self.caps[0].check_request(self.request)))
        self.files = {}
        self.sources = {i: self.tmp / "deferred" for i in self.receipts}
        self.contract = self.tmp / "contract-input"
        for name, contents in proof["contractFiles"].items():
            path = self.tmp / inventory.require_relative_path(name, "Contract control")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        self.manifest = self.caps[0].verify_contract_handoff(self.contract,
            keyring=ROOT/"gradle/release/product-signing-keys.json", keys_directory=ROOT/"gradle/release/keys")
        self.base_dir = self.tmp/"resume"
        self.sdk_source = self.tmp/"sdk-source.json"
        write_canonical_json(self.sdk_source, self.parent["spec"]["sdkInputs"]["source"])
        self.trust = products._release_trust(ROOT, self.revision, self.tmp)
        self.plan_file(self.base_dir)
        plan = products._validate_plan(self.base_dir/checkpoint.SOURCE_PLAN, ROOT, expected_revision=self.revision)
        self.assertEqual(set(PHASES), set(products._requested(plan)))
        self.assertTrue(native_wrappers_required(plan))
        self.assertEqual((self.request["phaseAuthorities"], None), products._authorities(ROOT, self.revision, PHASES))
        self.loc = locator()
        self.needs = handoff()
        self.needs["runtime-continuation"]["outputs"].update(aggregate_state="completed")
        self.needs["runtime-aggregate-continuation"] = job("success", **self.loc, aggregate_payload_complete="true")
        self.checkpoints = {}

    def mock_github(self):
        # Model a tested PR merge with the candidate's inventory and a separate trigger head.
        run_id = self.producer["runId"]
        self.run = api.run(pull_requests=[api.live(40)], run_id=run_id)
        self.run["referenced_workflows"] = []
        self.jobs.append(dict(id=1, name="product-validation / product-resume", run_id=run_id,
                              head_sha=api.HEAD, status="completed", conclusion="success"))
        responses = {
            f"actions/runs/{run_id}/attempts/1": self.run,
            f"git/commits/{self.revision}": dict(api.commit(), sha=self.revision, tree=dict(sha=self.producer["tree"])),
            "pulls/40": api.pull(40, merged=False, state="open"),
            f"compare/{api.HEAD}...{api.PR_HEAD}?per_page=1": api.compare(api.HEAD),
            f"compare/{api.BASE}...main?per_page=1": api.compare(api.BASE),
        }
        def read(url, token):
            return deepcopy(responses[url.removeprefix(f"https://api.github.com/repos/{native.REPOSITORY}/")])
        def listing(url, key, token):
            return deepcopy({"jobs": self.jobs, "artifacts": self.artifacts}[key])
        self.enterContext(patch.object(products, "api_json", side_effect=read))
        self.enterContext(patch.object(products, "paginated_items", side_effect=listing))

    def capability(self, wave):
        # Fixture for the result of native custody. Recheck receipts and
        # candidate identities separately from the synthetic signature.
        spec = dict(request=self.request, expectedResult={"phases": [
            r for r in self.result["phases"] if r["state"] == "retained"]})
        cap = native.CompletedFrozenReuse(spec, self.receipts.values(), native._COMPLETED_FROZEN,
            revision=self.revision, originals=self.originals, sdk=self.prior[wave],
            _checkpoint=self.witness(wave) if wave else None)
        cap.check_consumer(self.consumer)
        return cap

    def witness(self, wave, source=None):
        sdk = self.prior[wave]
        custody = {"envelope": {"recipe": sdk["extension"]["spec"], "completion": sdk["extension"]["proof"]},
                   "sourceArtifact": {}}
        observation = products._FreshCIObservation(self.producer, "fixture", {}, products._FRESH_CI_OBSERVATION)
        witness = checkpoint._CheckpointConsumer(self.consumer, custody, observation, "fixture", (),
            checkpoint._CHECKPOINT_CONSUMER, bootstrap=self.policy["bootstrap"], next_source=source)
        witness._validated = digest(encode(sdk))
        return witness

    def plan_file(self, directory):
        path = directory/checkpoint.SOURCE_PLAN
        path.parent.mkdir(parents=True)
        write_canonical_json(path, self.plan)

    def contract_projection(self, identity):
        receipt = self.receipts[registry.PhaseInstanceId("contract", "contract", "metadata", "common")]
        return self.caps[0].contract_projection(dict(expectedTrustDomain="release",
            attestation=next(self.contract.glob("*.attestation.json")), keyring=ROOT/"gradle/release/product-signing-keys.json",
            keysDirectory=ROOT/"gradle/release/keys"), version=receipt["productVersion"],
            components=registry.required_contract_components(identity), receipt_bytes=encode(receipt))

    def rust_projections(self, identity):
        package = self.receipts[registry.PhaseInstanceId("sdk", "rust", "package", "desktop")]
        for dependency in sdk_validation_dependencies(identity):
            receipt = self.receipts[dependency]
            content = encode(_completed_validation_content(receipt, package, self.manifest))
            _checked_native_content(content, package, identity.component, dependency.target)
            yield VerifiedSdkValidationProjection(encode(receipt), content, _VERIFIED)

    def frontier(self):
        plans = {}
        for i in self.inventory:
            if i in self.receipts or not set(registry.phase_instance_dependencies(i)) <= self.receipts.keys():
                continue
            if i not in self.files:
                authority = self.authorities[i]
                self.files[i] = plan_phase(i, inventory=self.inventory[i], versions=self.request["versions"],
                    upstream_receipts=[self.receipts[d] for d in registry.phase_instance_dependencies(i)],
                    toolchain_profile_digest=authority["toolchainProfileDigest"], flags_digest=authority["flagsDigest"],
                    output_schema_version=authority["outputSchemaVersion"],
                    contract_projection=self.contract_projection(i) if registry.required_contract_components(i) else None,
                    sdk_validation_projections=tuple(self.rust_projections(i)) if sdk_validation_dependencies(i) else None)
            plans[i] = self.files[i]
        return plans

    def replay_discovery(self, cap):
        # The collector re-plans discovery under today's authority before it
        # advances the growing state. No projection is supplied by the fixture.
        request = dict(self.initial, artifactRoot=str(self.tmp), repositoryRoot=str(ROOT))
        evidence = dict(request["contractEvidence"], keyring=self.trust.keyring.relative_to(self.tmp).as_posix(),
                        keysDirectory=self.trust.keys.relative_to(self.tmp).as_posix())
        for key in ("attestation", "attestationSignature", "publicKey"):
            evidence[key] = "contract-input/" + Path(evidence[key]).name
        request["contractEvidence"] = evidence
        tooling = dict(evidence=str(self.contract), publicKey=str(self.contract/"public-key.pub"),
                       javaExecutable=str(self.sdk_source), requiredTrustDomain="release",
                       keyring=None, keysDirectory=None)
        env = dict(self.env, GITHUB_TOKEN="fixture", CODEX_AGENT_RETAINED_SDK_INPUTS_SOURCE=str(self.sdk_source),
                   CODEX_AGENT_SDK_RUNTIME_VALIDATION_AUTHORIZATION="{}")
        origin = products._apple_package_origin(self.base_dir/checkpoint.SOURCE_PLAN, ROOT, self.workflow, env)
        with patch.object(native.CompletedFrozenReuse, "observe_extended_sdk"), \
                patch("sdk_native_validation_workflow.capture_runtime_authorization"):
            actual = products._plan_with_sdk_tooling(request, tooling, completed_frozen=cap, apple_package_origin=origin)
        for expected, phase in zip(self.discovery["phases"], actual["phases"], strict=True):
            self.assertEqual(expected, phase)
        self.assertEqual(self.discovery, actual)

    def replay(self, cap):
        inputs = {i: dict(inventory=self.inventory[i], versions=self.request["versions"],
                          toolchain_profile_digest=a["toolchainProfileDigest"],
                          flags_digest=a["flagsDigest"], output_schema_version=a["outputSchemaVersion"])
                  for i, a in self.authorities.items()}
        envelopes = []
        for obj in self.request["availableObjects"]:
            receipt = self.receipts[products._identity(obj)]
            envelopes.append(dict(receipt=receipt, receiptBytes=encode(receipt),
                                  receiptSha256=obj["receiptSha256"], objectSha256=obj["objectSha256"]))
        result, resolved = reuse.advance_reuse(PHASES, inputs, envelopes,
            reuse.LookupSession(repository=native.REPOSITORY, pull_request=40),
            repository_root=ROOT, repository_revision=self.revision, completed_frozen=cap,
            contract_projection_provider=lambda i, _: self.contract_projection(i),
            sdk_validation_projection_provider=lambda i, *_: tuple(self.rust_projections(i)))
        self.assertEqual(len(self.receipts), len(resolved))
        for expected, actual in zip(self.result["phases"], result["phases"], strict=True):
            self.assertEqual(expected, actual)
        self.assertEqual(self.result, result)
        return result

    # The normal rehearsal uses C14. The differential also exercises the
    # preselected issuer-outage route with the identical historical bootstrap.
    checkpoint14 = True

    def test_route(self):
        ready = self.frontier()
        self.assertEqual({products._identity(row): row["buildKey"] for row in self.result["matrices"]["sdk"]},
                         {i: plan["buildKey"] for i, plan in ready.items()})
        for row, count in zip((r for r in SDK_FAMILY_ROUTES if 8 <= r.wave <= 18),
                              (91, 93, 94, 95, 96, 107, 108, 109, 110, 111, 112), strict=True):
            wave = row.wave
            uses_core = self.checkpoint14 and wave in (15, 16, 17)
            cap = self.caps[14 if uses_core else PREVIOUS.get(wave, 0)]
            self.replay_discovery(cap)
            if wave <= 12 or wave == 18 or uses_core:
                self.replay(cap)
            elif wave == 13:
                # B alone cannot admit fresh Apple validation shards here.
                with self.assertRaisesRegex(ValueError, "Apple validation reuse lacks authenticated original evidence"):
                    self.replay(cap)
            self.assertEqual(set(cap.completed_phases()), set(cap.check_request(self.request)))
            self.assertEqual(90, len(cap.check_request(self.initial)))
            if wave in (10, 11, 12) or uses_core:
                cap.keep_checkpoint_bodies(ROOT, None)
            selection = self.elect(row)
            matrix = json.loads(selection["sdk_matrix"])
            self.assertEqual(count - len(self.receipts), len(matrix["include"]))
            for worker in matrix["include"]:
                identity = products._identity(worker)
                self.assertEqual(ready[identity]["buildKey"], worker["buildKey"])
                self.shard(row, ready[identity], worker)
            if wave == 9:
                outcome = ios_validation_outcome(self.base_dir/checkpoint.SOURCE_PLAN, matrix, self.tmp/"outcome",
                    trusted_workflow_sha=self.workflow, token="fixture", repository_root=ROOT, environ=self.env)
                self.assertTrue(outcome["signing_required"])
                self.assertFalse(outcome["all_failed"])
                self.assertEqual(matrix, json.loads(outcome["signing_matrix"]))
            ready = self.frontier()
            self.collect(row, ready, cap)
            self.forward(row, selection)
            self.assertEqual(count, len(self.receipts))
        self.assertEqual(dict(self.loc, checkpoint=self.checkpoints[18]), select_sdk_completion_state(self.needs))
        self.assertEqual(112, len(self.caps[18].check_request(self.request)))
        replay = self.replay(self.caps[18])
        # Bridge the replay result directly. Full capture and platform verification
        # need real original uploads and are outside this control rehearsal.
        with patch.object(products, "inspect_products", return_value={"result": replay}):
            report = require_sdk_completion(self.base_dir/checkpoint.SOURCE_PLAN, self.tmp, self.base_dir)
        self.assertEqual({"complete": True, "phaseCount": 62, "fullReuse": True}, report)
        self.assertEqual(62, sum(i.product == "sdk" for i in self.receipts))
        self.assertFalse(ready)

    def elect(self, row):
        ready = self.result["matrices"]["sdk"]
        decisions = dict(schemaVersion=1, producer=self.producer, workflowSha=self.workflow, ready=ready,
            preparation=route.select_preparation_anchor([self.files[products._identity(r)] for r in ready if r["phase"] != "binary"]), runtime=None)
        bound = route.bind(decisions, self.loc, self.expected)
        if row.wave == 8:
            self.assertFalse(route.select(bound, self.loc, self.expected, family="javascript")["ios_validation_direct"])
            self.assertFalse(route.select(bound, self.loc, self.expected, family="native-validation")["sdk_workers_required"])
            self.assertEqual("rust", decisions["preparation"]["component"])
        return route.select(bound, self.loc, self.expected, family=row.family)

    def shard(self, row, plan, worker):
        identity = products._identity(plan)
        if row.wave >= 11:
            self.assertIsNone(retained_core_origin(identity.phase, plan["buildKey"], self.producer,
                              target=identity.target, component=identity.component))
        if row.wave in (17, 18):
            self.assertIsNone(retained_android_evidence_origin(plan["buildKey"], self.producer, phase=identity.phase))
        number = len(self.receipts)
        stage, shard = self.tmp/f"stage{number}", self.tmp/f"shard{number}"
        (stage/"outputs").mkdir(parents=True)
        (stage/"outputs/value").write_bytes(encode(worker))
        version = self.request["versions"]["sdk"]
        write_output_manifest(stage, "sdk", identity.component, identity.phase, identity.target, version, {"evidence":"outputs"})
        restore.finalize_phase_object(stage_root=stage, phase_plan=plan, producer=self.producer,
            product_version=version, trust_domain="development", destination=shard)
        obj = restore.verify_phase_shard(shard, identity)
        self.receipts[identity] = obj["receipt"]
        self.sources[identity] = shard/obj["objectPath"]
        self.request["availableObjects"].append({k: obj[k] for k in (*checkpoint.IDENTITY, *checkpoint.OBJECT, "objectPath")})
        self.request["availableObjects"].sort(key=products._identity)
        name, upload = fresh_sdk_worker_route(identity, obj["receipt"])
        if row.workflow_path not in self.workflows:
            self.workflows[row.workflow_path] = checkpoint._checkpoint_workflow_jobs(
                (ROOT / row.workflow_path).read_bytes())
            self.run["referenced_workflows"].append(dict(
                path=f"{native.REPOSITORY}/{row.workflow_path}@{self.workflow}", sha=self.workflow))
        jobs = self.workflows[row.workflow_path]
        prefix = row.collector_job.removesuffix(row.collector)
        template = jobs[row.workers]["name"]
        if row.wave == 9:
            # The ordinary branch of the conditional name, with native_ios_worker_ready=false.
            template = template.split("format('")[1].split("'")[0].format(identity.target)
        rendered = template.replace("${{ matrix.target }}", identity.target).replace(
            "${{ matrix.component }}", identity.component)
        self.assertEqual(name, prefix + rendered)
        listed = name
        if "matrix." not in jobs[row.workers]["name"]:
            # GitHub lists a literal matrix name with its row, the full key first.
            listed = f"{name} ({worker['buildKey']}, ..."
        job_row = dict(run_id=self.producer["runId"], head_sha=api.HEAD, status="completed")
        self.jobs.append(dict(job_row, id=number+301, name=listed, conclusion="success"))
        self.artifacts.append(dict(id=number+101, name=upload, digest=digest(encode(worker)), expired=False))
        if row.wave in (9, 10, 11, 13):
            lost = dict(name=listed, status="completed", conclusion="cancelled", runner_id=0, steps=[])
            for n in (1, 2):
                skipped = prefix + jobs[f"{row.workers}-retry-{n}"]["name"]
                if sum(j["name"] == skipped and j["conclusion"] == "skipped" for j in self.jobs) < n:
                    self.jobs.append(dict(job_row, name=skipped, id=number*10+n, conclusion="skipped"))
                # Only the original Core binary is literal. Its repeat has a dynamic name.
                rows = [dict(lost, **job_row, id=i+1, name=name if i else listed, run_attempt=1,
                             completed_at="2026-01-01T00:00:00Z") for i in range(n)]
                matrix = {"include": [worker]}
                self.assertEqual(matrix, route.lost_rows(matrix, rows, prefix=prefix))
                rows.append(dict(job_row, id=n+1, run_attempt=1, name=name, conclusion="success",
                    started_at="2026-01-01T00:01:00Z", runner_id=7, runner_name="fixture", steps=[{}]))
                self.assertFalse(route.lost_rows(matrix, rows, prefix=prefix)["include"])
                with patch.dict(os.environ, self.env, GITHUB_REPOSITORY=native.REPOSITORY, GITHUB_TOKEN="fixture"), \
                        patch.object(products, "api_json", return_value=dict(total_count=len(rows), jobs=rows)):
                    self.assertTrue(route.recovered_workers())

    def collect(self, row, ready, cap):
        # Assemble the expected result independently. This is a control-plane
        # fixture, not an assertion that a platform verifier admitted the shard.
        objects = {products._identity(r): r for r in self.request["availableObjects"]}
        for phase in self.result["phases"]:
            i = products._identity(phase)
            if i in objects:
                phase.update(state="retained", misses=[], **{k: objects[i][k] for k in checkpoint.OBJECT})
            elif i in ready:
                phase.update(state="build", buildKey=ready[i]["buildKey"], misses=self.misses)
        self.result["matrices"]["sdk"] = [dict(products._identity_record(i), buildKey=ready[i]["buildKey"])
                                           for i in sorted(ready)]
        self.result.update(fullReuse=not ready, result="build-required" if ready else "complete")
        products._validate_reuse_result(self.result, PHASES, require_complete=row.wave == 18)
        folder = self.tmp/str(row.wave)
        handoff_dir, delta = folder/"state", folder/"delta"
        self.plan_file(handoff_dir)
        state = handoff_dir/"runtime-state"
        staged = products._stage_completed_objects(objects.values(), self.sources, state, cap)
        self.assertEqual(1 if row.wave == 18 else len(objects)-90, sum(p.exists() for p in staged.values()))
        for i, record in objects.items():
            record["objectPath"] = "build/runtime-next/handoff/" + staged[i].relative_to(handoff_dir).as_posix()
        write_canonical_json(handoff_dir/REQUEST, self.request)
        write_canonical_json(handoff_dir/RESULT, self.result)
        write_canonical_json(state/"producer.json", self.producer)
        if row.wave in ISSUERS or (self.checkpoint14 and row.wave == 14):
            checkpoint.write_collector_receipts({"objects": [
                dict(r, receipt=self.receipts[i], receiptBytes=encode(self.receipts[i]))
                for i, r in objects.items() if i.product == "sdk"]}, self.result, state/checkpoint.COLLECTOR_RECEIPTS)
        base = dict(artifact=dict(id=int(self.loc["artifact_id"]), digest=self.loc["artifact_digest"]),
                    captureProducer=self.producer, stateWave=0)
        if self.loc["sdk_state_wave"]:
            base.update(sdkStateWave=int(self.loc["sdk_state_wave"]))
        write_canonical_json(folder/"base.json", base)
        refs = transport.stage_reference_handoff(handoff_dir, self.base_dir, folder/"base.json", delta,
                                                 state_wave=0, sdk_state_wave=row.wave)
        if row.wave in ISSUERS or (self.checkpoint14 and row.wave == 14):
            self.issue(row, handoff_dir, refs)
        transport.resolve_reference_handoff(delta, self.base_dir, refs, state_wave=0, sdk_state_wave=row.wave)
        self.assertEqual(inventory.regular_file_inventory(handoff_dir), inventory.regular_file_inventory(delta))
        self.base_dir = delta
        self.sources = {i: delta/path.relative_to(handoff_dir) for i, path in staged.items()}
        self.request = json.loads((delta/REQUEST).read_bytes())
        self.result = json.loads((delta/RESULT).read_bytes())

    def issue(self, row, directory, refs):
        source = dict(producer=self.producer, jobName=row.collector_job, jobId=1000+row.wave,
            workflowSha=self.workflow, inventoryCommit=self.revision, referenceControlSha256=digest(encode(refs)),
            artifactId=2000+row.wave, artifactSha256=digest(encode(self.result)), artifactBytes=len(encode(refs)))
        controls = checkpoint.collected_control_inputs(directory, refs)
        checkpoint.prepare_collector_controls(source, encode(refs), controls)
        previous = PREVIOUS.get(row.wave, 0)
        prior = self.prior[previous]
        policy = {k: prior["extension"]["spec"][k] for k in ("parent","parentProofSha256","contractControls","contractFiles")}
        if not previous:
            policy.update(reuseCompletion=self.policy["bootstrap"], reuseCompletionProofSha256=self.policy["bootstrapProofSha256"])
        with products._fresh_ci_observation(self.producer, "fixture") as observation:
            originals = checkpoint._checkpoint_originals(controls, prior, self.base, source, observation, "fixture")
        spec, retained, report = checkpoint.prepare_collected_extension(policy, source, refs, controls, originals,
            root=ROOT, frozen=self.frozen, parent_sdk=self.parent, previous_sdk=prior,
            _checkpoint=self.witness(previous, source) if previous else None)
        self.assertEqual(len(self.receipts), report["retainedPhases"])
        self.assertEqual(len(self.receipts)-len(self.caps[previous].completed_phases()), report["newSdkObjectsRequiringQualification"])
        # Synthetic native subject. No issuer API or detached signature here.
        proof = dict(controls=retained, members=[], originals=[],
                     contractFiles=self.prior[0]["extension"]["proof"]["contractFiles"])
        for record in spec["completedPhases"]:
            i = products._identity(record)
            proof["members"].append(dict(sha256=record["objectSha256"]))
            proof["originals"].append(next(pin for pin in originals if products._identity(pin) == i))
        self.prior[row.wave] = dict(self.parent, extension=dict(spec=spec, proof=proof))
        self.caps[row.wave] = self.capability(row.wave)
        output = dict(kind="sdk-checkpoint", source=source, subjectSha256=digest(encode(proof)), native=dict(
            artifactId=3000+row.wave, artifactSha256=digest(encode(spec)), runId=self.producer["runId"],
            runAttempt=1, signerCommit=self.policy["issuerCommit"], sourceCommit=self.revision))
        checkpoint.checkpoint_selection(self.policy, output)
        self.checkpoints[row.wave] = encode(output).decode().strip()
        if row.wave == 14:
            self.assertEqual(len(self.caps[14].completed_phases()), 108)
            self.assertEqual(90, len(self.caps[14].check_request(self.initial)))
            checkpoint._require_core14_coverage({"envelope": {"recipe": spec, "completion": proof}})
            core = next(v for v in self.request["availableObjects"]
                        if v["component"] == "sdk-core" and v["phase"] == "metadata")
            with self.assertRaises(ValueError):
                self.caps[14].envelope(dict(core, objectSha256="sha256:" + "e" * 64))
            with self.assertRaises(ValueError):
                self.caps[14].envelope(core, encode(self.receipts[products._identity(core)]) + b"x")

    def forward(self, row, selection):
        stage = row.stage
        needs = {row.predecessor: job("success", **self.loc), row.workers: job("success"),
                 row.collector: job("success", wave_failed="false", artifact_id=str(2000+row.wave),
                                    artifact_digest=digest(encode(self.result)))}
        needs.setdefault(row.election, job("success"))["outputs"].update(
            sdk_workers_required="true", sdk_matrix=selection["sdk_matrix"])
        if row.wave == 9:
            needs.update({"plan": job("success", native_ios_worker_ready="false"), "sdk-ios-validation-native": job(),
                "sdk-ios-validation-outcome": job("success", signing_required="true", all_failed="false"),
                "sdk-apple-signing-prepare": job("success"), "sdk-apple-validation-attestation": job("success")})
        self.loc = route.select_native_state(needs, stage=stage)
        if row.wave in (9,10,11,13):
            needs[row.workers]["result"] = "cancelled"
            for n in (1,2):
                needs[f"{row.workers}-retry-{n}"] = job("success")
                self.assertEqual(self.loc, route.select_native_state(needs, stage=stage))
                if n == 1:
                    needs[f"{row.workers}-retry-1"]["result"] = "cancelled"
        outputs = dict(self.loc)
        if row.wave in (11,17,18) or (self.checkpoint14 and row.wave == 14):
            needs[f"sdk-checkpoint-{row.wave}"] = job("success", checkpoint=self.checkpoints[row.wave])
            outputs["checkpoint"] = route.select_checkpoint_output(needs, self.checkpoints.get(row.wave-1, ""),
                                                                    stage=stage, enabled=True)
        name = row.parent or {8:"sdk-native-result",9:"sdk-ios-validation-result",10:"sdk-ios-metadata-result"}[row.wave]
        self.needs[name] = job("success", **outputs)
