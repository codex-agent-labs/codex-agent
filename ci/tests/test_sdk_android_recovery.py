"""Exercise Android action and CLI callers against the real reuse gates offline."""

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import re
import textwrap
import unittest
from unittest.mock import patch

from ci import sdk_android_core14_caller as caller, sdk_android_core14_fresh_inputs as fresh
from ci.tests import test_completed_frozen_reuse as frozen, test_sdk_core_metadata_bootstrap as core
from products.inventory import canonical_json_bytes, sha256_bytes, write_canonical_json
import product_reuse
import reuse_qualification
import sdk_core_metadata_same_campaign as campaign
import sdk_facade_original_inputs as originals


ACTIONS = Path(__file__).resolve().parents[2] / ".github/actions"
KEY = frozen.POLICY


class AndroidRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.inputs = f = core.CoreMetadataBootstrapTest()
        recovery = frozen.CompletedFrozenReuseTest()
        for fixture in (f, recovery):
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
        cap, _ = recovery.fetched(f.base)
        self.policy = f.base / "completed.json"
        write_canonical_json(self.policy, dict(schemaVersion=1, kind="completed-frozen-reuse",
            consumerCommit="c" * 40, verifierPolicySha256=KEY, artifactId=71, artifactSha256=KEY,
            runId=72, runAttempt=1, signerCommit="b" * 40, sourceCommit="a" * 40))
        producer = next(iter(recovery.receipts.values()))["producer"]
        write_canonical_json(f.discovery / "producer.json", producer)
        self.receipt = f.root / "build/sdk-core-metadata-worker/shard/phase-receipt.json"
        self.receipt.parent.mkdir(parents=True)
        receipt = dict(product="sdk", component="sdk-core", phase="metadata", target="common",
                       buildKey=KEY, producer=producer)
        write_canonical_json(self.receipt, receipt)
        self.context = dict(repositoryRoot="/original", metadataRequest="/original/private/request.json")
        self.after = f.root / "after"
        self.after.mkdir()
        controls = (
            patch.dict(os.environ, GITHUB_TOKEN="offline", CODEX_AGENT_COMPLETED_REUSE_POLICY=str(self.policy)),
            patch.object(product_reuse, "_validate_plan", return_value=dict(
                remoteBuildAuthorized=True, event="pull_request", validationCommit="d" * 40)),
            patch.object(product_reuse, "_consumer", return_value=dict(kind="ci", producer=producer)),
            patch.object(reuse_qualification, "fetch_completed_frozen", return_value=(cap, {})),
            patch.object(fresh, "validate_phase_receipt", return_value=receipt),
            patch.object(campaign, "validate_phase_receipt", return_value=receipt),
            patch.object(product_reuse, "_relocated_wave_control", return_value={"repositoryRevision": "0" * 40}))
        for control in controls:
            control.start()
            self.addCleanup(control.stop)
        for name in ("_validate_plan", "_consumer", "_relocated_wave_control"):
            control = patch.object(originals.product_reuse, name, getattr(product_reuse, name))
            control.start()
            self.addCleanup(control.stop)

    def prepare_action(self, apple=""):
        f = self.inputs
        source = (ACTIONS / "sdk-android-core14-caller/action.yml").read_text()
        code = source.split("    - id: prepare\n")[1].split("<<'PY'\n")[1].split("\n        PY")[0]
        env = dict(GITHUB_WORKSPACE=f.root, CALLER_DIR=f.base, PLAN=f.plan, DISCOVERY=f.discovery,
            BEFORE_STATE=f.state, METADATA_BUILD_KEY=KEY, METADATA_RECEIPT_SHA256=sha256_bytes(self.receipt.read_bytes()),
            METADATA_ARTIFACT_ID=22, METADATA_ARTIFACT_SHA256=KEY,
            METADATA_ORIGINAL_CONTEXT=canonical_json_bytes(self.context).decode().strip(),
            SDK_INPUTS_ID=9, SDK_INPUTS_SHA256=KEY, TRUSTED_WORKFLOW_SHA="d" * 40,
            SDK_VALIDATION_TOOLING=f.tooling, KEYRING=f.root / "keys.json", KEYS_DIRECTORY=f.root / "keys",
            APPLE_POLICY=apple)
        for target in ("IOS_ARM64 IOS_SIMULATOR_ARM64 LINUX_ARM64 LINUX_X64 MACOS_ARM64 MACOS_X64 WINDOWS_X64").split():
            env[target + "_ARCHIVE"] = target
        with patch.dict(os.environ, {k: str(v) for k, v in env.items()}):
            exec(textwrap.dedent(code), {})

    def test_collectors_recheck_core_worker_against_wave14_selection(self):
        from ci import sdk_workflow
        from ci.tests.test_sdk_family_actions import SdkFamilyActionsTest
        from ci.tests.test_sdk_metadata_reuse_admission import MetadataReuseAdmissionTest
        from ci.tests.test_sdk_worker_collection import SdkWorkerCollectionTest
        from contextlib import chdir
        import shutil
        worker = SdkWorkerCollectionTest()
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        _, ready, shard, _, _ = worker.shard("metadata", component="sdk-core", target="common")
        family = SdkFamilyActionsTest()
        family.setUp()
        f = self.inputs
        replay = dict(caller=dict(buildKey=ready["buildKey"], receiptSha256=KEY, artifactId=7,
            artifactSha256=KEY, originalContext=self.context, sdkInputsArtifactId=8, sdkInputsArtifactSha256=KEY),
            parent=dict(artifactId=6, artifactSha256=KEY, stateWave=0, sdkStateWave=13))
        original = f.root / "original"
        (original / "product-resume-inputs/plan").mkdir(parents=True)
        (original / "product-resume-inputs/plan/impact-plan.json").write_bytes(f.plan.read_bytes())
        (original / "product-resume-state").mkdir()

        def capture(plan, destination, **kwargs):
            if kwargs["sdk_state_wave"] == 18:
                shutil.copytree(original, destination / "original")
                (destination / "original/runtime-state").mkdir()
                return
            self.assertEqual(13, kwargs["sdk_state_wave"])
            self.assertEqual(6, kwargs["artifact_id"])
            shutil.copytree(original, destination / "original")
            (destination / "original/runtime-state").mkdir()

        def workers(plan, discovery, state, destination, **kwargs):
            if kwargs["sdk_family"] != "core-metadata":
                return {"rows": []}
            shutil.copytree(shard, destination / "shard")
            return {"rows": [dict(result="success", shardDirectory="shard", artifact=dict(id=7, digest=KEY))]}

        def replay_state(*args, **kwargs):
            MetadataReuseAdmissionTest().run_route("sdk-core", "retained", kwargs.get("sdk_facade_metadata_admission"))

        with chdir(f.root), patch.object(product_reuse, "collect_runtime_workers", side_effect=workers), \
                patch.object(product_reuse, "capture_runtime_resume_upload", side_effect=capture), \
                patch.object(product_reuse, "_verified_product_state", side_effect=replay_state):
            for wave, phase in enumerate(("binary", "package", "validation", "metadata"), 15):
                with self.subTest(wave=wave):
                    result, args, _, output = family.run_action("collect", PRODUCT="sdk",
                        SDK_FAMILY="android-" + phase, WAVE=str(wave), COLLECT_INPUT_ROOT=str(original),
                        SDK_VALIDATION_TOOLING=str(f.tooling), CORE_METADATA_REPLAY=canonical_json_bytes(replay).decode().strip())
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args[args.index("--destination") + 1] = str(f.root / str(wave))
                    args[args.index(output)] = str(f.base / "output")
                    with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                        sdk_workflow.main([*args[3:], "--repository-root", str(f.root)])
                    self.assertIn("Collected Core metadata differs", error.getvalue())

            from ci import sdk_completion
            with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                sdk_completion._capture_main(["--plan", str(f.plan), "--sdk-state-wave", "18",
                    "--artifact-id", "18", "--artifact-sha256", KEY, "--trusted-workflow-sha", "d" * 40,
                    "--destination", str(f.root / "completion"), "--repository-root", str(f.root),
                    "--github-output", str(f.base / "output"), "--sdk-validation-tooling", str(f.tooling),
                    "--core-metadata-replay", canonical_json_bytes(replay).decode().strip()])
            self.assertIn("Collected Core metadata differs", error.getvalue())

    def test_package_capture_leaves_core13_a_fresh_destination(self):
        from ci.tests.test_sdk_family_actions import SdkFamilyActionsTest
        from ci import sdk_workflow
        from contextlib import chdir
        action = SdkFamilyActionsTest()
        action.setUp()
        root = self.inputs.root
        (root / "build/runtime-plan").mkdir()
        (root / "build/runtime-plan/impact-plan.json").write_bytes(b"plan")
        caller_action = (ACTIONS / "sdk-android-core14-caller/action.yml").read_text()
        before = caller_action.split("    - id: before\n")[1].split("    - uses:")[0]
        selected = re.search(r"destination: (\S+)", before)
        with chdir(root), patch.object(sdk_workflow.product_reuse, "_validate_plan",
                side_effect=ValueError("reached plan verification")):
            for wave, family in (("15", "android-package"), ("13", "core-metadata")):
                result, args, _, _ = action.run_action("capture", STATE_PRODUCT="sdk", SDK_FAMILY=family,
                    SDK_STATE_WAVE=wave, CAPTURE_DESTINATION=selected[1] if wave == "13" and selected else "")
                self.assertEqual(result.returncode, 0, result.stderr)
                with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                    sdk_workflow.main([*args[3:], "--repository-root", str(root)])
                self.assertIn("reached plan verification", error.getvalue())
                if wave == "15":
                    (root / args[args.index("--destination") + 1]).mkdir()

    def test_prepare_rejects_wrong_completed_revision(self):
        with self.assertRaisesRegex(reuse_qualification.QualificationIncompatible, "checked Git revision"):
            self.prepare_action()

    def test_prepare_admits_canonical_apple_policy(self):
        from products.sdk_apple_validation_admission import AppleValidationAdmission
        apple = self.inputs.base / "apple.json"
        policy = {name: "/" + name for name in ("plan", "attestationPublicKey", "keyring",
            "keysDirectory", "toolingEvidence", "toolingPublicKey", "javaExecutable",
            "toolingKeyring", "toolingKeysDirectory")}
        write_canonical_json(apple, dict(policy, attestationTrustDomain="development", toolingTrustDomain="release"))

        def admit(plan, discovery, state, root, *args, **kwargs):
            AppleValidationAdmission(state, [], repository=root, policy_revision="d" * 40,
                policy=kwargs["sdk_apple_validation_policy"], completed_frozen=kwargs["completed_frozen"])
            raise StopIteration("Apple policy admitted")

        with patch.object(product_reuse, "_verified_product_state", side_effect=admit), \
                self.assertRaisesRegex(StopIteration, "Apple policy admitted"):
            self.prepare_action(apple)

    def test_worker_rejects_wrong_completed_revision(self):
        f = self.inputs
        policy, context = f.base / "replay", f.base / "context"
        write_canonical_json(context, self.context)
        write_canonical_json(policy, dict(plan=str(f.plan), validations={}, toolingEvidence="/e",
            toolingPublicKey="/p", javaExecutable="/j", toolingTrustDomain="release",
            toolingKeyring="/k", toolingKeysDirectory="/d"))
        argv = ["--plan", f.plan, "--discovery-root", f.discovery, "--before-state-root", f.state,
            "--after-state-root", self.after, "--metadata-receipt", self.receipt,
            "--replay-policy", policy, "--original-context", context, "--repository-root", f.root,
            "--android-runtime-archive", f.plan, "--expected-build-key", KEY, "--expected-metadata-build-key", KEY,
            "--expected-metadata-receipt-sha256", sha256_bytes(self.receipt.read_bytes()),
            "--expected-metadata-artifact-id", 22, "--expected-metadata-artifact-sha256", KEY,
            "--trusted-workflow-sha", "d" * 40, "--completed-frozen-policy", self.policy]
        for mode in ("preflight", "execute"):
            args = argv + (["--destination", f.root / "out"] if mode == "execute" else [])
            with self.subTest(mode=mode), patch.object(originals, "_fresh_policy_sources", return_value=({}, {})), \
                    redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                caller.main([mode, *map(str, args)])
            self.assertIn("checked Git revision", error.getvalue())
