"""SDK caller composition; mocked upload capture does not establish CI authority."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ci import sdk_handoff as caller
from products.inventory import canonical_json_bytes, regular_file_inventory, snapshot_regular_tree
from products.signatures import generate_development_key


def captured_fixture(plan, destination, original):
    snapshot_regular_tree(original, destination / "original", allow_empty=True)
    (destination / "plan").mkdir()
    (destination / "plan/impact-plan.json").write_bytes(plan.read_bytes())
    (destination / "transport.zip").write_bytes(b"synthetic captured upload\x00\xff")
    (destination / "capture-transport.json").write_bytes(b'{"synthetic":true}\n')


class SdkHandoffTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sdk-handoff-test-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.repository = self.work / "repository"
        versions = self.repository / "gradle/release/versions"
        versions.mkdir(parents=True)
        (versions / "sdk.txt").write_bytes(b"0.2.0\n")
        (versions.parent / "sdk-default-runtime.txt").write_bytes(b"0.2.0\n")
        (versions.parent / "sdk-runtime-compatibility.json").write_bytes(canonical_json_bytes({
            "compatibleReleaseRange": ">=0.2.0 <0.4.0",
            "compatibleRuntimeCompatibilityRange": ">=0.2.0 <0.3.0"}))
        for args in (("init", "-q"), ("add", "gradle"),
                     ("-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                      "commit", "-qm", "synthetic policy")):
            subprocess.run(["git", *args], cwd=self.repository, check=True, capture_output=True)
        self.revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repository,
                                      check=True, capture_output=True, text=True).stdout.strip()
        _, public, metadata = generate_development_key(self.work / "key")
        self.keys = self.work / "policy/keys"
        self.keys.mkdir(parents=True)
        (self.keys / f"{metadata['keyId']}.pub").write_bytes(public.read_bytes())
        self.keyring = self.keys.parent / "product-signing-keys.json"
        self.keyring.write_bytes(canonical_json_bytes({"schemaVersion": 1, "trustDomain": "release",
            **{name: metadata[name] for name in ("algorithm", "namespace")},
            "activeKey": {name: metadata[name] for name in ("keyId", "fingerprint")}, "retiredKeys": []}))
        self.plan = self.work / "impact-plan.json"
        self.plan.write_bytes(b'{"synthetic-plan":true}\n')
        self.original = self.work / "original"
        self.original.mkdir()
        (self.original / "empty.log").write_bytes(b"")
        (self.original / "raw.bin").write_bytes(b"original\x00\xff")
        self.output = self.work / "output"
        self.options = dict(artifact_id=42, artifact_sha256="sha256:" + "a" * 64,
            trusted_workflow_sha="b" * 40, expected_build_key="sha256:" + "c" * 64,
            expected_metadata_receipt_sha256="sha256:" + "d" * 64,
            sdk_version="0.2.0", compatible_release_range=">=0.2.0 <0.4.0",
            compatible_runtime_compatibility_range=">=0.2.0 <0.3.0", keyring=self.keyring,
            keys_directory=self.keys, selection_repository_root=self.repository, selection_revision=self.revision,
            repository_root=self.repository, environ={"RUN": "fixture"}, token="synthetic-token")
        self.calls = []

    def capture(self, plan, destination, **arguments):
        self.calls.append("capture")
        self.assertEqual(self.plan, plan)
        self.assertEqual({name: self.options[name] for name in (
            "artifact_id", "artifact_sha256", "trusted_workflow_sha", "expected_build_key",
            "expected_metadata_receipt_sha256", "repository_root", "environ", "token")}
            | ({"original_producer": self.options["original_producer"]}
               if "original_producer" in self.options else {}), arguments)
        captured_fixture(plan, destination, self.original)

    def bridge(self, original, destination, **arguments):
        self.calls.append("bridge")
        self.assertEqual(["capture", "bridge"], self.calls)
        self.assertEqual(regular_file_inventory(self.original, allow_empty=True),
                         regular_file_inventory(original, allow_empty=True))
        for name in ("expected_build_key", "expected_metadata_receipt_sha256", "sdk_version",
                     "compatible_release_range", "compatible_runtime_compatibility_range",
                     "selection_repository_root", "selection_revision"):
            self.assertEqual(self.options[name], arguments[name])
        if "expected_contract_payload_sha256" in self.options:
            self.assertEqual(self.options["expected_contract_payload_sha256"], arguments["expected_contract_payload_sha256"])
        else:
            self.assertNotIn("expected_contract_payload_sha256", arguments)
        self.assertNotEqual(self.keyring, arguments["keyring"])
        self.assertEqual(self.keyring.read_bytes(), arguments["keyring"].read_bytes())
        snapshot_regular_tree(original, destination / "runtime-release", allow_empty=True)
        (destination / "sdk-inputs").mkdir()
        (destination / "sdk-inputs/request.json").write_bytes(b'{"synthetic-sdk":true}\n')
        self.assertFalse(self.output.exists())
        return {"inventory": "explicitly mocked bridge result"}

    def test_retained_original_producer_is_forwarded_without_changing_original_bytes(self):
        self.options["original_producer"] = {"runId": 3, "runAttempt": 1}
        before = regular_file_inventory(self.original, allow_empty=True)
        self.invoke()
        self.assertEqual(before, regular_file_inventory(self.original, allow_empty=True))

    def invoke(self, *, capture=None, bridge=None):
        with patch.object(caller.product_reuse, "capture_runtime_aggregate_release_upload",
                          side_effect=capture or self.capture), \
                patch.object(caller, "stage_protected_runtime_sdk_inputs", side_effect=bridge or self.bridge):
            return caller.capture_sdk_handoff(self.plan, self.output, **self.options)

    def test_exact_capture_then_bridge_publishes_one_original_history_and_nonempty_sdk_tree(self):
        before = regular_file_inventory(self.original, allow_empty=True)
        result = self.invoke()
        self.assertEqual(["capture", "bridge"], self.calls)
        self.assertEqual({"runtime-capture", "sdk-inputs"}, {path.name for path in self.output.iterdir()})
        self.assertEqual(before, regular_file_inventory(self.output / "runtime-capture/original", allow_empty=True))
        self.assertEqual(before, regular_file_inventory(self.original, allow_empty=True))
        self.assertEqual(self.plan.read_bytes(), (self.output / "runtime-capture/plan/impact-plan.json").read_bytes())
        self.assertFalse((self.output / "runtime-capture/transport.zip").exists())
        self.assertEqual({"inventory": "explicitly mocked bridge result"}, result)

    def test_reference_handoff_keeps_exact_original_inventory_without_copying_history(self):
        import json
        from runtime_reference_transport import SDK_REFERENCE_NAME, validate_sdk_runtime_reference
        self.options['reference_runtime'] = True
        producer = dict(repository='codex-agent-labs/codex-agent', workflowPath='.github/workflows/ci.yml',
            commit='a' * 40, tree='b' * 40, event='pull_request', runId=7, runAttempt=1, pullRequest=31)
        def captured(plan, destination, **kwargs):
            captured_fixture(plan, destination, self.original)
            (destination / 'capture-transport.json').write_bytes(canonical_json_bytes(dict(
                artifact=dict(id=self.options['artifact_id'], digest=self.options['artifact_sha256']),
                captureProducer=producer, aggregateBuildKey=self.options['expected_build_key'],
                aggregateReceiptSha256=self.options['expected_metadata_receipt_sha256'])))
        with patch.object(caller.product_reuse, 'capture_runtime_aggregate_release_upload', side_effect=captured), \
                patch.object(caller, 'stage_protected_runtime_sdk_inputs', side_effect=lambda *a, **kw:
                    (self.calls.append('capture'), self.bridge(*a, **kw))[1]):
            caller.capture_sdk_handoff(self.plan, self.output, **self.options)
        value = validate_sdk_runtime_reference(json.loads((self.output / SDK_REFERENCE_NAME).read_bytes()))
        self.assertFalse((self.output / 'runtime-capture/original').exists())
        prefix = 'runtime-capture/original/'
        self.assertEqual(regular_file_inventory(self.original, allow_empty=True),
            [{**row, 'relativePath': row['relativePath'].removeprefix(prefix)} for row in value['inventory']
             if row['relativePath'].startswith(prefix)])
        self.assertEqual(producer, value['source']['producer'])
        self.assertEqual(self.options['artifact_sha256'], value['source']['artifactSha256'])

    def test_capture_or_full_bridge_failure_never_publishes(self):
        for failure in ("capture", "bridge"):
            self.calls.clear()
            with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, "rejected"):
                self.invoke(**{failure: ValueError("rejected")})
            self.assertFalse(self.output.exists())

    def test_changed_forwarded_original_rejects_before_publication(self):
        snapshot = caller.snapshot_regular_tree
        def changed(source, destination, **kwargs):
            snapshot(source, destination, **kwargs)
            if destination.name == "original":
                (destination / "raw.bin").write_bytes(b"changed forwarded original")
        with patch.object(caller, "snapshot_regular_tree", side_effect=changed), \
                self.assertRaisesRegex(ValueError, "changed before publication"):
            self.invoke()
        self.assertFalse(self.output.exists())

    def test_optional_contract_payload_digest_forwarded_only_to_full_bridge(self):
        self.options["expected_contract_payload_sha256"] = "sha256:" + "e" * 64
        self.invoke()
        self.assertEqual(["capture", "bridge"], self.calls)

    def test_malformed_optional_contract_payload_rejects_before_upload_capture(self):
        self.options["expected_contract_payload_sha256"] = "not-a-digest"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.invoke()
        self.assertEqual([], self.calls)
        self.assertFalse(self.output.exists())

    def test_caller_cannot_widen_original_git_range_before_capture(self):
        for field in ("compatible_release_range", "compatible_runtime_compatibility_range"):
            original = self.options[field]
            self.options[field] = ">=0.2.0 <0.9.0"
            try:
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.invoke()
                self.assertEqual([], self.calls)
                self.assertFalse(self.output.exists())
            finally:
                self.options[field] = original

    def test_late_original_plan_capture_or_public_policy_mutation_rejects(self):
        for target in ("plan", "capture", "policy"):
            self.calls.clear()
            plan_bytes, policy_bytes = self.plan.read_bytes(), self.keyring.read_bytes()

            def mutate(original, destination, **arguments):
                result = self.bridge(original, destination, **arguments)
                path = {"plan": self.plan, "capture": original / "raw.bin", "policy": self.keyring}[target]
                path.write_bytes(path.read_bytes() + b"mutation\n")
                return result

            try:
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "changed before publication"):
                    self.invoke(bridge=mutate)
                self.assertFalse(self.output.exists())
            finally:
                self.plan.write_bytes(plan_bytes)
                self.keyring.write_bytes(policy_bytes)

    def test_output_overlap_and_existing_or_symbolic_destination_reject_before_capture(self):
        original_output = self.output
        self.output.mkdir()
        sentinel = self.output / "sentinel"
        sentinel.write_bytes(b"keep\n")
        alias = self.work / "alias"
        alias.symlink_to(self.repository, target_is_directory=True)
        before = regular_file_inventory(self.repository, allow_empty=True)
        for output in (original_output, self.repository / "build/handoff", alias / "handoff"):
            self.output = output
            with self.subTest(output=output), self.assertRaises(ValueError):
                self.invoke()
            self.assertEqual([], self.calls)
        self.assertEqual(b"keep\n", sentinel.read_bytes())
        self.assertEqual(before, regular_file_inventory(self.repository, allow_empty=True))

    def test_cli_requires_and_forwards_every_explicit_caller_policy_field(self):
        options = {name: value for name, value in self.options.items() if name not in {"environ", "token"}}
        argv = ["--plan", str(self.plan), "--destination", str(self.output)]
        for name, value in options.items():
            argv.extend(("--" + name.replace("_", "-"), str(value)))
        with patch.dict(os.environ, {"GITHUB_TOKEN": "caller-token"}, clear=True), \
                patch.object(caller, "capture_sdk_handoff") as capture:
            self.assertEqual(0, caller.main(argv))
            capture.assert_called_once_with(self.plan, self.output, **options,
                                           environ=os.environ, token="caller-token")
        digest = "sha256:" + "e" * 64
        with patch.object(caller, "capture_sdk_handoff") as capture:
            self.assertEqual(0, caller.main([*argv, "--expected-contract-payload-sha256", digest]))
            self.assertEqual(digest, capture.call_args.kwargs["expected_contract_payload_sha256"])
        with patch.object(caller, "capture_sdk_handoff") as capture, self.assertRaises(SystemExit):
            caller.main([*argv, "--expected-contract-payload-sha256", "not-a-digest"])
        capture.assert_not_called()
        for flag in ("--expected-metadata-receipt-sha256", "--compatible-release-range", "--selection-revision"):
            position = argv.index(flag)
            with self.subTest(flag=flag), patch.object(caller, "capture_sdk_handoff") as capture, \
                    self.assertRaises(SystemExit):
                caller.main(argv[:position] + argv[position + 2:])
            capture.assert_not_called()


class SignedSdkHandoffCompositionTest(unittest.TestCase):
    def test_real_signed_adapter_and_s858_follow_the_single_mocked_upload_capture(self):
        from ci.tests import test_sdk_protected_runtime as fixture
        source = fixture.SdkProtectedRuntimeTest
        source.setUpClass()
        self.addCleanup(source.doClassCleanups)
        with tempfile.TemporaryDirectory(prefix="signed-sdk-handoff-") as temporary:
            work = Path(temporary).resolve()
            plan = work / "impact-plan.json"
            plan.write_bytes(b'{"synthetic-current-plan":true}\n')
            output = work / "output"
            before = regular_file_inventory(source.retained, allow_empty=True)

            def capture(plan_path, destination, **arguments):
                self.assertEqual(source.key, arguments["expected_build_key"])
                self.assertEqual(source.digest, arguments["expected_metadata_receipt_sha256"])
                captured_fixture(plan_path, destination, source.retained)
                import json
                producer = json.loads((source.retained / 'caller.json').read_bytes())['transportProducer']
                (destination / 'capture-transport.json').write_bytes(canonical_json_bytes(dict(
                    artifact=dict(id=42, digest='sha256:' + 'a' * 64), captureProducer=producer,
                    aggregateBuildKey=source.key, aggregateReceiptSha256=source.digest)))

            with patch.object(caller.product_reuse, "capture_runtime_aggregate_release_upload", side_effect=capture), \
                    patch("reuse.api_request", side_effect=AssertionError("unexpected network")), \
                    patch("products.runtime_aggregate.sign_manifest", side_effect=AssertionError("unexpected signing")):
                caller.capture_sdk_handoff(plan, output, artifact_id=42, artifact_sha256="sha256:" + "a" * 64,
                    trusted_workflow_sha="b" * 40, expected_build_key=source.key,
                    expected_metadata_receipt_sha256=source.digest, sdk_version="0.2.9",
                    compatible_release_range=">=0.2.0 <0.3.0", compatible_runtime_compatibility_range=">=0.2.0 <0.3.0",
                    keyring=source.keyring, keys_directory=source.keys, selection_repository_root=source.selection,
                    selection_revision=source.revision, repository_root=source.source.source.repository,
                    environ={}, token="synthetic-token", expected_contract_payload_sha256=source.contract_payload_digest,
                    reference_runtime=True)
            self.assertEqual(before, regular_file_inventory(source.retained, allow_empty=True))
            import json
            from runtime_reference_transport import SDK_REFERENCE_NAME, validate_sdk_runtime_reference
            value = validate_sdk_runtime_reference(json.loads((output / SDK_REFERENCE_NAME).read_bytes()))
            prefix = 'runtime-capture/original/'
            self.assertEqual(before, [{**row, 'relativePath': row['relativePath'].removeprefix(prefix)}
                for row in value['inventory'] if row['relativePath'].startswith(prefix)])
            self.assertFalse((output / 'runtime-capture/original').exists())
            self.assertTrue((output / "sdk-inputs/sdk-compatibility-request.json").is_file())


class ReleasedDefaultSdkHandoffCliTest(unittest.TestCase):
    """Parser/controller composition only; authenticated replay is not mocked into a proof."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sdk-released-default-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.paths = {name: self.root / name for name in (
            "plan", "discovery-root", "destination", "keyring", "keys-directory", "repository-root")}
        self.argv = ["released-default"]
        for name, path in self.paths.items():
            self.argv.extend((f"--{name}", str(path)))

    def test_released_default_dispatch_forwards_only_replay_paths_and_original_tooling(self):
        state, tooling = self.root / "state", self.root / "tooling.json"
        policy = {"syntheticControllerPolicy": True}
        tooling.write_bytes(canonical_json_bytes(policy))
        argv = [*self.argv, "--state-root", str(state), "--sdk-validation-tooling", str(tooling)]
        with patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                patch.object(caller, "capture_sdk_handoff", side_effect=AssertionError("released replay captured upload")), \
                patch.object(caller.sys, "argv", ["sdk_handoff.py", *argv]):
            self.assertEqual(0, caller.main())
            materialize.assert_called_once_with(self.paths["plan"], self.paths["discovery-root"], state,
                self.paths["destination"], keyring=self.paths["keyring"], keys_directory=self.paths["keys-directory"],
                repository_root=self.paths["repository-root"], environ=os.environ, sdk_validation_tooling=policy)
        self.assertEqual(canonical_json_bytes(policy), tooling.read_bytes())

    def test_released_default_optional_state_and_tooling_keep_existing_controller_defaults(self):
        with patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize:
            self.assertEqual(0, caller.main(self.argv))
            self.assertIsNone(materialize.call_args.args[2])
            self.assertIsNone(materialize.call_args.kwargs["sdk_validation_tooling"])
            self.assertNotIn("sdk_apple_validation_policy", materialize.call_args.kwargs)
            self.assertNotIn("token", materialize.call_args.kwargs)

    def test_released_default_reads_external_apple_policy_only_for_replay(self):
        path = self.root / "caller-apple-policy.json"
        policy = {"fixture": "independently supplied Apple policy"}
        raw = canonical_json_bytes(policy)
        path.write_bytes(raw)
        with patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                patch.object(caller, "capture_sdk_handoff", side_effect=AssertionError("replay must not capture")) as capture:
            self.assertEqual(0, caller.main([*self.argv, "--sdk-apple-validation-policy", str(path)]))
            materialize.assert_called_once_with(self.paths["plan"], self.paths["discovery-root"], None,
                self.paths["destination"], keyring=self.paths["keyring"], keys_directory=self.paths["keys-directory"],
                repository_root=self.paths["repository-root"], environ=os.environ, sdk_validation_tooling=None,
                sdk_apple_validation_policy=policy)
            capture.assert_not_called()
        self.assertEqual(raw, path.read_bytes())
        self.assertFalse(self.paths["destination"].exists())

    def test_released_default_rejects_malformed_apple_policy_before_replay(self):
        path = self.root / "caller-apple-policy.json"
        for raw in (b"[]\n", b'{"duplicate":1,"duplicate":2}\n', b'{ "noncanonical": true }\n'):
            path.write_bytes(raw)
            with self.subTest(raw=raw), patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                    patch.object(caller, "capture_sdk_handoff") as capture, self.assertRaises(SystemExit) as error:
                caller.main([*self.argv, "--sdk-apple-validation-policy", str(path)])
            self.assertEqual(2, error.exception.code)
            materialize.assert_not_called()
            capture.assert_not_called()
        self.assertFalse(self.paths["destination"].exists())

    def test_released_default_required_paths_and_override_flags_reject_before_controller(self):
        for name in self.paths:
            offset = self.argv.index(f"--{name}")
            with self.subTest(missing=name), \
                    patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                    self.assertRaises(SystemExit):
                caller.main(self.argv[:offset] + self.argv[offset + 2:])
            materialize.assert_not_called()
        for flag in ("--compatible-release-range", "--sdk-version", "--expected-contract-payload-sha256", "--artifact-id"):
            with self.subTest(override=flag), \
                    patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                    self.assertRaises(SystemExit):
                caller.main([*self.argv, flag, "caller-override"])
            materialize.assert_not_called()

    def test_released_default_malformed_tooling_and_replay_failure_return_cli_error(self):
        tooling = self.root / "tooling.json"
        tooling.write_bytes(b'{"duplicate":1,"duplicate":2}\n')
        with patch.object(caller.product_reuse, "materialize_sdk_default_inputs") as materialize, \
                self.assertRaises(SystemExit):
            caller.main([*self.argv, "--sdk-validation-tooling", str(tooling)])
        materialize.assert_not_called()
        with patch.object(caller.product_reuse, "materialize_sdk_default_inputs",
                          side_effect=ValueError("original replay mismatch")), self.assertRaises(SystemExit) as failure:
            caller.main(self.argv)
        self.assertEqual(2, failure.exception.code)
        self.assertFalse(self.paths["destination"].exists())


