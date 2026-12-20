"""Real original shards; mocked CI, Git/signature and semantic gate boundaries.

These prove composition and lifetime only, never real compiler/host admission.
"""

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ci import sdk_maven_original as original
from ci.tests.product_chain_support import write_receipt
from products.inventory import canonical_json_bytes, snapshot_regular_tree, write_canonical_json, sha256_file
from products.receipt import write_output_manifest
from products.restore import finalize_phase_object, verification_session


class MavenOriginalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(verification_session())
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "repository"
        self.root.mkdir()
        self.plan = self.root / "plan.json"
        self.plan.write_bytes(b"{}\n")
        self.producer = {"repository": "fixture/repository", "commit": "a" * 40, "tree": "b" * 40,
            "event": "pull_request", "workflowPath": ".github/workflows/product-validation.yml",
            "runId": 10, "runAttempt": 1, "pullRequest": 2}
        self.contracts = {phase: self.record("contract", "contract", phase, "common")
                          for phase in ("binary", "package", "validation", "metadata")}
        self.auth = self.base / "contract-proof"
        self.auth.mkdir()
        stem = "codex-agent-contract-0.8.7"
        self.evidence = {"stageRoot": str(self.contracts["metadata"]["stage"]),
            "phaseReceipt": str(self.contracts["metadata"]["receiptPath"]),
            "attestation": str(self.auth / (stem + ".attestation.json")),
            "attestationSignature": str(self.auth / (stem + ".attestation.sig")),
            "publicKey": str(self.auth / "public-key.pub"),
            "expectedTrustDomain": "release", "keyring": None, "keysDirectory": None}
        for name in ("attestation", "attestationSignature", "publicKey"):
            Path(self.evidence[name]).write_bytes(("mocked original " + name).encode())
        receipts = self.auth / "execution-closure/receipts"
        receipts.mkdir(parents=True)
        for phase, record in self.contracts.items():
            (receipts / (phase + ".json")).write_bytes(record["receiptPath"].read_bytes())
        self.keyring = self.base / "caller-ring.json"
        self.keyring.write_bytes(b"independent caller public policy")
        self.keys = self.base / "caller-keys"
        self.keys.mkdir()
        (self.keys / "public.pub").write_bytes(b"public key")
        self.archive = self.base / "runtime.tar.gz"
        self.archive.write_bytes(b"original Android pinned archive")
        self.context = {"repositoryRoot": "/old/checkout", "workerRoot": "/old/checkout/build/upload"}
        self.binary_context = {"repositoryRoot": "/old/checkout", "workerRoot": "/old/checkout/build/binary-upload"}
        self.events, self.exit_failure = [], False
        self.capture = self.enterContext(patch.object(original, "capture_sdk_maven_upload", side_effect=self.capture_upload))
        self.transport = self.enterContext(patch.object(original, "verify_retained_sdk_phase_upload"))
        self.historical = self.enterContext(patch.object(original.product_reuse, "_validate_plan",
            return_value={"event": "pull_request", "remoteBuildAuthorized": True}))
        self.enterContext(patch.object(original.product_reuse, "_consumer", return_value={"producer": self.producer}))
        self.enterContext(patch.object(original, "git_product_versions", return_value={"sdk": "0.8.7",
            "contract": "0.8.7", "runtime-release": "0.8.7", "runtime-compatibility": "0.8.0"}))
        self.projection = self.enterContext(patch.object(original, "_contract_projection_from_request"))
        self.replan = self.enterContext(patch.object(original, "_verify_plan"))
        self.binary_gate = self.enterContext(patch.object(original, "verify_sdk_maven_binary_content"))
        self.package_gate = self.enterContext(patch.object(original, "verify_sdk_package_inputs", side_effect=self.package_content))
        self.enterContext(patch.object(original, "sdk_runtime_source", return_value="current-runtime"))
        self.enterContext(patch.object(original.product_reuse, "_verify_retained_sdk_upload_archive"))
        self.joined = self.enterContext(patch.object(original, "verified_apple_original_inputs", side_effect=self.sdk_inputs))
        self.pins = self.enterContext(patch.object(original, "git_regular_blob_bytes", return_value=(
            "codexAgent.codexVersion=0.149.0\n" + "codexAgent.codexArchiveSha256=" +
            sha256_file(self.archive).removeprefix("sha256:") + "\n").encode()))

    def record(self, product, component, phase, target):
        directory = self.base / (component + "-" + phase)
        stage = directory / "stage"
        name = "codex-agent-contract-0.8.7.zip" if product == "contract" and phase == "metadata" else "artifact.bin"
        path = stage / "outputs" / name
        path.parent.mkdir(parents=True)
        path.write_bytes((component + "-" + phase).encode())
        kind = "contract-bundle" if name.endswith(".zip") else "fixture"
        manifest = write_output_manifest(stage, product, component, phase, target, "0.8.7", {kind: "outputs"})
        receipt_path = directory / "phase-receipt.json"
        receipt = write_receipt(receipt_path, product=product, component=component, phase=phase,
            target=target, version="0.8.7", version_identity="0.8.7", outputs=manifest["outputs"],
            upstream=[], context={"producer": self.producer})
        return {"stage": stage, "receiptPath": receipt_path, "receipt": receipt}

    def binary_locators(self, binary_root, context):
        selected = binary_root / "selection"
        metadata = binary_root / "inputs/predecessors/contract-contract-metadata-common"
        handoff = binary_root / "inputs/contract-input"
        write_canonical_json(selected / "original-context.json", context)
        write_canonical_json(selected / "original-contract-locator.json", {
            "contractVersion": "0.8.7", "sourceEvidence": self.evidence,
            "handoffRelativePath": "inputs/contract-input",
            "handoffInventory": original._inventory(handoff),
            "metadataStageRelativePath": "inputs/predecessors/contract-contract-metadata-common/stage",
            "metadataStageInventory": original._inventory(metadata / "stage"),
            "metadataReceiptRelativePath": "inputs/predecessors/contract-contract-metadata-common/phase-receipt.json",
            "metadataReceiptSha256": sha256_file(metadata / "phase-receipt.json"),
        })

    def prepare(self, component="sdk-core", phase="binary"):
        self.component, self.phase = component, phase
        target = "common" if component == "sdk-core" else "android"
        self.binary = self.record("sdk", component, "binary", target)
        self.selected = self.binary if phase == "binary" else self.record("sdk", component, phase, target)
        self.receipt_path, self.receipt = self.selected["receiptPath"], self.selected["receipt"]
        self.upload = self.base / "authenticated-capture"
        self.upload.mkdir()
        self.original = self.upload / "original"
        self.original.mkdir()
        (self.upload / "plan").mkdir()
        (self.upload / "plan/impact-plan.json").write_bytes(self.plan.read_bytes())
        (self.upload / "transport.zip").write_bytes(b"opaque observed upload")
        (self.upload / "capture-transport.json").write_bytes(b"{}\n")
        inputs = self.original / ("inputs/predecessors" if phase == "binary" else "inputs")
        inputs.mkdir(parents=True)
        for record in [*self.contracts.values(), *([self.binary] if phase == "package" else [])]:
            value = record["receipt"]
            directory = inputs / "-".join(value[name] for name in ("product", "component", "phase", "target"))
            snapshot_regular_tree(record["stage"], directory / "stage")
            (directory / "phase-receipt.json").write_bytes(record["receiptPath"].read_bytes())
        selection = self.original / "selection"
        selection.mkdir()
        (selection / "impact-plan.json").write_bytes(self.plan.read_bytes())
        for directory in (selection, inputs):
            write_canonical_json(directory / "phase-plan.json", {name: self.receipt[name] for name in original.PHASE_PLAN_KEYS})
            write_canonical_json(directory / "producer.json", self.producer)
        finalize_phase_object(stage_root=self.selected["stage"],
            phase_plan={name: self.receipt[name] for name in original.PHASE_PLAN_KEYS}, producer=self.producer,
            product_version="0.8.7", trust_domain="development", destination=self.original / "shard")
        stem = "codex-agent-contract-0.8.7"
        if phase == "binary":
            handoff = self.original / "inputs/contract-input"
            snapshot_regular_tree(self.auth, handoff)
            (handoff / (stem + ".zip")).write_bytes((self.contracts["metadata"]["stage"] / "outputs" / (stem + ".zip")).read_bytes())
            self.binary_locators(self.original, self.context)
            if component == "sdk-android":
                archive = self.original / "android-original" / self.archive.name
                archive.parent.mkdir()
                archive.write_bytes(self.archive.read_bytes())
        else:
            self.context["compatibilityRequest"] = "/old/sdk-inputs/sdk-compatibility-request.json"
            retained = self.original / "binary-contract-original"
            snapshot_regular_tree(self.contracts["metadata"]["stage"], retained / "stage")
            snapshot_regular_tree(self.auth, retained / "evidence")
            (retained / "evidence/phase-receipt.json").write_bytes(self.contracts["metadata"]["receiptPath"].read_bytes())
            write_canonical_json(retained / "invocation.json", self.evidence)
            sdk = self.original / "sdk-inputs-original"
            (sdk / "plan").mkdir(parents=True)
            (sdk / "plan/impact-plan.json").write_bytes(self.plan.read_bytes())
            (sdk / "transport.zip").write_bytes(b"opaque original SDK ZIP")
            (sdk / "original").mkdir()
            write_canonical_json(sdk / "capture-transport.json", {"artifact": {
                "id": 1, "digest": "sha256:" + "c" * 64,
                "name": f"codex-agent-sdk-inputs-{self.producer['tree']}-attempt-1"},
                "captureProducer": self.producer, "observed": [], "sdkRuntimeSource": "current-runtime"})
            self.prepare_binary_capture()
        worker = self.original / "worker"
        worker.mkdir()
        fields = {"codexAgent." + name: self.receipt[name] for name in ("product", "component", "phase", "target")}
        fields.update({"codexAgent.sdkVersion": "0.8.7", "codexAgent.candidateCommit": self.producer["commit"],
                       "codexAgent.candidateTree": self.producer["tree"]})
        origin = Path(self.context["workerRoot"])
        if phase == "binary":
            handoff = origin / "inputs/contract-input"
            fields.update({"codexAgent.contractVersion": "0.8.7",
                "codexAgent.contractMetadataReceipt": str(origin / "inputs/predecessors/contract-contract-metadata-common/phase-receipt.json"),
                "codexAgent.contractPayload": str(handoff / (stem + ".zip")),
                "codexAgent.contractAttestation": str(handoff / (stem + ".attestation.json")),
                "codexAgent.contractAttestationSignature": str(handoff / (stem + ".attestation.sig")),
                "codexAgent.contractPublicKey": str(handoff / "public-key.pub")})
            if component == "sdk-android":
                fields["codexAgent.codexArchiveFile"] = str(origin / "android-original" / self.archive.name)
        else:
            key = "sdkCoreBinaryStageRoot" if component == "sdk-core" else "sdkAndroidBinaryStageRoot"
            fields["codexAgent." + key] = str(origin / "inputs" / f"sdk-{component}-binary-{target}" / "stage")
            fields["codexAgent.sdkCompatibilityRequest"] = self.context["compatibilityRequest"]
        command = original.product_reuse._runtime_worker_command(Path("/old/checkout/gradlew"), fields, {},
                                                                  build_directory=".", platform_name="posix")
        write_canonical_json(worker / "execution.json", {"schemaVersion": 1, "producer": self.producer,
            "buildKey": self.receipt["buildKey"], "command": command, "returnCode": 0, "launchError": None, "elapsedNs": 10})
        (worker / "gradle.log").write_bytes(b"")

    def prepare_binary_capture(self):
        """Real nested original shard/layout; same explicitly mocked trust gates."""
        retained = self.original / "binary-original"
        retained.mkdir()
        write_canonical_json(retained / "context.json", self.binary_context)
        capture = retained / "capture"
        (capture / "plan").mkdir(parents=True)
        (capture / "plan/impact-plan.json").write_bytes(self.plan.read_bytes())
        (capture / "capture-transport.json").write_bytes(b"{}\n")
        (capture / "transport.zip").write_bytes(b"opaque original binary upload")
        binary_root = capture / "original"
        inputs = binary_root / "inputs/predecessors"
        inputs.mkdir(parents=True)
        selection = binary_root / "selection"
        selection.mkdir()
        (selection / "impact-plan.json").write_bytes(self.plan.read_bytes())
        receipt = self.binary["receipt"]
        for directory in (selection, inputs):
            write_canonical_json(directory / "phase-plan.json", {name: receipt[name] for name in original.PHASE_PLAN_KEYS})
            write_canonical_json(directory / "producer.json", self.producer)
        for phase, record in self.contracts.items():
            directory = inputs / f"contract-contract-{phase}-common"
            snapshot_regular_tree(record["stage"], directory / "stage")
            (directory / "phase-receipt.json").write_bytes(record["receiptPath"].read_bytes())
        handoff = binary_root / "inputs/contract-input"
        snapshot_regular_tree(self.auth, handoff)
        stem = "codex-agent-contract-0.8.7"
        (handoff / (stem + ".zip")).write_bytes((self.contracts["metadata"]["stage"] / "outputs" / (stem + ".zip")).read_bytes())
        self.binary_locators(binary_root, self.binary_context)
        finalize_phase_object(stage_root=self.binary["stage"],
            phase_plan={name: receipt[name] for name in original.PHASE_PLAN_KEYS}, producer=self.producer,
            product_version="0.8.7", trust_domain="development", destination=binary_root / "shard")
        origin = Path(self.binary_context["workerRoot"])
        fields = {"codexAgent." + name: receipt[name] for name in ("product", "component", "phase", "target")}
        fields.update({"codexAgent.sdkVersion": "0.8.7", "codexAgent.candidateCommit": self.producer["commit"],
            "codexAgent.candidateTree": self.producer["tree"], "codexAgent.contractVersion": "0.8.7",
            "codexAgent.contractMetadataReceipt": str(origin / "inputs/predecessors/contract-contract-metadata-common/phase-receipt.json"),
            "codexAgent.contractPayload": str(origin / "inputs/contract-input" / (stem + ".zip")),
            "codexAgent.contractAttestation": str(origin / "inputs/contract-input" / (stem + ".attestation.json")),
            "codexAgent.contractAttestationSignature": str(origin / "inputs/contract-input" / (stem + ".attestation.sig")),
            "codexAgent.contractPublicKey": str(origin / "inputs/contract-input/public-key.pub")})
        if self.component == "sdk-android":
            archive = binary_root / "android-original" / self.archive.name
            archive.parent.mkdir()
            archive.write_bytes(self.archive.read_bytes())
            fields["codexAgent.codexArchiveFile"] = str(origin / "android-original" / self.archive.name)
        worker = binary_root / "worker"
        worker.mkdir()
        write_canonical_json(worker / "execution.json", {"schemaVersion": 1, "producer": self.producer,
            "buildKey": receipt["buildKey"], "command": original.product_reuse._runtime_worker_command(
                Path(self.binary_context["repositoryRoot"]) / "gradlew", fields, {}, build_directory=".", platform_name="posix"),
            "returnCode": 0, "launchError": None, "elapsedNs": 10})
        (worker / "gradle.log").write_bytes(b"")

    def capture_upload(self, plan, destination, **kwargs):
        self.assertEqual(self.receipt_path.read_bytes(), kwargs["receipt_path"].read_bytes())
        self.assertEqual("caller-token", kwargs["token"])
        snapshot_regular_tree(self.upload, destination, allow_empty=True)

    @contextmanager
    def sdk_inputs(self, capture, **kwargs):
        self.events.append("sdk-enter")
        self.assertEqual(self.keyring, kwargs["keyring"])
        self.assertEqual(self.keys, kwargs["keys_directory"])
        self.assertEqual(self.producer["commit"], kwargs["selection_revision"])
        yield {"sdk": {"directory": capture / "original", "arguments": {
            "contract_metadata_receipt": self.contracts["metadata"]["receiptPath"],
            "contract_attestation": Path(self.evidence["attestation"])}}}
        self.events.append("sdk-exit")
        if self.exit_failure:
            raise ValueError("SDK original context exit rejected")

    def package_content(self, repository, stage, receipt, request, **kwargs):
        self.events.append("package-gate")
        self.assertEqual(self.evidence, kwargs["binary_contract_evidence"])
        self.assertEqual(self.binary["receiptPath"].read_bytes(), kwargs["binary_receipt_path"].read_bytes())
        self.assertEqual(self.receipt_path.read_bytes(), receipt.read_bytes())
        return deepcopy(self.receipt), receipt.read_bytes()

    def call(self, retained=False, **changes):
        kwargs = dict(binary_contract_evidence=self.evidence, original_context=self.context,
                      repository_root=self.root, environ={"GITHUB_RUN_ID": "999"})
        if self.phase == "package":
            kwargs.update(keyring=self.keyring, keys_directory=self.keys, binary_original_context=self.binary_context)
        if self.component == "sdk-android":
            kwargs["android_runtime_archive"] = self.archive
        kwargs.update(changes)
        if retained:
            return original.verified_retained_maven_phase(self.plan, self.receipt_path,
                                                         capture_root=self.upload, **kwargs)
        return original.verified_original_maven_phase(self.plan, self.receipt_path, artifact_id=1,
            artifact_sha256="sha256:" + "c" * 64, trusted_workflow_sha="d" * 40, token="caller-token", **kwargs)

    def test_all_four_phases_preserve_receipts_and_hold_private_paths(self):
        for component in ("sdk-core", "sdk-android"):
            for phase in ("binary", "package"):
                with self.subTest(component=component, phase=phase):
                    fixture = MavenOriginalTest(methodName="runTest")
                    fixture.setUp()
                    try:
                        fixture.prepare(component, phase)
                        with fixture.call() as result:
                            stage = result["stage"]
                            self.assertEqual(fixture.receipt_path.read_bytes(), result["receiptBytes"])
                            self.assertEqual(fixture.receipt, result["receipt"])
                            self.assertTrue(stage.exists())
                            if phase == "package":
                                self.assertEqual(["sdk-enter", "package-gate"], fixture.events)
                        self.assertFalse(stage.exists())
                        fixture.capture.assert_called_once()
                        self.assertEqual(1 if phase == "binary" else 2, fixture.transport.call_count)
                        if phase == "binary":
                            fixture.replan.assert_called_once()
                            fixture.binary_gate.assert_called_once()
                        else:
                            self.assertEqual("sdk-exit", fixture.events[-1])
                    finally:
                        fixture.doCleanups()

    def test_private_sdk_input_precedes_package_and_requires_its_exact_success(self):
        from ci.tests.test_sdk_inputs_upload import carried_private_input
        self.producer = {**self.producer, "runAttempt": 2}
        original.product_reuse._consumer.return_value = {"producer": self.producer}
        self.prepare(phase="package")
        path = self.original / "sdk-inputs-original/capture-transport.json"
        transport = carried_private_input(path, self.producer)
        with self.call(retained=True) as result:
            self.assertEqual(self.receipt_path.read_bytes(), result["receiptBytes"])
        transport["observed"][0]["jobs"][0]["conclusion"] = "failure"
        write_canonical_json(path, transport)
        with self.assertRaises(ValueError), self.call(retained=True):
            self.fail("admitted an unsuccessful SDK input")

    def test_retained_mode_does_not_observe_or_trust_uploaded_invocation(self):
        self.prepare(phase="package")
        with self.call(retained=True):
            pass
        self.capture.assert_not_called()
        self.assertIs(self.package_gate.call_args.kwargs["binary_contract_evidence"], self.evidence)
        self.assertNotEqual(self.producer["runId"], 999)

    def test_dependency_seed_remains_opaque_immutable_diagnostic(self):
        self.prepare(component="sdk-core", phase="binary")
        seed = self.original / "worker-dependency-seed"
        seed.mkdir()
        (seed / "diagnostic.json").write_bytes(b"opaque dependency cache")
        worker_seed = self.original / "worker/dependency-seed"
        worker_seed.mkdir()
        (worker_seed / "diagnostic.json").write_bytes(b"opaque worker cache")
        with self.call() as result:
            self.assertEqual(self.receipt, result["receipt"])
        self.binary_gate.assert_called_once()
        with self.assertRaisesRegex(ValueError, "changed"):
            with self.call() as result:
                (result["original"] / "worker/dependency-seed/diagnostic.json").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            with self.call(retained=True): (seed / "diagnostic.json").write_bytes(b"changed")
        (self.original / "unreviewed-extra").mkdir()
        with self.assertRaisesRegex(ValueError, "unexpected layout"):
            with self.call(): pass

    def test_python_package_original_keeps_fixed_command_and_legacy_gates(self):
        from ci.sdk_maven_phase import _package_command
        for component in ("sdk-core", "sdk-android"):
            with self.subTest(component=component):
                fixture = MavenOriginalTest(methodName="runTest")
                fixture.setUp()
                try:
                    fixture.prepare(component=component, phase="package")
                    path = fixture.original / "worker/execution.json"
                    execution = original._json(path)
                    legacy = execution["command"]
                    with fixture.call(): pass
                    fields = dict(value[2:].split("=",1) for value in legacy if value.startswith("-P"))
                    execution["command"] = _package_command(Path(fixture.context["repositoryRoot"]), fields)
                    write_canonical_json(path, execution)
                    with fixture.call(): pass
                    self.assertTrue(fixture.package_gate.called)
                    for before, after in (("sdkVersion=0.8.7","sdkVersion=0.9.0"),
                            ("candidateCommit="+"a"*40,"candidateCommit="+"c"*40)):
                        execution["command"] = [part.replace(before, after) for part in _package_command(
                            Path(fixture.context["repositoryRoot"]), fields)]
                        write_canonical_json(path, execution)
                        with self.assertRaisesRegex(ValueError,"fixed offline command"), fixture.call(): pass
                    execution["command"] = ["arbitrary-compiler", *_package_command(
                        Path(fixture.context["repositoryRoot"]), fields)[1:]]
                    write_canonical_json(path, execution)
                    with self.assertRaisesRegex(ValueError,"fixed offline command"), fixture.call(): pass
                finally:
                    fixture.doCleanups()

    def test_fixed_command_requires_independent_original_context(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "producer record"), self.call(
                original_context={**self.context, "repositoryRoot": "/old"}):
            pass
        self.binary_gate.assert_not_called()
        path = self.original / "worker/execution.json"
        value = original._json(path)
        value["command"].remove("--offline")
        write_canonical_json(path, value)
        with self.assertRaisesRegex(ValueError, "fixed offline command"), self.call():
            pass

    def test_producer_release_locator_and_legacy_caller_form_keep_metadata_pins(self):
        self.prepare()
        path = self.original / "selection/original-contract-locator.json"
        baseline = original._json(path)
        value = deepcopy(baseline)
        for name in ("stageRoot", "phaseReceipt"): value["sourceEvidence"].pop(name)
        write_canonical_json(path, value)
        with self.call(): pass
        self.binary_gate.assert_called_once()
        for field, replacement in (("stageRoot", "/unpaired"), ("phaseReceipt", "/unpaired"),
                                   ("unknown", "unreviewed"), ("expectedTrustDomain", "development")):
            changed = deepcopy(value)
            changed["sourceEvidence"][field] = replacement
            write_canonical_json(path, changed)
            with self.assertRaises(ValueError), self.call(): pass
        changed = deepcopy(value)
        changed["metadataReceiptSha256"] = "sha256:" + "0" * 64
        write_canonical_json(path, changed)
        with self.assertRaisesRegex(ValueError, "differs from independent proof"), self.call(): pass

    def test_binary_producer_locator_must_match_original_contract_and_context(self):
        self.prepare()
        selected = self.original / "selection"
        context = selected / "original-context.json"
        locator = selected / "original-contract-locator.json"
        for path, change in ((context, lambda value: {**value, "workerRoot": "/wrong"}),
                             (locator, lambda value: {**value, "metadataReceiptSha256": "sha256:" + "0" * 64}),
                             (locator, lambda value: {**value, "handoffInventory": []})):
            with self.subTest(path=path, change=change):
                raw = path.read_bytes()
                write_canonical_json(path, change(original._json(path)))
                with self.assertRaisesRegex(ValueError, "producer record|Contract locator"), self.call():
                    pass
                path.write_bytes(raw)
        locator.unlink()
        with self.assertRaises((OSError, ValueError)):
            with self.call():
                pass
        self.binary_gate.assert_not_called()

    def test_android_archive_transport_name_does_not_replace_original_identity(self):
        self.prepare(component="sdk-android", phase="binary")
        renamed = self.base / "android16-codex.tar.gz"
        renamed.write_bytes(self.archive.read_bytes())
        with self.call(android_runtime_archive=renamed) as result:
            self.assertEqual(self.receipt, result['receipt'])
        self.binary_gate.assert_called_once()
        renamed.write_bytes(b"changed caller archive")
        with self.assertRaisesRegex(ValueError, "archive differs"), self.call(android_runtime_archive=renamed):
            pass
        renamed.write_bytes(self.archive.read_bytes())
        (self.original / "android-original/extra.tar.gz").write_bytes(renamed.read_bytes())
        with self.assertRaisesRegex(ValueError, "one top-level file"), self.call(android_runtime_archive=renamed):
            pass

    def test_caller_contract_and_android_archive_cannot_be_replaced(self):
        self.prepare("sdk-android")
        self.archive.write_bytes(b"unrelated archive")
        with self.assertRaisesRegex(ValueError, "archive differs"), self.call():
            pass
        self.binary_gate.assert_not_called()
        self.archive.write_bytes(b"original Android pinned archive")
        Path(self.evidence["publicKey"]).write_bytes(b"different caller proof")
        with self.assertRaisesRegex(ValueError, "handoff differs"), self.call():
            pass

    def test_git_archive_pin_and_original_replan_failure_reject(self):
        self.prepare("sdk-android")
        self.pins.return_value = b"codexAgent.codexVersion=0.149.0\ncodexAgent.codexArchiveSha256=" + b"0" * 64 + b"\n"
        with self.assertRaisesRegex(ValueError, "immutable Git pin"), self.call():
            pass
        self.binary_gate.assert_not_called()

    def test_historical_identity_and_source_key_fail_before_content(self):
        self.prepare()
        self.historical.return_value["remoteBuildAuthorized"] = False
        with self.assertRaisesRegex(ValueError, "authorized producer"), self.call():
            pass
        self.historical.return_value["remoteBuildAuthorized"] = True
        self.replan.side_effect = ValueError("original Git key differs")
        with self.assertRaisesRegex(ValueError, "original Git key differs"), self.call():
            pass
        self.binary_gate.assert_not_called()

    def test_yielded_capture_receipt_and_caller_mutation_are_rejected(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "changed"), self.call() as result:
            (result["original"] / "worker/gradle.log").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"), self.call() as result:
            result["receipt"]["producer"]["runId"] += 1
        with self.assertRaisesRegex(ValueError, "changed"), self.call():
            self.context["workerRoot"] = "/old/checkout/changed"

    def test_inventory_reuses_bytes_but_rejects_changed_content_and_ancestry(self):
        from products import restore
        if restore._is_windows():
            self.skipTest("Windows deliberately uses full byte scans")
        tree = self.base / "retained"
        tree.mkdir()
        member = tree / "input.bin"
        member.write_bytes(b"before")
        with patch.object(restore, "_uncached_file_inventory", wraps=restore._uncached_file_inventory) as scan:
            before = original._inventory(tree)
            self.assertEqual(original._inventory(tree), before)
            self.assertEqual(scan.call_count, 1)
            member.write_bytes(b"after!")
            self.assertNotEqual(original._inventory(tree), before)
            self.assertEqual(scan.call_count, 2)
            moved = self.base / "moved"
            tree.rename(moved)
            tree.symlink_to(moved, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "ancestry"):
                original._inventory(tree)

    def test_package_context_exit_failure_and_nested_original_mutation_reject(self):
        self.prepare(phase="package")
        self.exit_failure = True
        with self.assertRaisesRegex(ValueError, "context exit rejected"), self.call():
            pass
        self.exit_failure = False
        with self.assertRaisesRegex(ValueError, "changed"), self.call() as result:
            (result["original"] / "sdk-inputs-original/transport.zip").write_bytes(b"replaced")

    def test_package_requires_independent_nested_binary_context_and_full_gate(self):
        self.prepare(phase="package")
        for context in (None, {**self.binary_context, "workerRoot": "/old/checkout/other"}):
            with self.subTest(context=context), self.assertRaises(ValueError), self.call(binary_original_context=context):
                pass
        self.package_gate.assert_not_called()
        self.binary_gate.side_effect = ValueError("original binary rejected")
        with self.assertRaisesRegex(ValueError, "original binary rejected"), self.call():
            pass
        self.package_gate.assert_not_called()

    def test_secret_or_wrong_phase_policy_fails_before_capture(self):
        self.prepare()
        for changes in ({"keyring": self.keyring, "keys_directory": self.keys},
                        {"android_runtime_archive": self.archive},
                        {"environ": {"CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY": ""}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError), self.call(**changes):
                pass
        self.capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
