"""Selected caller orchestration only; mocked gates do not prove Apple acceptance."""

from contextlib import contextmanager, ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ci import sdk_ios_validation_workflow as workflow
from products import restore, sdk_apple_content


SIGNING_SECRET = "CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"


class SdkIosValidationWorkflowTest(unittest.TestCase):
    def test_caller_apple_policy_reaches_original_state_admission_before_execution(self):
        policy = {"synthetic": "independent caller policy"}
        core_admission, android_admission = object(), object()
        discovery = self.root / "discovery"
        discovery.mkdir()
        for supplied in (False, True):
            forwarded = ({"sdk_apple_validation_policy": policy,
                          "sdk_facade_metadata_admission": core_admission,
                          "sdk_android_metadata_admission": android_admission}
                         if supplied else {})
            with self.subTest(supplied=supplied), \
                    patch.object(workflow, "_original_directory", return_value=Path("/original/Xcode")), \
                    patch.object(workflow.product_reuse, "_verified_product_state", side_effect=ValueError("admission stop")) as gate, \
                    patch.object(workflow, "execute_validation") as worker, \
                    self.assertRaisesRegex(ValueError, "admission stop"):
                workflow.execute(self.plan, discovery, None, self.destination, **self.arguments,
                    **forwarded)
            self.assertEqual({*forwarded, "sdk_original_workflow_sha", "requested_scope"},
                             set(gate.call_args.kwargs))
            self.assertEqual(self.arguments["trusted_workflow_sha"],
                             gate.call_args.kwargs["sdk_original_workflow_sha"])
            for name, value in forwarded.items():
                self.assertIs(value, gate.call_args.kwargs[name])
            worker.assert_not_called()
            self.assertFalse(self.destination.exists())

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.plan = self.root / "plan.json"
        self.plan.write_bytes(b"original plan")
        self.destination = self.root / "result"
        self.package = workflow.PhaseInstanceId("sdk", "sdk-ios", "package", "ios")
        self.instance = workflow.PhaseInstanceId("sdk", "sdk-ios", "validation", "ios-arm64")
        self.ready = {"buildKey": "sha256:" + "1" * 64}
        self.package_producer = {"repository": "codex-agent-labs/codex-agent", "runId": 103, "runAttempt": 1}
        self.receipt = dict(product="sdk", component="sdk-ios", phase="package", target="ios", productVersion="0.8.0",
                            outputs=[], buildKey="sha256:" + "6" * 64, producer=self.package_producer)
        self.verified = SimpleNamespace(prior_ready_plans={self.instance: self.ready},
            sources={self.package: self.root / "object"},
            prior_carrier_phases={self.package: dict(buildKey="key", receiptSha256="receipt", objectSha256="object")},
            expected_fixed={"versions": {"sdk": "0.8.0"}},
            producer={"repository": "codex-agent-labs/codex-agent", "workflowPath": ".github/workflows/ci.yml",
                      "commit": "a" * 40, "tree": "d" * 40, "event": "pull_request",
                      "runId": 104, "runAttempt": 2, "pullRequest": 7})
        self.expected_producer = dict(self.verified.producer)
        canonical = self.root / "original/inputs/contract-contract-binary-common/stage/outputs/evidence"
        canonical.mkdir(parents=True)
        for name in ("canonical-api.json", "canonical-coverage.json"):
            (canonical / name).write_bytes(b"independent Contract fixture")
        self.binary = self.root / "original/inputs/sdk-sdk-ios-binary-ios"
        (self.binary / "stage").mkdir(parents=True)
        (self.binary / "stage/framework").write_bytes(b"exact binary predecessor")
        (self.binary / "phase-receipt.json").write_bytes(b"exact binary receipt")
        self.recovered_binary = self.root / "recovered-binary"
        self.recovered_binary.mkdir()
        (self.recovered_binary / "framework").write_bytes(b"exact binary predecessor")
        self.captures = {}
        for name in ("package", "sdk", "binary", "native"):
            directory = self.root / "captures" / name
            (directory / "original").mkdir(parents=True)
            (directory / "original/value.bin").write_bytes(f"exact {name} original\n".encode())
            (directory / "original/stdout.bin").write_bytes(b"")
            (directory / "transport.zip").write_bytes(f"exact {name} transport\n".encode())
            self.captures[name] = directory
        package = self.captures["package"]
        (package / "original/shard").mkdir(parents=True)
        (package / "original/shard/phase-receipt.json").write_bytes(b"original receipt")
        (package / "original/shard/phase-object.json").write_bytes(b"{\"objectPath\": \"v1/objects\"}")
        (package / "original/shard/v1").mkdir()
        (package / "original/shard/v1/payload.zip").write_bytes(b"large P payload that V must not retain")
        (package / "capture-transport.json").write_bytes(workflow.canonical_json_bytes({
            "artifact": {"id": 17, "digest": "sha256:" + "2" * 64}, "captureProducer": self.package_producer,
            "observed": [], "packageReceiptSha256": workflow.product_reuse.sha256_bytes(b"original receipt")}))
        self.capture_inventories = {name: workflow.regular_file_inventory(path, allow_empty=True)
                                    for name, path in self.captures.items() if name != "package"}
        self.source_inventories = {name: workflow.regular_file_inventory(path, allow_empty=True)
                                   for name, path in self.captures.items()}
        reference = workflow.canonical_json_bytes({"schemaVersion": 1,
            "packageArtifact": {"artifactId": 17, "artifactSha256": "sha256:" + "2" * 64},
            "packageReceiptSha256": workflow.product_reuse.sha256_bytes(b"original receipt"),
            "packageBuildKey": "sha256:" + "6" * 64, "packageProducer": self.package_producer})
        self.capture_inventories["package"] = sorted(
            [*(row for row in workflow.regular_file_inventory(package, allow_empty=True)
               if row["relativePath"] in workflow.PACKAGE_REFERENCE_MEMBERS),
             {"relativePath": workflow.PACKAGE_REFERENCE_NAME, "bytes": len(reference),
              "sha256": workflow.product_reuse.sha256_bytes(reference)}], key=lambda row: row["relativePath"])
        self.events = []
        self.state_options = None
        self.mutation = None
        self.arguments = dict(target="ios-arm64", expected_build_key=self.ready["buildKey"],
            package_artifact_id=17, package_artifact_sha256="sha256:" + "2" * 64,
            binary_artifact_id=18, binary_artifact_sha256="sha256:" + "5" * 64,
            rust_host="aarch64-apple-darwin",
            trusted_workflow_sha="b" * 40, keyring=self.root / "keys.json", keys_directory=self.root / "keys",
            tooling_evidence=self.root / "tooling", tooling_public_key=self.root / "public",
            java_executable=self.root / "java", policy_revision="c" * 40, required_trust_domain="release",
            repository_root=self.root, environ={"DEVELOPER_DIR": "/original/Xcode"}, token="test")

    def capture(self, root, revision, output):
        self.assertEqual(self.verified.producer["commit"], revision)
        output.mkdir()
        (output / "source.txt").write_bytes(b"validation source")
        self.sources = output
        return {}

    @contextmanager
    def originals(self, plan, receipt, **arguments):
        self.assertEqual(b"original receipt", receipt.read_bytes())
        self.assertEqual(17, arguments["artifact_id"])
        self.events.append("original-enter")
        yield {"original": self.root / "original", "stage": self.root / "package",
               "receiptPath": receipt, "receipt": self.receipt, "receiptBytes": b"original receipt",
               "packageCapture": self.captures["package"], "sdkCapture": self.captures["sdk"],
               "sdk": {"directory": self.root / "sdk",
                   "compatibility": {"contract": {"digest": "sha256:" + "3" * 64}}}}
        self.events.append("original-exit")
        if self.mutation == "context":
            raise ValueError("original context changed")
        if self.mutation == "archive":
            (self.root / "raw-execution/apple-validation-evidence.zip").write_bytes(b"changed archive")
        if self.mutation == "stage-exit":
            (self.root / "stage/outputs/validation/apple-validation.json").write_bytes(b"changed content")
        if self.mutation == "retained-exit":
            (self.destination / "originals/package/original/shard/phase-object.json").write_bytes(b"changed retained original")
        if self.mutation == "retained-raw-exit":
            (self.destination / "execution/apple-validation-evidence.zip").write_bytes(b"changed retained raw")
        if self.mutation == "selection-exit":
            (self.destination / "selection/phase-plan.json").write_bytes(b"changed selection")
        if self.mutation == "execution-context-exit":
            (self.destination / "context/execution-context.json").write_bytes(b"changed context")
        if self.mutation == "worker-diagnostics-exit":
            (self.destination / "worker/execution.json").write_bytes(b"changed execution diagnostics")

    @contextmanager
    def original_binary(self, plan, receipt, **arguments):
        self.assertEqual(self.plan, plan)
        self.assertEqual(self.binary / "phase-receipt.json", receipt)
        self.assertEqual(18, arguments["artifact_id"])
        self.assertEqual("sha256:" + "5" * 64, arguments["artifact_sha256"])
        self.assertEqual(self.arguments["rust_host"], arguments["rust_host"])
        self.events.append("binary-enter")
        if self.mutation == "binary-gate":
            raise ValueError("binary native gate failed")
        if self.mutation == "binary-stage":
            (self.recovered_binary / "framework").write_bytes(b"different predecessor")
        yield {"stage": self.recovered_binary, "binaryCapture": self.captures["binary"],
               "native": {"captureRoot": self.captures["native"]}, "receiptBytes":
               b"wrong receipt" if self.mutation == "binary-receipt" else b"exact binary receipt"}
        self.events.append("binary-exit")
        if self.mutation == "binary-exit":
            raise ValueError("binary context changed")

    def replay(self, **arguments):
        self.events.append("replay")
        self.assertEqual(self.destination / "execution/apple-validation-evidence.zip", arguments["evidence_archive"])
        self.assertEqual(str(self.root / "codex-agent-runtime-ios"), arguments["context"]["originalWorkingDirectory"])
        self.assertEqual(self.verified.producer, arguments["context"]["producer"])
        self.assertEqual(self.root / "stage", arguments["validation_stage"])
        self.assertEqual("ios-arm64", arguments["target"])
        self.assertEqual("0.8.0", arguments["sdk_version"])
        self.assertEqual(self.receipt, arguments["package_receipt"])
        self.assertEqual(self.verified.producer["commit"], arguments["source_revision"])
        self.assertEqual(self.root / "package", arguments["package_stage"])
        self.assertEqual(self.root / "original/inputs/contract-contract-binary-common/stage/outputs/evidence/canonical-api.json",
                         arguments["canonical_api"])
        if self.mutation in ("gate", "archive-context"):
            raise ValueError("full gate failed")
        if self.mutation == "late-secret":
            self.arguments["environ"][SIGNING_SECRET] = ""
        self.assertEqual("sha256:" + "3" * 64, arguments["contract_digest"])
        return {"synthetic": "semantic projection"}

    def worker(self, ready, **arguments):
        self.events.append("worker")
        self.assertEqual(self.ready, ready)
        self.assertEqual(self.destination / "worker", arguments["destination"])
        arguments["destination"].mkdir(parents=True)
        (arguments["destination"] / "gradle.log").write_bytes(b"original worker diagnostics\n")
        (arguments["destination"] / "execution.json").write_bytes(b"original execution diagnostics\n")
        self.assertEqual(self.sources / "codex-agent-runtime-ios/apple/TestApp", arguments["test_application"])
        self.assertEqual(self.root / "original/inputs/contract-contract-binary-common/stage",
                         arguments["contract_binary_stage"]["stage"])
        self.assertEqual(self.root / "sdk/sdk-compatibility.json", arguments["sdk_compatibility"])
        if self.mutation == "plan":
            self.plan.write_bytes(b"changed")
        elif self.mutation == "source":
            (self.sources / "source.txt").write_bytes(b"changed")
        elif self.mutation == "worker":
            raise ValueError("worker failed")
        archive = self.root / "raw-execution/apple-validation-evidence.zip"
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(b"raw archive fixture")
        stage = self.root / "stage"
        content = stage / "outputs/validation/apple-validation.json"
        content.parent.mkdir(parents=True, exist_ok=True)
        content.write_bytes(workflow.canonical_json_bytes(
            {"synthetic": "wrong" if self.mutation == "content" else "semantic projection"}))
        return {"evidenceArchive": archive, "evidenceSha256": workflow.sha256_file(archive),
                "stage": stage, "outputInventory": workflow.regular_file_inventory(stage),
                "diagnostics": arguments["destination"]}

    def checkout(self, root, producer):
        self.assertEqual("original-exit", self.events[-1])
        self.assertIn("binary-exit", self.events)
        self.assertIn("replay", self.events)
        self.assertEqual(self.root, root)
        self.assertEqual(self.expected_producer, producer)
        self.events.append("checkout")
        if self.mutation == "late-checkout":
            raise ValueError("late checkout changed")

    def finalize(self, **arguments):
        self.assertEqual("checkout", self.events[-1])
        self.assertEqual({"stage_root": self.root / "stage", "phase_plan": self.ready,
                          "producer": self.verified.producer, "product_version": "0.8.0",
                          "trust_domain": "development" if self.verified.producer["event"] == "pull_request" else "release",
                          "destination": self.destination / "shard"}, arguments)
        for name, inventory in self.capture_inventories.items():
            self.assertEqual(inventory, workflow.regular_file_inventory(
                self.destination / "originals" / name, allow_empty=True))
        self.assertEqual(b"raw archive fixture", (self.destination / "execution/apple-validation-evidence.zip").read_bytes())
        self.assertEqual({"impact-plan.json", "phase-plan.json", "producer.json"},
                         {path.name for path in (self.destination / "selection").iterdir()})
        self.assertEqual(b"original plan", (self.destination / "selection/impact-plan.json").read_bytes())
        self.assertEqual(workflow.canonical_json_bytes(self.ready),
                         (self.destination / "selection/phase-plan.json").read_bytes())
        self.assertEqual(workflow.canonical_json_bytes(self.verified.producer),
                         (self.destination / "selection/producer.json").read_bytes())
        context = json.loads((self.destination / "context/execution-context.json").read_bytes())
        self.assertEqual(self.verified.producer, context["producer"])
        self.assertEqual("ios-arm64", context["target"])
        self.assertEqual({"artifactId": 17, "artifactSha256": "sha256:" + "2" * 64}, context["packageArtifact"])
        self.assertEqual({"artifactId": 18, "artifactSha256": "sha256:" + "5" * 64}, context["binaryArtifact"])
        self.assertEqual("aarch64-apple-darwin", context["rustHost"])
        self.assertEqual(workflow.sha256_file(self.destination / "execution/apple-validation-evidence.zip"),
                         context["evidenceSha256"])
        self.events.append("finalize")
        if self.mutation == "finalizer":
            raise ValueError("finalizer rejected")
        arguments["destination"].mkdir()
        (arguments["destination"] / "fixture.json").write_bytes(b"mock finalized shard\n")
        return {"fixture": "finalized"}

    def reset_outputs(self):
        if self.destination.exists():
            shutil.rmtree(self.destination)
        self.events.clear()

    def verified_state(self, *args, **options):
        self.assertEqual(self.arguments["trusted_workflow_sha"], options["sdk_original_workflow_sha"])
        self.state_options = options
        return self.verified

    def execute(self, **changes):
        with restore.verification_session(), ExitStack() as stack:
            for owner, name, options in (
                (workflow.product_reuse, "_product_materialization_paths", {"return_value": (self.root, self.root, self.destination)}),
                (workflow.product_reuse, "_verified_product_state", {"side_effect": self.verified_state}),
                (workflow, "verify_object", {"return_value": {"receipt": self.receipt, "receiptBytes": b"original receipt"}}),
                (workflow, "capture_apple_validation_sources", {"side_effect": self.capture}),
                (workflow, "verified_original_ios_package", {"side_effect": self.originals}),
                (workflow, "verified_original_ios_binary", {"side_effect": self.original_binary}),
                (workflow.product_reuse, "_canonical_control", {"return_value": {"original": "contract"}}),
                (workflow.product_reuse, "validate_phase_receipt", {"side_effect": lambda value: value}),
                (workflow, "execute_validation", {"side_effect": self.worker}),
                (workflow, "verify_apple_validation_stage", {"side_effect": self.replay}),
                (workflow.product_reuse, "finalize_phase_object", {"side_effect": self.finalize}),
                (workflow.product_reuse, "_runtime_worker_checkout", {"side_effect": self.checkout}),
            ):
                stack.enter_context(patch.object(owner, name, **options))
            return workflow.execute(self.plan, self.root, self.root, self.destination,
                                    **{**self.arguments, **changes})

    def test_execution_scope_omits_unrelated_sdk_hosts_but_keeps_original_and_ready_gates(self):
        from products.plan import native_runtime_validation_dependencies
        selected = (self.instance,)
        closure = workflow.product_reuse._dependency_closure(selected)
        native_hosts = {identity for identity in workflow.product_reuse.PHASE_INSTANCE_IDS
                        if native_runtime_validation_dependencies(identity)}
        self.assertTrue(native_hosts)
        self.assertFalse(native_hosts.intersection(closure))
        self.assertIn(self.package, closure)
        self.assertIn(workflow.PhaseInstanceId("sdk", "sdk-ios", "binary", "ios"), closure)
        self.assertIn(workflow.PhaseInstanceId("contract", "contract", "binary", "common"), closure)
        self.assertIn(workflow.PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate"), closure)
        original_state = self.verified_state

        def scoped_state(*args, **options):
            # Delegate authentication at the existing fixture seam; the real
            # dependency graph establishes which host admissions can be selected.
            self.assertEqual(selected, options.get("requested_scope"))
            return original_state(*args, **options)

        with patch.object(self, "verified_state", side_effect=scoped_state):
            result = self.execute()
            self.assertEqual({"fixture": "finalized"}, result["shard"])
            self.assertIn("replay", self.events)
            self.reset_outputs()
            with self.assertRaisesRegex(ValueError, "elected build key"):
                self.execute(expected_build_key="sha256:" + "9" * 64)
            self.assertEqual([], self.events)
            self.verified.sources.pop(self.package)
            with self.assertRaisesRegex(ValueError, "selected original package"):
                self.execute()
            self.assertEqual([], self.events)
            self.assertFalse((self.destination / "shard").exists())

    @unittest.skipIf(os.name == "nt", "Guarded byte inventory reuse is POSIX-only")
    def test_archive_retention_reuses_byte_inventory(self):
        with patch.object(restore, "_uncached_file_inventory",
                          wraps=restore._uncached_file_inventory) as scans:
            self.execute()
        for directory in (self.root / "raw-execution", self.destination / "execution"):
            self.assertEqual(1, sum(Path(call.args[0]) == directory
                                    for call in scans.call_args_list))

    def test_retained_archive_is_private_and_restored_mtime_mutation_rejects(self):
        replay = self.replay

        def mutate(**arguments):
            result = replay(**arguments)
            retained = arguments["evidence_archive"]
            original = self.root / "raw-execution/apple-validation-evidence.zip"
            self.assertNotEqual(original.stat().st_ino, retained.stat().st_ino)
            before = retained.stat()
            retained.write_bytes(b"RAW archive fixture")
            os.utime(retained, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(b"raw archive fixture", original.read_bytes())
            return result

        for fallback in (False, True):
            with self.subTest(fallback=fallback), ExitStack() as stack:
                if fallback:
                    stack.enter_context(patch.object(sdk_apple_content, "_apple_clone_operation", return_value=None))
                stack.enter_context(patch.object(self, "replay", side_effect=mutate))
                with self.assertRaisesRegex(ValueError, "retained evidence or election changed"):
                    self.execute()
                self.assertNotIn("finalize", self.events)
            self.reset_outputs()

    def test_native_package_skips_legacy_history_and_finalizes_after_context_exit(self):
        cap = SimpleNamespace(envelope=lambda record: {"receipt": self.receipt, "receiptBytes": b"original receipt"})
        compact = self.root / "compact"
        compact.mkdir()
        (compact / "completed-package.json").write_bytes(b"synthetic native-bound controls")
        (compact / "package-receipt.json").write_bytes(b"original receipt")
        self.capture_inventories = {"completed": workflow.regular_file_inventory(compact)}
        @contextmanager
        def native_inputs(plan, receipt, **arguments):
            self.assertIs(cap, arguments["completed_frozen"])
            self.events.append("native-enter")
            yield {"original": self.root / "original", "stage": self.root / "package",
                "receiptPath": receipt, "receipt": self.receipt, "receiptBytes": b"original receipt",
                "completedCapture": compact,
                "packageArtifact": {"artifactId": 17, "artifactSha256": "sha256:" + "2" * 64},
                "binaryArtifact": {"artifactId": 18, "artifactSha256": "sha256:" + "5" * 64},
                "sdk": {"directory": self.root / "sdk", "compatibility": {"contract": {"digest": "sha256:" + "3" * 64}}}}
            self.events.append("native-exit")
            if self.mutation == "native-exit":
                raise ValueError("native inputs changed")
        def checkout(*_):
            self.assertEqual(["native-enter", "worker", "replay", "native-exit"], self.events)
            self.events.append("checkout")
        with patch.object(workflow, "verified_completed_ios_package", side_effect=native_inputs), \
                patch.object(self, "originals", side_effect=AssertionError("No old package capture")), \
                patch.object(self, "original_binary", side_effect=AssertionError("No old binary capture")), \
                patch.object(self, "checkout", side_effect=checkout):
            result = self.execute(completed_frozen=cap)
            self.assertEqual({"fixture": "finalized"}, result["shard"])
            self.assertEqual({"completed"}, {p.name for p in (self.destination / "originals").iterdir()})
            self.reset_outputs()
            self.mutation = "native-exit"
            with self.assertRaisesRegex(ValueError, "native inputs changed"):
                self.execute(completed_frozen=cap)
            self.assertFalse((self.destination / "shard").exists())

    def test_recovered_worker_skips_production_and_finalizes_only_after_native_exit(self):
        cap = SimpleNamespace(envelope=lambda record: {"receipt": self.receipt, "receiptBytes": b"original receipt"})
        compact = self.root / "compact"
        compact.mkdir()
        (compact / "completed-package.json").write_bytes(b"synthetic native closure")
        (compact / "package-receipt.json").write_bytes(b"original receipt")
        @contextmanager
        def native_inputs(plan, receipt, **kwargs):
            self.assertIs(cap, kwargs["completed_frozen"])
            self.events.append("native-enter")
            yield {"original": self.root / "original", "completedCapture": compact,
                "packageArtifact": {"artifactId": 17, "artifactSha256": "sha256:" + "2" * 64},
                "binaryArtifact": {"artifactId": 18, "artifactSha256": "sha256:" + "5" * 64}}
            self.events.append("native-exit")
            if self.mutation == "native-exit":
                raise ValueError("native exit rejected")
        def recover(plan, phase, producer, inputs, destination, **kwargs):
            self.assertEqual(self.expected_producer, producer)
            self.assertEqual(self.ready, phase)
            self.events.append("recovered-full-replay")
            archive = destination / "recovery/production-worker.zip"
            archive.parent.mkdir()
            archive.write_bytes(b"one retained production upload")
            stage = self.root / "stage"
            workflow.write_canonical_json(stage / "outputs/validation/apple-validation.json", {"synthetic": "content"})
            return {"stage": stage, "content": {"synthetic": "content"}, "evidenceArchive": archive,
                "evidenceSha256": workflow.sha256_file(archive), "outputInventory": workflow.regular_file_inventory(stage)}
        def checkout(*_):
            self.assertEqual(["native-enter", "recovered-full-replay", "native-exit"], self.events)
            self.events.append("checkout")
        def finalize(**kwargs):
            self.assertEqual("checkout", self.events[-1])
            self.assertEqual(self.expected_producer, kwargs["producer"])
            self.assertEqual({"selection", "originals", "recovery"}, {p.name for p in self.destination.iterdir()})
            self.events.append("finalize")
            return {"fixture": "new recovery receipt"}
        with patch.object(workflow, "verified_completed_ios_package", side_effect=native_inputs), \
                patch.object(workflow, "validation_recovery_origin", return_value={"fixture": "candidate"}), \
                patch.object(workflow.product_reuse, "_validate_plan", return_value={"fixture": "current plan"}), \
                patch.object(workflow, "_recover_validation", side_effect=recover), \
                patch.object(self, "worker", side_effect=AssertionError("Must not repeat production")), \
                patch.object(self, "replay", side_effect=AssertionError("Must not repeat recovery replay")), \
                patch.object(self, "checkout", side_effect=checkout), patch.object(self, "finalize", side_effect=finalize):
            result = self.execute(completed_frozen=cap)
            self.assertEqual(self.destination / "recovery/production-worker.zip", result["evidenceArchive"])
            self.assertEqual("finalize", self.events[-1])
            self.reset_outputs()
            self.mutation = "native-exit"
            with self.assertRaisesRegex(ValueError, "native exit rejected"):
                self.execute(completed_frozen=cap)
            self.assertNotIn("finalize", self.events)

    def test_native_authority_without_package_retains_the_legacy_full_gates(self):
        cap = SimpleNamespace(envelope=lambda record: None)
        self.execute(completed_frozen=cap)
        self.assertEqual(["original-enter", "binary-enter", "worker", "replay",
                          "binary-exit", "original-exit", "checkout", "finalize"], self.events)

    def test_selected_original_lifetime_and_validation_sources(self):
        result = self.execute()
        self.assertEqual(self.destination / "execution/apple-validation-evidence.zip", result["evidenceArchive"])
        self.assertEqual(workflow.sha256_file(result["evidenceArchive"]), result["evidenceSha256"])
        self.assertEqual(["original-enter", "binary-enter", "worker", "replay",
                          "binary-exit", "original-exit", "checkout", "finalize"], self.events)
        self.assertEqual({"synthetic": "semantic projection"}, result["content"])
        self.assertFalse(self.sources.exists())
        self.assertEqual({"fixture": "finalized"}, result["shard"])
        self.assertTrue((self.destination / "shard/fixture.json").is_file())
        self.assertEqual(b"original worker diagnostics\n", (self.destination / "worker/gradle.log").read_bytes())
        for name, inventory in self.source_inventories.items():
            self.assertEqual(inventory, workflow.regular_file_inventory(self.captures[name], allow_empty=True))

    def test_metadata_admissions_reach_state_only_and_are_not_serialized(self):
        admissions = {"sdk_facade_metadata_admission": object(),
                      "sdk_android_metadata_admission": object()}
        result = self.execute(**admissions)
        self.assertEqual({"fixture": "finalized"}, result["shard"])
        for name, value in admissions.items():
            self.assertIs(value, self.state_options[name])
            self.assertNotIn(name.encode(),
                (self.destination / "context/execution-context.json").read_bytes())
            self.assertNotIn(name.encode(), (self.destination / "worker/execution.json").read_bytes())

    def test_cli_metadata_policy_context_wraps_execute_and_fails_closed(self):
        for mode in ("absent", "present", "error"):
            policy = self.root / (mode + ".json") if mode != "absent" else None
            parsed = SimpleNamespace(plan=self.plan, repository_root=self.root,
                tooling_keyring=None, tooling_keys_directory=None,
                package_artifact_id=None, package_artifact_sha256=None,
                binary_artifact_id=None, binary_artifact_sha256=None,
                sdk_apple_validation_policy=None,
                sdk_facade_metadata_policy=policy, sdk_android_metadata_policy=policy)
            admissions = ({"sdk_facade_metadata_admission": object(),
                           "sdk_android_metadata_admission": object()}
                          if mode == "present" else {})
            events = []

            @contextmanager
            def options(arguments):
                self.assertIs(self.plan, arguments["plan"])
                self.assertIs(self.root, arguments["repository_root"])
                arguments.pop("sdk_facade_metadata_policy")
                arguments.pop("sdk_android_metadata_policy")
                if mode == "error":
                    raise ValueError("metadata policy rejected")
                events.append("enter")
                try:
                    yield admissions
                finally:
                    events.append("exit")

            def run(**arguments):
                self.assertEqual(["enter"], events)
                for name in ("sdk_facade_metadata_admission", "sdk_android_metadata_admission"):
                    if name in admissions:
                        self.assertIs(admissions[name], arguments[name])
                    else:
                        self.assertNotIn(name, arguments)
                self.assertNotIn("sdk_facade_metadata_policy", arguments)
                self.assertNotIn("sdk_android_metadata_policy", arguments)
                events.append("execute")

            with self.subTest(mode=mode), \
                    patch.object(workflow.argparse.ArgumentParser, "parse_args", return_value=parsed), \
                    patch.object(workflow, "add_metadata_admission_arguments") as add, \
                    patch.object(workflow, "metadata_admission_options", side_effect=options), \
                    patch.object(workflow, "execute", side_effect=run) as execute:
                if mode == "error":
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        workflow.main([])
                    execute.assert_not_called()
                else:
                    self.assertEqual(0, workflow.main([]))
                    self.assertEqual(["enter", "execute", "exit"], events)
                add.assert_called_once()

    def test_missing_original_locators_use_selected_package_then_its_exact_binary_predecessor(self):
        cases = (
            (None, None, None, None, ("package", "binary")),
            (None, None, 18, "sha256:" + "5" * 64, ("package",)),
            (17, "sha256:" + "2" * 64, None, None, ("binary",)),
        )
        for package_id, package_digest, binary_id, binary_digest, expected in cases:
            self.reset_outputs()
            calls = []

            def locate(receipt, *, trusted_workflow_sha, environ, token):
                receipt = Path(receipt)
                self.assertEqual(self.arguments["trusted_workflow_sha"], trusted_workflow_sha)
                self.assertIs(self.arguments["environ"], environ)
                self.assertEqual(self.arguments["token"], token)
                if receipt.name == "package-receipt.json":
                    self.assertEqual([], self.events)
                    self.assertEqual(b"original receipt", receipt.read_bytes())
                    self.assertNotEqual(self.root, receipt.parent)
                    calls.append(("package", receipt.read_bytes()))
                    self.events.append("package-locate")
                    return {"artifact_id": 17, "artifact_sha256": "sha256:" + "2" * 64}
                self.assertEqual(self.binary / "phase-receipt.json", receipt)
                self.assertEqual(b"exact binary receipt", receipt.read_bytes())
                self.assertEqual("original-enter", self.events[-1])
                calls.append(("binary", receipt.read_bytes()))
                self.events.append("binary-locate")
                return {"artifact_id": 18, "artifact_sha256": "sha256:" + "5" * 64}

            with self.subTest(expected=expected), patch(
                "sdk_apple_upload_locator.locate_original_apple_upload", side_effect=locate,
            ) as lookup:
                result = self.execute(package_artifact_id=package_id,
                    package_artifact_sha256=package_digest, binary_artifact_id=binary_id,
                    binary_artifact_sha256=binary_digest)
            self.assertEqual(expected, tuple(name for name, _ in calls))
            self.assertEqual(len(expected), lookup.call_count)
            self.assertEqual({"fixture": "finalized"}, result["shard"])
            if "package" in expected:
                self.assertLess(self.events.index("package-locate"), self.events.index("original-enter"))
            if "binary" in expected:
                self.assertLess(self.events.index("original-enter"), self.events.index("binary-locate"))
                self.assertLess(self.events.index("binary-locate"), self.events.index("binary-enter"))

    def test_original_locator_failures_never_fallback_or_finalize(self):
        for phase, changes in (
            ("package", {"package_artifact_id": None, "package_artifact_sha256": None}),
            ("binary", {"binary_artifact_id": None, "binary_artifact_sha256": None}),
        ):
            self.reset_outputs()

            def reject(receipt, **arguments):
                receipt = Path(receipt)
                if phase == "package":
                    self.assertEqual(b"original receipt", receipt.read_bytes())
                    self.assertEqual([], self.events)
                else:
                    self.assertEqual(self.binary / "phase-receipt.json", receipt)
                    self.assertEqual("original-enter", self.events[-1])
                self.events.append(f"{phase}-lookup-failed")
                raise ValueError(f"{phase} locator rejected")

            with self.subTest(phase=phase), patch(
                "sdk_apple_upload_locator.locate_original_apple_upload", side_effect=reject,
            ) as lookup, self.assertRaisesRegex(ValueError, f"{phase} locator rejected"):
                self.execute(**changes)
            lookup.assert_called_once()
            self.assertNotIn("worker", self.events)
            self.assertNotIn("finalize", self.events)
            self.assertFalse((self.destination / "shard").exists())

    def test_partial_locator_pairs_and_signing_secret_fail_before_state_or_finalization(self):
        invalid_pairs = (
            ({"package_artifact_id": None}, "ID and digest"),
            ({"package_artifact_sha256": None}, "ID and digest"),
            ({"binary_artifact_id": None}, "ID and digest"),
            ({"binary_artifact_sha256": None}, "ID and digest"),
            ({"package_artifact_id": True}, "artifact ID"),
            ({"binary_artifact_sha256": "not-a-digest"}, "artifact digest"),
        )
        for changes, message in invalid_pairs:
            arguments = {**self.arguments, **changes}
            with self.subTest(changes=changes), patch.dict(os.environ, {}, clear=True), \
                    patch.object(workflow.product_reuse, "_verified_product_state") as state, \
                    self.assertRaisesRegex(ValueError, message):
                workflow.execute(self.plan, self.root, self.root, self.destination, **arguments)
            state.assert_not_called()
            self.assertFalse(self.destination.exists())

        for supplied, live in ((True, False), (False, True)):
            environment = dict(self.arguments["environ"])
            if supplied:
                environment[SIGNING_SECRET] = ""
            with self.subTest(supplied=supplied), patch.dict(
                    os.environ, {SIGNING_SECRET: ""} if live else {}, clear=True), \
                    patch.object(workflow.product_reuse, "_verified_product_state") as state, \
                    self.assertRaisesRegex(ValueError, "signing-secret"):
                workflow.execute(self.plan, self.root, self.root, self.destination,
                    **{**self.arguments, "environ": environment})
            state.assert_not_called()
            self.assertFalse(self.destination.exists())

        self.mutation = "late-secret"
        try:
            with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "signing-secret"):
                self.execute()
            self.assertIn("replay", self.events)
            self.assertNotIn("checkout", self.events)
            self.assertNotIn("finalize", self.events)
            self.assertFalse((self.destination / "shard").exists())
        finally:
            self.arguments["environ"].pop(SIGNING_SECRET, None)

    def test_hosted_worker_preflight_receives_the_job_environment_before_state_admission(self):
        # S91: the macOS iOS jobs reclaim unused hosted toolchains only from the job's own environment.
        import runtime_reference_transport as transport
        environ = {**self.arguments["environ"], "GITHUB_ACTIONS": "true", "RUNNER_OS": "macOS",
                   "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_JOB": "sdk-ios-validation"}
        discovery = self.root / "discovery"
        discovery.mkdir()
        with patch.object(transport, "sdk_ios_worker_preflight", side_effect=ValueError("capacity stop")) as preflight, \
                patch.object(workflow.product_reuse, "_verified_product_state") as gate, \
                self.assertRaisesRegex(ValueError, "capacity stop"):
            workflow.execute(self.plan, discovery, None, self.destination, **{**self.arguments, "environ": environ})
        self.assertEqual("ios-arm64", preflight.call_args.args[0])
        self.assertIs(environ, preflight.call_args.kwargs["environ"])
        gate.assert_not_called()

    def test_rejects_wrong_target_key_and_package_version_before_worker(self):
        for changes in ({"target": "ios"}, {"expected_build_key": "wrong"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.execute(**changes)
        self.receipt["productVersion"] = "0.8.1"
        with self.assertRaisesRegex(ValueError, "identity/version"):
            self.execute()
        self.assertEqual([], self.events)

    def test_failure_and_mutations_never_return_admission(self):
        for mutation in ("worker", "context", "source", "plan", "archive", "archive-context", "gate",
                         "stage-exit", "content", "retained-exit", "retained-raw-exit", "selection-exit",
                         "execution-context-exit", "worker-diagnostics-exit"):
            self.reset_outputs()
            self.mutation = mutation
            self.plan.write_bytes(b"original plan")
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.execute()
            self.assertFalse(self.sources.exists())
            self.assertNotIn("finalize", self.events)
            self.assertFalse((self.destination / "shard").exists())

    def test_binary_native_gate_and_exact_package_predecessor_are_required(self):
        for mutation in ("binary-gate", "binary-receipt", "binary-stage", "binary-exit"):
            self.reset_outputs()
            self.mutation = mutation
            self.events.clear()
            (self.recovered_binary / "framework").write_bytes(b"exact binary predecessor")
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.execute()
            if mutation != "binary-exit":
                self.assertNotIn("worker", self.events)
            self.assertNotIn("finalize", self.events)
            self.assertFalse((self.destination / "shard").exists())

    def test_non_pr_finalizer_uses_release_and_finalizer_failure_does_not_publish_shard(self):
        self.verified.producer["event"] = "merge_group"
        self.verified.producer["pullRequest"] = None
        self.expected_producer["event"] = "merge_group"
        self.expected_producer["pullRequest"] = None
        self.assertEqual({"fixture": "finalized"}, self.execute()["shard"])
        self.reset_outputs()
        self.mutation = "finalizer"
        with self.assertRaisesRegex(ValueError, "finalizer rejected"):
            self.execute()
        self.assertEqual("finalize", self.events[-1])
        self.assertFalse((self.destination / "shard").exists())

    def test_late_checkout_failure_after_original_exits_prevents_finalization(self):
        self.mutation = "late-checkout"
        with self.assertRaisesRegex(ValueError, "late checkout changed"):
            self.execute()
        self.assertEqual("checkout", self.events[-1])
        self.assertNotIn("finalize", self.events)
        self.assertFalse((self.destination / "shard").exists())

    def test_real_execution_context_rejects_wrong_rust_host_before_finalization(self):
        # The native authority seam is mocked; rejection must come from the real
        # context verifier after the successful worker, before semantic replay.
        self.arguments["rust_host"] = "x86_64-unknown-linux-gnu"
        with self.assertRaisesRegex(ValueError, "fixed macOS ARM64 Rust host"):
            self.execute()
        self.assertIn("worker", self.events)
        self.assertNotIn("replay", self.events)
        self.assertNotIn("checkout", self.events)
        self.assertNotIn("finalize", self.events)
        self.assertFalse((self.destination / "shard").exists())


if __name__ == "__main__":
    unittest.main()