from contextlib import contextmanager
from copy import deepcopy
import json
from ci.tests import test_runtime_aggregate_upload as retained_fixture
from products.inventory import sha256_bytes
from runtime_reference_transport import SDK_REFERENCE_NAME, validate_sdk_runtime_reference


class RetainedSdkTransportTest(unittest.TestCase):
    archive = retained_fixture.RuntimeAggregateUploadTest.archive

    def setUp(self):
        retained_fixture.RuntimeAggregateUploadTest.setUp(self)
        self.runtime_artifact = {**deepcopy(self.artifact), 'id':702,'digest':'sha256:'+'e'*64,
            'size_in_bytes':123456,'archive_download_url':self.artifact['archive_download_url'].replace('701','702')}
        self.jobs.append({**deepcopy(self.jobs[0]),'id':82})
        self.jobs[0]['name'] = 'product-validation / sdk-inputs'
        self.artifact['name'] = f"codex-agent-sdk-inputs-{self.producer['tree']}-attempt-2"
        self.old_plan = deepcopy(self.plan)
        self.current_plan = {**self.plan,'validationCommit':'d'*40,'validationTree':'e'*40}
        self.plan_path.write_bytes(canonical_json_bytes(self.current_plan))
        sdk = {'sdk-inputs/runtime-receipt.json':canonical_json_bytes(self.receipt),
               'sdk-inputs/input.dat':b'original SDK bytes'}
        inventory = dict(schemaVersion=1,kind='sdk-inputs',files=sorted([
            dict(relativePath=k.removeprefix('sdk-inputs/'),bytes=len(v),sha256=sha256_bytes(v))
            for k,v in sdk.items()],key=lambda r:r['relativePath']))
        sdk['sdk-inputs/sdk-inputs-inventory.json'] = canonical_json_bytes(inventory)
        self.transport = dict(artifact=self.runtime_artifact,captureProducer=self.producer,observed=[],
            aggregateBuildKey=self.key,aggregateReceiptSha256=self.digest)
        self.files = {**sdk,'runtime-capture/plan/impact-plan.json':canonical_json_bytes(self.old_plan),
            'runtime-capture/capture-transport.json':canonical_json_bytes(self.transport),
            'runtime-capture/original/history.bin':b'must not extract this Runtime history'}
        self.archive()
        _, public, signing = generate_development_key(self.work / 'retained-policy-key')
        self.keys = self.work / 'keys'; self.keys.mkdir()
        (self.keys / (signing['keyId'] + '.pub')).write_bytes(public.read_bytes())
        self.keyring = self.work / 'keyring.json'
        self.keyring.write_bytes(canonical_json_bytes(dict(schemaVersion=1, trustDomain='release',
            algorithm=signing['algorithm'], namespace=signing['namespace'], retiredKeys=[],
            activeKey={name: signing[name] for name in ('keyId', 'fingerprint')})))
        self.options = dict(sdk_inputs_source=dict(artifactId=701,artifactSha256=self.artifact['digest'],
            producer=deepcopy(self.producer),workflowSha=self.pin),artifact_id=702,
            artifact_sha256=self.runtime_artifact['digest'],trusted_workflow_sha=self.pin,
            expected_build_key=self.key,expected_metadata_receipt_sha256=self.digest,
            sdk_version='0.8.0',compatible_release_range='>=0.8.0 <0.9.0',
            compatible_runtime_compatibility_range='>=0.8.0 <0.9.0',keyring=self.keyring,
            keys_directory=self.keys,selection_repository_root=self.root,
            selection_revision=self.current_plan['validationCommit'],repository_root=self.root,
            environ={'GITHUB_RUN_ID':'72','GITHUB_RUN_ATTEMPT':'1'},token='synthetic-token',
            expected_contract_payload_sha256='sha256:'+'f'*64,original_producer=deepcopy(self.producer))
        self.requests=[]

    def api(self,url,token):
        self.requests.append(url)
        if url.endswith('/actions/artifacts/702'):
            return json.dumps(self.runtime_artifact).encode()
        return retained_fixture.RuntimeAggregateUploadTest.api(self,url,token)

    @contextmanager
    def signed(self,root,**kwargs):
        self.assertFalse((root.parent/'runtime-capture/original').exists())
        yield dict(directory=root,arguments={'runtime_metadata_receipt':root/'runtime-receipt.json'})

    def download(self,artifact,token,destination,**kwargs):
        if hasattr(self,'archive_path'):
            import shutil
            shutil.copyfile(self.archive_path,destination)
        else:
            Path(destination).write_bytes(self.raw)

    def call(self,**changes):
        def plan(path,root,**kwargs):
            expected = self.old_plan if 'expected_revision' in kwargs else self.current_plan
            if 'expected_revision' in kwargs:
                self.assertEqual(self.producer['commit'],kwargs['expected_revision'])
            if path.read_bytes() != canonical_json_bytes(expected):
                raise ValueError('original plan bytes differ')
            return deepcopy(expected)
        with patch.object(caller.product_reuse,'_validate_plan',side_effect=plan), \
                patch.object(caller,'_ensure_observed_sdk_commit') as ensure_commit, \
                patch('reuse.api_request',side_effect=self.api), \
                patch.object(caller.product_reuse,'download_artifact_to_file',
                    side_effect=self.download), \
                patch('runtime_reference_archive.download_archive',side_effect=self.download), \
                patch.object(caller,'read_sdk_release_selection',return_value={'sdkVersion':'0.8.0'}), \
                patch.object(caller,'require_sdk_runtime_compatibility_policy'), \
                patch('products.sdk_inputs_verification.verified_sdk_inputs',side_effect=self.signed), \
                patch.object(caller.product_reuse,'capture_runtime_aggregate_release_upload',
                    side_effect=AssertionError('Expanded Runtime history')):
            return caller.capture_reused_sdk_handoff(self.plan_path,self.output,**{**self.options,**changes})

    def test_immutable_commit_fetch_skips_present_objects_and_keeps_credentials_out_of_command(self):
        from types import SimpleNamespace
        identities = [b'caller-head', self.producer['commit'].encode(),
                      self.producer['tree'].encode(), b'caller-head']
        with patch('subprocess.check_output', side_effect=identities), \
                patch('subprocess.run',return_value=SimpleNamespace(returncode=0)) as run:
            caller._ensure_observed_sdk_commit(self.root,self.producer,'synthetic-secret')
        self.assertEqual(1,run.call_count)
        with patch('subprocess.check_output', side_effect=identities), \
                patch('subprocess.run',side_effect=[SimpleNamespace(returncode=1),SimpleNamespace(returncode=0)]) as run:
            caller._ensure_observed_sdk_commit(self.root,self.producer,'synthetic-secret')
        command=run.call_args.args[0]
        self.assertEqual(self.producer['commit'],command[-1])
        self.assertIn('--no-write-fetch-head',command)
        self.assertNotIn('synthetic-secret',' '.join(command))
        self.assertNotIn('--depth',command)
        self.assertNotIn('checkout',command)
        self.assertIn('Authorization: Basic ',run.call_args.kwargs['env']['GIT_CONFIG_VALUE_0'])

    def test_original_git_retries_only_the_pinned_fetch_after_transport_loss(self):
        absent = subprocess.CompletedProcess([], 1)
        head, commit, tree = b'caller-head', self.producer['commit'].encode(), self.producer['tree'].encode()
        with patch('subprocess.check_output', side_effect=[head, commit, tree, head]), \
                patch('subprocess.run', side_effect=[absent, subprocess.TimeoutExpired('fetch', 120),
                     subprocess.CompletedProcess([], 0)]) as run, patch('time.sleep') as wait:
            caller._ensure_observed_sdk_commit(self.root, self.producer, 'synthetic-secret')
        wait.assert_called_once_with(5)
        self.assertEqual(run.call_args_list[1], run.call_args_list[2])
        self.assertEqual(self.producer['commit'], run.call_args.args[0][-1])
        denied = subprocess.CalledProcessError(128, 'fetch', stderr=b'authentication failed')
        with patch('subprocess.check_output', return_value=head), \
                patch('subprocess.run', side_effect=[absent, denied]) as run, patch('time.sleep') as wait, \
                self.assertRaisesRegex(ValueError, 'Cannot fetch'):
            caller._ensure_observed_sdk_commit(self.root, self.producer, 'synthetic-secret')
        wait.assert_not_called()
        self.assertEqual(2, run.call_count)

    def test_original_git_requires_exact_tree_and_unchanged_head_even_when_present(self):
        from types import SimpleNamespace
        for tree, head in ((b'wrong-tree', b'caller-head'),
                           (self.producer['tree'].encode(), b'changed-head')):
            with self.subTest(tree=tree, head=head), \
                    patch('subprocess.run', return_value=SimpleNamespace(returncode=0)), \
                    patch('subprocess.check_output', side_effect=[b'caller-head',
                        self.producer['commit'].encode(), tree, head]), \
                    self.assertRaisesRegex(ValueError, 'identity or caller HEAD changed'):
                caller._ensure_observed_sdk_commit(self.root, self.producer, 'synthetic-secret')
        with patch('subprocess.run') as run, self.assertRaisesRegex(ValueError, 'repository/workflow'):
            caller._ensure_observed_sdk_commit(self.root, {**self.producer,
                'repository': 'untrusted/fork'}, 'synthetic-secret')
        run.assert_not_called()

    def test_legacy_and_reference_bundles_retain_original_plan_with_new_consumer_binding(self):
        for thin in (False,True):
            with self.subTest(thin=thin):
                if thin:
                    inventory=sorted([dict(relativePath=k,bytes=len(v),sha256=sha256_bytes(v))
                        for k,v in self.files.items()],key=lambda row:row['relativePath'])
                    del self.files['runtime-capture/original/history.bin']
                    source=dict(artifactId=702,artifactSha256=self.runtime_artifact['digest'],producer=self.producer,
                        workflowSha=self.pin,buildKey=self.key,metadataReceiptSha256=self.digest)
                    self.files[SDK_REFERENCE_NAME]=canonical_json_bytes(validate_sdk_runtime_reference(
                        dict(schemaVersion=1,source=source,inventory=inventory)))
                    self.archive();self.options['sdk_inputs_source']['artifactSha256']=self.artifact['digest']
                    self.output=self.work/'thin-output'
                result=self.call()
                self.assertEqual('sdk-inputs',result['inventory']['kind'])
                self.assertFalse((self.output/'runtime-capture/original').exists())
                self.assertEqual(canonical_json_bytes(self.current_plan),
                    (self.output/'runtime-capture/plan/impact-plan.json').read_bytes())
                self.assertEqual(canonical_json_bytes(self.old_plan),
                    (self.output/'runtime-capture/sdk-input-origin/impact-plan.json').read_bytes())
                self.assertEqual(canonical_json_bytes(self.transport),
                    (self.output/'runtime-capture/sdk-input-origin/runtime-capture-transport.json').read_bytes())
                reference=json.loads((self.output/SDK_REFERENCE_NAME).read_bytes())
                self.assertEqual([r for r in reference['inventory'] if not r['relativePath'].startswith('runtime-capture/original/')],
                    regular_file_inventory(self.output,excluded_paths=(SDK_REFERENCE_NAME,)))

    def test_failed_or_wrong_source_and_runtime_fail_closed(self):
        baseline=deepcopy((self.jobs,self.artifact,self.runtime_artifact,self.options))
        for case in ('sdk-job','runtime-job','sdk-window','runtime-window','source-pin','future-source','runtime-identity'):
            self.jobs,self.artifact,self.runtime_artifact,self.options=deepcopy(baseline)
            if case=='sdk-job':self.jobs[0]['conclusion']='failure'
            elif case=='runtime-job':self.jobs[1]['conclusion']='failure'
            elif case=='sdk-window':self.artifact['created_at']='2026-09-11T11:00:00Z'
            elif case=='runtime-window':self.runtime_artifact['created_at']='2026-09-11T11:00:00Z'
            elif case=='source-pin':self.options['sdk_inputs_source']['workflowSha']='e'*40
            elif case=='future-source':self.options['sdk_inputs_source']['producer']['runId']=72
            elif case=='runtime-identity':self.options['expected_build_key']='sha256:'+'0'*64
            with self.subTest(case=case),self.assertRaises(ValueError):self.call()
            self.assertFalse(self.output.exists())

    def test_complete_archive_digest_and_original_plan_are_mandatory(self):
        original=self.raw
        self.raw=original+b'changed'
        with self.assertRaises(ValueError):self.call()
        self.assertFalse(self.output.exists())
        self.raw=original
        self.files['runtime-capture/plan/impact-plan.json']=canonical_json_bytes(self.current_plan)
        self.archive();self.options['sdk_inputs_source']['artifactSha256']=self.artifact['digest']
        with self.assertRaisesRegex(ValueError,'original plan bytes differ'):self.call()
        self.assertFalse(self.output.exists())


