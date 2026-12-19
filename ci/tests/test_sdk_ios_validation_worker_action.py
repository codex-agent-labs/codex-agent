"""Execute action snippets with mocked host/process boundaries; no Apple tools."""

import json
import os
from pathlib import Path
import re
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci"))
from products.inventory import canonical_json_bytes

KEY, TREE = "sha256:" + "a" * 64, "b" * 40


class IosValidationWorkerActionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.action = (ROOT / ".github/actions/sdk-ios-validation-worker/action.yml").read_text()

    def block(self, name):
        match = re.search(rf"(?ms)^    - id: {re.escape(name)}\n.*?(?=^    - |\Z)", self.action)
        self.assertIsNotNone(match, name)
        return match[0]

    def source(self, name):
        block = textwrap.dedent(self.block(name))
        match = re.search(r"(?ms)^ +python3 -B - <<'PY'\n(.*?)^ +PY$", block)
        self.assertIsNotNone(match, name)
        return textwrap.dedent(match[1])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ios-validation-action-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.policy = {"evidence": "/caller/tooling", "publicKey": "/caller/tooling.pub",
            "javaExecutable": "/caller/java", "requiredTrustDomain": "release",
            "keyring": "/caller/tooling-keyring", "keysDirectory": "/caller/tooling-keys"}
        self.policy_path = self.root / "policy.json"
        self.policy_path.write_bytes(canonical_json_bytes(self.policy))
        self.plan = self.root / "plan.json"
        self.plan.write_bytes(canonical_json_bytes({"validationTree": TREE}))
        self.output = self.root / "output"
        self.rows = [{"product": "sdk", "component": "sdk-ios", "phase": "validation", "target": target,
                      "buildKey": KEY, "runner": "macos-26", "runnerOs": "macOS", "runnerArch": "ARM64"}
                     for target in ("ios-arm64", "ios-simulator-arm64")]
        self.environment = {"SDK_VALIDATION_TOOLING": str(self.policy_path), "SDK_APPLE_VALIDATION_POLICY": "",
            "GITHUB_OUTPUT": str(self.output), "PLAN": str(self.plan), "MATRIX": json.dumps({"include": self.rows}),
            "REQUIRED": "true", "TARGET": "ios-arm64", "BUILD_KEY": KEY, "TREE": TREE,
            "GITHUB_WORKSPACE": str(ROOT), "DISCOVERY": "/captured/discovery", "STATE": "/captured/state",
            "PACKAGE_ARTIFACT_ID": "91", "PACKAGE_ARTIFACT_SHA256": "sha256:" + "c" * 64,
            "BINARY_ARTIFACT_ID": "92", "BINARY_ARTIFACT_SHA256": "sha256:" + "d" * 64,
            "TRUSTED_WORKFLOW_SHA": "e" * 40, "POLICY_REVISION": "f" * 40,
            "DEVELOPER_DIR": "/caller/Xcode/Contents/Developer", "GITHUB_TOKEN": "observer-token"}

    def run_snippet(self, name, *, host="macos-arm64"):
        with patch.dict(os.environ, self.environment, clear=True), \
                patch("native_wrappers.host_classifier", return_value=host):
            exec(compile(self.source(name), f"ios-validation-action-{name}", "exec"), {})

    def pin(self):
        self.run_snippet("policy")
        values = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.environment.update(POLICY_SHA256=values["policy_sha256"], APPLE_POLICY_SHA256=values["apple_policy_sha256"])
        self.output.unlink()

    def test_capture_and_identity_before_setup_and_complete_attempt_unique_upload(self):
        positions = [self.action.index(value) for value in ("- id: policy", "- id: captured", "- id: identity",
                    "uses: ./.github/actions/setup-kmp", "- id: execute")]
        self.assertEqual(sorted(positions), positions)
        execute = self.block("execute")
        self.assertIn("uses: ./.github/actions/hydrated-evidence-cache", execute)
        self.assertIn("mode: execute", execute)
        captured = self.block("captured")
        for value in ("product: sdk", "sdk-family: ios-validation",
                      "sdk-validation-tooling: ${{ inputs.sdk-validation-tooling }}",
                      "sdk-apple-validation-policy: ${{ inputs.sdk-apple-validation-policy }}"):
            self.assertIn(value, captured)
        for value in ("cache-read-only: 'true'", "product-worker: 'true'", "xcode-fingerprint: auto",
                      "if: always() && (steps.identity.outcome == 'success' || steps.policy.outputs.retained_original == 'true')",
                      "name: codex-agent-sdk-worker-sdk-ios-validation-${{ inputs.target }}-${{ steps.policy.outputs.retained_key_hex || steps.identity.outputs.key_hex }}-${{ inputs.tree }}-attempt-${{ github.run_attempt }}",
                      "path: build/sdk-ios-validation-worker", "include-hidden-files: true", "overwrite: false",
                      "compression-level: 0", "if-no-files-found: warn"):
            self.assertIn(value, self.action)
        for forbidden in ("secrets.", "PRIVATE_KEY", "ssh-keygen", "xcodebuild", "gradlew ", "--sdk-inputs-artifact"):
            self.assertNotIn(forbidden, self.action)

    def test_both_targets_accept_their_exact_row_from_two_target_election(self):
        self.pin()
        for target in ("ios-arm64", "ios-simulator-arm64"):
            self.environment["TARGET"] = target
            self.run_snippet("identity")
            self.assertEqual("key_hex=" + "a" * 64 + "\n", self.output.read_text())
            self.output.unlink()

    def test_simulator_boot_overlaps_capture_but_does_not_claim_readiness_or_tests(self):
        import subprocess
        identifier = '88931AEA-62E6-447F-8697-DCE00A671384'
        runtime = {'name': 'iOS 26.5', 'identifier': 'runtime', 'isAvailable': True}
        device = {'deviceTypeIdentifier': 'com.apple.CoreSimulator.SimDeviceType.iPhone-17',
                  'isAvailable': True, 'udid': identifier, 'state': 'Shutdown'}
        self.assertLess(self.action.index('id: policy'), self.action.index('id: prewarm'))
        self.assertLess(self.action.index('id: prewarm'), self.action.index('id: captured'))
        self.assertIn('DEVELOPER_DIR: ${{ inputs.developer-directory }}', self.block('prewarm'))
        for state in ('Shutdown', 'Booting', 'Booted'):
            responses = [{'runtimes': [{**runtime, 'isAvailable': False}, runtime]},
                         {'devices': {'runtime': [{**device, 'isAvailable': False},
                                                  {**device, 'state': state}, {**device, 'udid': 'other'}]}}]
            with self.subTest(state=state), patch('subprocess.check_output',
                    side_effect=[json.dumps(row) for row in responses]) as observe, \
                    patch('subprocess.run') as boot:
                self.run_snippet('prewarm')
                self.assertEqual([(['/usr/bin/xcrun', 'simctl', 'list', '-j', kind],)
                                  for kind in ('runtimes', 'devices')], [c.args for c in observe.call_args_list])
                if state == 'Shutdown':
                    boot.assert_called_once_with(['/usr/bin/xcrun', 'simctl', 'boot', identifier], check=True)
                else:
                    boot.assert_not_called()
            self.assertFalse(self.output.exists())
        for changes in ({'isAvailable': False}, {'udid': 'bad'}, {'state': 'Shutting Down'}):
            with self.subTest(changes=changes), patch('subprocess.check_output', side_effect=[
                    json.dumps({'runtimes': [runtime]}),
                    json.dumps({'devices': {'runtime': [{**device, **changes}]}})]), \
                    patch('subprocess.run') as boot, self.assertRaises(ValueError):
                self.run_snippet('prewarm')
            boot.assert_not_called()
        with patch('subprocess.check_output', return_value='{"runtimes":[]}'), \
                self.assertRaises(ValueError):
            self.run_snippet('prewarm')
        with patch('subprocess.check_output', side_effect=[json.dumps({'runtimes': [runtime]}),
                json.dumps({'devices': {'runtime': [device]}})]), \
                patch('subprocess.run', side_effect=subprocess.CalledProcessError(1, 'boot')), \
                self.assertRaises(subprocess.CalledProcessError):
            self.run_snippet('prewarm')

    def test_wrong_host_election_target_key_tree_or_changed_policy_reject_before_output(self):
        self.pin()
        baseline = dict(self.environment)
        cases = [{"TARGET": "ios"}, {"BUILD_KEY": "sha256:" + "c" * 64}, {"TREE": "d" * 40},
                 {"REQUIRED": "false"}, {"POLICY_SHA256": "sha256:" + "0" * 64},
                 {"MATRIX": json.dumps({"include": []})},
                 {"MATRIX": json.dumps({"include": [self.rows[0], self.rows[0]]})},
                 {"MATRIX": json.dumps({"include": [{**self.rows[0], "phase": "package"}]})},
                 {"MATRIX": json.dumps({"include": [{**self.rows[0], "runnerArch": "X64"}]})}]
        for changes in cases:
            self.environment = {**baseline, **changes}
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.run_snippet("identity")
            self.assertFalse(self.output.exists())
        self.environment = baseline
        with self.assertRaises(ValueError): self.run_snippet("identity", host="macos-x64")
        self.assertFalse(self.output.exists())

    def test_fixed_cli_exact_original_locators_tooling_and_environment(self):
        self.pin()
        for target in ("ios-arm64", "ios-simulator-arm64"):
            self.environment["TARGET"] = target
            def process(argv, **kwargs):
                self.assertEqual([sys.executable, "-B", "-m", "ci.sdk_workflow", "ios-validation"], argv[:5])
                fields = dict(zip(argv[5::2], argv[6::2]))
                self.assertEqual({"--plan": str(self.plan), "--discovery-root": "/captured/discovery",
                    "--state-root": "/captured/state", "--destination": str(ROOT / "build/sdk-ios-validation-worker"),
                    "--repository-root": str(ROOT), "--expected-build-key": KEY, "--target": target,
                    "--rust-host": "aarch64-apple-darwin", "--package-artifact-id": "91",
                    "--package-artifact-sha256": self.environment["PACKAGE_ARTIFACT_SHA256"],
                    "--binary-artifact-id": "92", "--binary-artifact-sha256": self.environment["BINARY_ARTIFACT_SHA256"],
                    "--trusted-workflow-sha": "e" * 40, "--keyring": str(ROOT / "gradle/release/product-signing-keys.json"),
                    "--keys-directory": str(ROOT / "gradle/release/keys"), "--tooling-evidence": "/caller/tooling",
                    "--tooling-public-key": "/caller/tooling.pub", "--java-executable": "/caller/java",
                    "--policy-revision": "f" * 40, "--required-trust-domain": "release",
                    "--tooling-keyring": "/caller/tooling-keyring", "--tooling-keys-directory": "/caller/tooling-keys"}, fields)
                self.assertEqual({"cwd": ROOT, "check": True}, kwargs)
                self.assertEqual(self.environment["DEVELOPER_DIR"], os.environ["DEVELOPER_DIR"])
                self.assertEqual("observer-token", os.environ["GITHUB_TOKEN"])
            with patch("subprocess.run", side_effect=process) as invoked:
                self.run_snippet("execute")
            invoked.assert_called_once()

    def test_external_apple_policy_is_pinned_forwarded_and_rechecked(self):
        apple = {name: "/caller/" + name for name in (
            "plan", "attestationPublicKey", "keyring", "keysDirectory", "toolingEvidence",
            "toolingPublicKey", "javaExecutable", "toolingKeyring", "toolingKeysDirectory")}
        apple.update(attestationTrustDomain="release", toolingTrustDomain="release")
        path = self.root / "apple.json"
        path.write_bytes(canonical_json_bytes(apple))
        self.environment["SDK_APPLE_VALIDATION_POLICY"] = str(path)
        self.pin()
        self.run_snippet("identity")
        with patch("subprocess.run") as process:
            self.run_snippet("execute")
        args = process.call_args.args[0]
        self.assertEqual(str(path), args[args.index("--sdk-apple-validation-policy") + 1])
        path.write_bytes(canonical_json_bytes({**apple, "plan": "/changed/plan"}))
        for step in ("identity", "execute"):
            with self.subTest(step=step), patch("subprocess.run") as process, self.assertRaises(ValueError):
                self.run_snippet(step)
            process.assert_not_called()

    def test_retained_success_routes_only_a_locator_and_skips_all_worker_preparation(self):
        from ci import sdk_apple_upload_locator as locator
        from ci.tests.test_sdk_apple_upload_locator import PR31_UPLOADS
        self.enterContext(patch.dict(locator.RETAINED_VALIDATION_UPLOADS, PR31_UPLOADS))
        key = "sha256:1bbea1cdeb61cbd908f49480fb89fffa58c3da28de34cc42a7d0e58559ecad16"
        self.plan = self.root / "impact-plan.json"
        self.plan.write_text(json.dumps({"repository": "codex-agent-labs/codex-agent",
            "event": "pull_request", "pullRequest": 31, "validationCommit": "c" * 40,
            "validationTree": TREE}, indent=2) + "\n")
        apple = {name: "/caller/" + name for name in (
            "attestationPublicKey", "keyring", "keysDirectory", "toolingEvidence",
            "toolingPublicKey", "javaExecutable", "toolingKeyring", "toolingKeysDirectory")}
        apple.update(plan=str(self.plan), attestationTrustDomain="release", toolingTrustDomain="release")
        path = self.root / "apple.json"
        path.write_bytes(canonical_json_bytes(apple))
        self.environment.update(SDK_APPLE_VALIDATION_POLICY=str(path), BUILD_KEY=key,
            GITHUB_WORKSPACE=str(self.root), GITHUB_RUN_ID="38649218073", GITHUB_RUN_ATTEMPT="1")
        origin = locator.retained_validation_origin("ios-arm64", key,
            locator.products._consumer(json.loads(self.plan.read_text()), self.environment)["producer"])
        selected = {name: origin[name] for name in ("artifact_id", "artifact_sha256")}
        with patch.object(locator, "locate_apple_upload", return_value=selected) as observe, \
                patch("subprocess.run", side_effect=AssertionError("No producer or replay process")):
            self.run_snippet("policy")
        observe.assert_called_once()
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        self.assertEqual("true", outputs["retained_original"])
        self.assertEqual(str(self.root), outputs["plan_directory"])
        directory = self.root / "build/sdk-ios-validation-worker"
        self.assertEqual({"original-validation-worker.json"}, {p.name for p in directory.iterdir()})
        marker = json.loads((directory / "original-validation-worker.json").read_text())
        self.assertEqual(origin["producer"], marker["producer"])
        self.assertLess((directory / "original-validation-worker.json").stat().st_size, 1024)
        for step in ("prewarm", "captured", "identity", "execute"):
            self.assertIn("if: steps.policy.outputs.retained_original != 'true'", self.block(step))
        self.assertIn("uses: ./.github/actions/setup-kmp\n      if: steps.policy.outputs.retained_original != 'true'", self.action)


    def test_absent_locator_pairs_are_omitted_independently_for_original_receipt_lookup(self):
        original = dict(self.environment)
        for absent in (("PACKAGE", "BINARY"), ("PACKAGE",), ("BINARY",)):
            self.environment = dict(original)
            for name in absent:
                self.environment[name + "_ARTIFACT_ID"] = ""
                self.environment[name + "_ARTIFACT_SHA256"] = ""
            self.pin()
            with self.subTest(absent=absent), patch("subprocess.run") as process:
                self.run_snippet("execute")
            process.assert_called_once()
            argv = process.call_args.args[0]
            fields = dict(zip(argv[5::2], argv[6::2]))
            for name in ("PACKAGE", "BINARY"):
                for suffix in ("ID", "SHA256"):
                    flag = "--" + name.lower() + "-artifact-" + suffix.lower()
                    if name in absent:
                        self.assertNotIn(flag, fields)
                    else:
                        self.assertEqual(original[name + "_ARTIFACT_" + suffix], fields[flag])

    def test_half_pairs_fail_before_setup_and_subprocess_and_explicit_values_never_fall_back(self):
        self.pin()
        original = dict(self.environment)
        for name in ("PACKAGE", "BINARY"):
            for suffix in ("ID", "SHA256"):
                self.environment = {**original, name + "_ARTIFACT_" + suffix: ""}
                for step in ("policy", "execute"):
                    with self.subTest(name=name, suffix=suffix, step=step), \
                            patch("subprocess.run") as process, self.assertRaisesRegex(ValueError, "supplied together"):
                        self.run_snippet(step)
                    process.assert_not_called()
                    self.assertFalse(self.output.exists())
        self.environment = {**original, "PACKAGE_ARTIFACT_ID": "invalid-explicit",
                            "PACKAGE_ARTIFACT_SHA256": "invalid-explicit-digest"}
        self.pin()
        with patch("subprocess.run") as process:
            self.run_snippet("execute")
        argv = process.call_args.args[0]
        fields = dict(zip(argv[5::2], argv[6::2]))
        self.assertEqual("invalid-explicit", fields["--package-artifact-id"])
        self.assertEqual("invalid-explicit-digest", fields["--package-artifact-sha256"])
        # CLI/controller validation must reject these explicit values; absence is never inferred.
        for name in ("package-artifact-id", "package-artifact-sha256", "binary-artifact-id", "binary-artifact-sha256"):
            block = self.action.split("  " + name + ":\n", 1)[1].split("\n  ", 1)[0]
            self.assertIn("default: ''", block)
            self.assertNotIn("required: true", block)

    def test_secret_and_malformed_tooling_fail_before_setup_or_process(self):
        for name in ("evidence", "publicKey", "javaExecutable"):
            self.policy_path.write_bytes(canonical_json_bytes({**self.policy, name: None}))
            with self.subTest(field=name), self.assertRaises(ValueError): self.run_snippet("policy")
            self.assertFalse(self.output.exists())
        self.policy_path.write_bytes(canonical_json_bytes(self.policy))
        self.pin()
        self.environment["CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"] = ""
        for step in ("policy", "identity", "execute"):
            with self.subTest(step=step), patch("subprocess.run") as process, self.assertRaises(ValueError):
                self.run_snippet(step)
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