class OwnerPinnedRetainedSdkTransportTest(RetainedSdkTransportTest):
    """T4c: a PR-37 consumer of the owner-pinned PR-31 SDK input/Runtime pair (S22 sdk-parity)."""

    # Only the owner-pinned cases run here; the inherited fixture cases run once above.
    test_immutable_commit_fetch_skips_present_objects_and_keeps_credentials_out_of_command = None
    test_original_git_requires_exact_tree_and_unchanged_head_even_when_present = None
    test_legacy_and_reference_bundles_retain_original_plan_with_new_consumer_binding = None
    test_failed_or_wrong_source_and_runtime_fail_closed = None
    test_complete_archive_digest_and_original_plan_are_mandatory = None

    def setUp(self):
        super().setUp()
        self.runtime_source = dict(artifactId=702, artifactSha256=self.runtime_artifact['digest'],
            producer=deepcopy(self.producer), workflowSha=self.pin, buildKey=self.key,
            metadataReceiptSha256=self.digest)

    def capability(self, source=None, runtime=None, spec=None, phases=None):
        """A native capability; only its spec and SDK proof are stubbed.

        pinned_sdk_input_pairs, check_consumer and the admitted scope are the
        real CompletedFrozenReuse methods.
        """
        import reuse_qualification as qualification
        cap = object.__new__(qualification.CompletedFrozenReuse)
        for name in ('_checkpoint', '_consumer_scope', '_eligible'):
            object.__setattr__(cap, name, None)
        pinned = dict(source=deepcopy(self.options['sdk_inputs_source']) if source is None else source,
                      runtimeSource=deepcopy(self.runtime_source) if runtime is None else runtime)
        self.enterContext(patch.object(qualification.CompletedFrozenReuse, '_values',
                                       lambda _self: ({} if spec is None else spec, phases or {})))
        self.enterContext(patch.object(qualification.CompletedFrozenReuse, 'sdk_original',
                                       lambda _self: {'spec': {'sdkInputs': pinned}}))
        return cap

    def consume_pinned(self, runner=None, *, event='pull_request', pull_request=37, **changes):
        from ci.tests.runner_scope import pin_runner_scope
        pin_runner_scope(self, runner or {'GITHUB_REPOSITORY': self.producer['repository'],
            'GITHUB_EVENT_NAME': 'pull_request', 'GITHUB_REF': 'refs/pull/37/merge'})
        self.current_plan = {**self.current_plan, 'event': event, 'pullRequest': pull_request}
        self.plan_path.write_bytes(canonical_json_bytes(self.current_plan))
        if 'completed_frozen' not in changes:
            changes['completed_frozen'] = self.capability()
        return self.call(**changes)

    def test_pinned_pr31_pair_is_admitted_for_a_pr37_consumer(self):
        result = self.consume_pinned()
        self.assertEqual('sdk-inputs', result['inventory']['kind'])
        self.assertEqual(canonical_json_bytes(self.current_plan),
            (self.output/'runtime-capture/plan/impact-plan.json').read_bytes())
        self.assertEqual(canonical_json_bytes(self.old_plan),
            (self.output/'runtime-capture/sdk-input-origin/impact-plan.json').read_bytes())

    def test_pinned_pr31_pair_is_admitted_for_a_merge_queue_pr37_consumer(self):
        queue = {'GITHUB_REPOSITORY': self.producer['repository'], 'GITHUB_EVENT_NAME': 'merge_group',
                 'GITHUB_REF': 'refs/heads/gh-readonly-queue/main/pr-37-' + '0123456789abcdef' * 2 + '01234567'}
        self.assertEqual('sdk-inputs', self.consume_pinned(queue, event='merge_group')['inventory']['kind'])

    def test_requalified_runtime_and_reviewed_compatible_source_are_pinned_only_as_their_exact_pair(self):
        from products.registry import PhaseInstanceId
        historical = {**deepcopy(self.options['sdk_inputs_source']), 'artifactId': 699}
        signed = {name: self.runtime_source[name] for name in
                  ('artifactId', 'artifactSha256', 'producer', 'workflowSha')}
        aggregate = {'buildKey': self.key, 'receiptSha256': self.digest}
        spec = {'requalification': {'signedSource': signed}}
        phases = {PhaseInstanceId('runtime', 'runtime-aggregate', 'metadata', 'aggregate'): aggregate}
        compatible = deepcopy(self.options['sdk_inputs_source'])
        def reviewed(source, runtime):
            return compatible if (source, runtime) == (historical, self.runtime_source) else source
        with patch('sdk_workflow.retained_sdk_input_source', side_effect=reviewed):
            cap = self.capability(source=historical, runtime={**self.runtime_source, 'artifactId': 650},
                                  spec=spec, phases=phases)
            self.assertEqual('sdk-inputs', self.consume_pinned(completed_frozen=cap)['inventory']['kind'])
            # The reviewed replacement of any other pinned pair is not this source.
            self.output = self.work / 'unreviewed-output'
            with self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
                self.consume_pinned(completed_frozen=self.capability(
                    source={**historical, 'artifactId': 698}, runtime={**self.runtime_source, 'artifactId': 650},
                    spec=spec, phases=phases))
            self.assertFalse(self.output.exists())

    def test_without_the_capability_the_same_pr_rule_is_unchanged(self):
        for capability in (None, object()):
            with self.subTest(capability=capability), \
                    self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
                self.consume_pinned(completed_frozen=capability)
            self.assertFalse(self.output.exists())
        # Without a native SDK proof nothing is pinned.
        import reuse_qualification as qualification
        cap = self.capability()
        with patch.object(qualification.CompletedFrozenReuse, 'sdk_original', lambda _self: None), \
                self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
            self.consume_pinned(completed_frozen=cap)
        self.assertFalse(self.output.exists())

    def test_a_wrong_digest_or_source_is_rejected(self):
        cases = (
            dict(runtime={**self.runtime_source, 'metadataReceiptSha256': 'sha256:' + 'd' * 64}),
            dict(runtime={**self.runtime_source, 'artifactSha256': 'sha256:' + 'd' * 64}),
            dict(runtime={**self.runtime_source, 'buildKey': 'sha256:' + 'd' * 64}),
            dict(source={**self.options['sdk_inputs_source'], 'artifactSha256': 'sha256:' + 'd' * 64}),
            dict(source={**self.options['sdk_inputs_source'], 'workflowSha': 'e' * 40}),
        )
        for case in cases:
            with self.subTest(case=sorted(case)), \
                    self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
                self.consume_pinned(completed_frozen=self.capability(**case))
            self.assertFalse(self.output.exists())
        # The caller's own selection differs from the pinned receipt digest.
        with self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
            self.consume_pinned(expected_metadata_receipt_sha256='sha256:' + 'd' * 64)
        self.assertFalse(self.output.exists())

    def test_a_pinned_pair_matches_only_by_exact_json_types(self):
        # 702.0 == 702 in Python; the pin is compared as canonical JSON bytes, which forbid floats.
        with self.assertRaises(ValueError):
            self.consume_pinned(completed_frozen=self.capability(
                runtime={**self.runtime_source, 'artifactId': 702.0}))
        self.assertFalse(self.output.exists())

    def test_a_consumer_or_plan_outside_the_admitted_scope_is_rejected(self):
        # The runner is PR 37; a plan (and its consumer) for PR 38 is not its admitted scope.
        with self.assertRaisesRegex(ValueError, r'scope:consumer'):
            self.consume_pinned(pull_request=38)
        self.assertFalse(self.output.exists())
        queue = {'GITHUB_REPOSITORY': self.producer['repository'], 'GITHUB_EVENT_NAME': 'merge_group',
                 'GITHUB_REF': 'refs/heads/gh-readonly-queue/main/pr-37-' + '0123456789abcdef' * 2 + '01234567'}
        with self.assertRaisesRegex(ValueError, r'scope:consumer'):
            self.consume_pinned(queue, event='merge_group', pull_request=38)
        self.assertFalse(self.output.exists())

    def test_pinned_pair_keeps_repository_and_earlier_run_ordering(self):
        for environ in ({'GITHUB_RUN_ID': '71', 'GITHUB_RUN_ATTEMPT': '2'},
                        {'GITHUB_RUN_ID': '70', 'GITHUB_RUN_ATTEMPT': '9'}):
            with self.subTest(environ=environ), \
                    self.assertRaisesRegex(ValueError, 'earlier producer for this selection'):
                self.consume_pinned(environ=environ)
            self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
