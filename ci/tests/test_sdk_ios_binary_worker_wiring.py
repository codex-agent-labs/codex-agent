"""Static composite wiring checks; these do not establish hosted Apple execution."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
KEY = "sha256:" + "a" * 64
TREE = "b" * 40
SDK_RECOVERY_SOURCE = "3f0ad7552e45ab2047dd8751d3c89d20de2e9d15"
SIGNED_RUNTIME_CALLER = "e654211a41a1c4cb48500c3a9f77eda644642e77"


class SdkIosBinaryWorkerWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.action = (ROOT / ".github/actions/sdk-ios-binary-worker/action.yml").read_text()
        cls.workflow = (ROOT / ".github/workflows/product-validation.yml").read_text()
        # Preserve exact deployed SDK handoff coverage while the current caller
        # intentionally elects only corrected Runtime phases, not old handoffs.
        cls.sdk_caller = subprocess.check_output(
            ["git", "show", SDK_RECOVERY_SOURCE + ":.github/workflows/ci.yml"],
            cwd=ROOT, text=True)
        matches = re.findall(
            r"^        python3 -B - <<'PY'\n(.*?)^        PY$",
            cls.action, re.MULTILINE | re.DOTALL,
        )
        if len(matches) != 1:
            raise AssertionError("Expected the sole iOS SDK election guard")
        cls.identity = textwrap.dedent(matches[0])
        cls.collect_parent = cls.parent_script("sdk-collect-3")
        cls.sdk_parent = cls.parent_script("sdk-plan")

    @classmethod
    def job(cls, name):
        return re.search(
            rf"(?ms)^  {re.escape(name)}:\n.*?(?=^  [a-z][a-z0-9-]*:|\Z)",
            cls.workflow,
        )[0]

    @classmethod
    def parent_script(cls, job):
        matches = re.findall(
            r"^          python3 - <<'PY'\n(.*?)^          PY$",
            cls.job(job), re.MULTILINE | re.DOTALL,
        )
        if len(matches) != 1:
            raise AssertionError(f"Expected the sole {job} parent selector")
        return textwrap.dedent(matches[0])

    def test_capture_and_exact_identity_precede_selected_apple_cache_writer(self):
        capture = self.action.index("uses: ./.github/actions/capture-sdk-transport")
        identity = self.action.index("iOS SDK worker differs from the original replay election")
        setup = self.action.index("uses: ./.github/actions/setup-kmp")
        self.assertLess(capture, identity)
        self.assertLess(identity, setup)
        for value in (
            "cache-read-only: 'false'",
            "product-worker: 'true'", "xcode-fingerprint: auto",
        ):
            self.assertIn(value, self.action)
        self.assertNotIn("setup-xcode", self.action)
        self.assertNotIn("xcodebuild", self.action[:setup])
        self.assertNotIn("uses: ./.github/actions/capture-runtime-state", self.action)
        self.assertIn("Path(os.environ['STATE']) / 'reuse-wave-result.json'", self.identity)
        self.assertIn("plan['validationTree'] != os.environ['TREE']", self.identity)

    def test_imported_native_identity_has_the_pinned_rust_toolchain_before_execute(self):
        setup = "uses: dtolnay/rust-toolchain@a5f673d0ba8626c3977bb416a1612774bc82181b"
        start = self.action.index(setup)
        end = self.action.index("- name: Execute exact iOS SDK binary")
        self.assertLess(self.action.index("uses: ./.github/actions/setup-kmp"), start)
        self.assertLess(start, end)
        provisioning = self.action[start:end]
        self.assertIn("toolchain: '1.95.0'", provisioning)
        self.assertIn("components: rust-src", provisioning)
        authority = (ROOT / "gradle/build-logic/src/main/kotlin/codexagent.ios-runtime.gradle.kts").read_text()
        self.assertIn('private val pinnedRustToolchain = "1.95.0"', authority)
        self.assertNotIn("cargo", provisioning)
        self.assertNotIn("targets:", provisioning)

    def test_real_election_import_keeps_the_checkout_free_of_bytecode(self):
        for flags in ([], ["-B"]):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory(prefix="sdk-ios-guard-bytecode-") as temporary:
                work = Path(temporary).resolve()
                products = work / "ci/products"
                products.mkdir(parents=True)
                for name in ("__init__.py", "inventory.py"):
                    shutil.copy2(ROOT / "ci/products" / name, products / name)
                state = work / "state"
                state.mkdir()
                row = dict(product="sdk", component="sdk-ios", phase="binary", target="ios", buildKey=KEY)
                (state / "reuse-wave-result.json").write_text(
                    json.dumps(dict(matrices=dict(sdk=[row]), fullReuse=False), sort_keys=True, separators=(",", ":")) + "\n")
                plan = work / "plan.json"
                plan.write_text(json.dumps(dict(validationTree=TREE)))
                environment = {key: value for key, value in os.environ.items()
                               if key not in {"PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH"}}
                environment.update(STATE=str(state), PLAN=str(plan), BUILD_KEY=KEY, TREE=TREE,
                                   GITHUB_OUTPUT=str(work / "output"))
                result = subprocess.run([sys.executable, *flags, "-"], input=self.identity,
                                        cwd=work, env=environment, text=True, capture_output=True)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(bool(flags), not any(work.rglob("__pycache__")))
                self.assertEqual("key_hex=" + "a" * 64 + "\n", (work / "output").read_text())

    def run_identity(self, rows, *, required="true", key=KEY, tree=TREE, sentinel=""):
        with tempfile.TemporaryDirectory(prefix="sdk-ios-worker-identity-") as temporary:
            work = Path(temporary).resolve()
            output = work / "github-output"
            if sentinel:
                output.write_text(sentinel)
            state = work / 'state'
            state.mkdir()
            report = {'matrices': {'sdk': rows}, 'fullReuse': required != 'true'}
            (state / 'reuse-wave-result.json').write_text(json.dumps(report, sort_keys=True, separators=(',', ':')) + '\n')
            plan = work / 'plan.json'
            plan.write_text(json.dumps({'validationTree': TREE}, indent=2, sort_keys=True) + '\n')
            environment = {
                "STATE": str(state), "PLAN": str(plan),
                "BUILD_KEY": key, "TREE": tree, "GITHUB_OUTPUT": str(output),
            }
            with patch.dict(os.environ, environment, clear=True):
                if sentinel:
                    with self.assertRaises(ValueError):
                        exec(compile(self.identity, "sdk-ios-worker-identity", "exec"), {})
                    self.assertEqual(sentinel, output.read_text())
                    return
                exec(compile(self.identity, "sdk-ios-worker-identity", "exec"), {})
            self.assertEqual("key_hex=" + "a" * 64 + "\n", output.read_text())

    def test_identity_requires_the_sole_exact_elected_row_key_and_tree(self):
        row = {"product": "sdk", "component": "sdk-ios", "phase": "binary",
               "target": "ios", "buildKey": KEY}
        self.run_identity([row])
        cases = (
            ([{**row, "target": "macos-arm64"}], "true", KEY, TREE),
            ([row, row], "true", KEY, TREE),
            ([row], "false", KEY, TREE),
            ([row], "true", "sha256:" + "c" * 64, TREE),
            ([row], "true", KEY, "not-a-tree"),
        )
        for rows, required, key, tree in cases:
            with self.subTest(rows=rows, required=required, key=key, tree=tree):
                self.run_identity(rows, required=required, key=key, tree=tree, sentinel="preserve\n")

    def test_fixed_cli_forwards_all_three_original_native_uploads(self):
        self.assertIn("python3 -B -m ci.sdk_workflow ios-binary", self.action)
        for argument in (
            "--plan \"$PLAN\"", "--discovery-root \"$DISCOVERY\"",
            "--state-root \"$STATE\"", "--expected-build-key \"$BUILD_KEY\"",
            "--trusted-workflow-sha \"$TRUSTED_WORKFLOW_SHA\"",
            "--native-tests-artifact-id \"$NATIVE_TESTS_ID\"",
            "--native-tests-artifact-sha256 \"$NATIVE_TESTS_SHA256\"",
            "--rust-device-artifact-id \"$RUST_DEVICE_ID\"",
            "--rust-device-artifact-sha256 \"$RUST_DEVICE_SHA256\"",
            "--rust-simulator-artifact-id \"$RUST_SIMULATOR_ID\"",
            "--rust-simulator-artifact-sha256 \"$RUST_SIMULATOR_SHA256\"",
        ):
            self.assertIn(argument, self.action)
        self.assertNotIn("ssh-keygen", self.action)
        self.assertNotRegex(self.action, r"secrets\.|PRIVATE_KEY")

    def test_failure_collection_is_attempt_unique_immutable_and_complete(self):
        upload = self.action.split("uses: actions/upload-artifact@", 1)[1]
        self.assertIn("if: always() && steps.identity.outcome == 'success'", self.action)
        self.assertIn(
            "name: codex-agent-sdk-worker-sdk-ios-binary-ios-${{ steps.identity.outputs.key_hex }}-"
            "${{ inputs.tree }}-attempt-${{ github.run_attempt }}",
            upload,
        )
        for value in (
            "path: build/sdk-ios-worker", "if-no-files-found: warn",
            "overwrite: false", "include-hidden-files: true", "compression-level: 0",
        ):
            self.assertIn(value, upload)

    def run_parent(self, source, needs, *, rejected=False):
        with tempfile.TemporaryDirectory(prefix="sdk-ios-parent-") as temporary:
            output = Path(temporary) / "github-output"
            sentinel = "preserve\n"
            if rejected:
                output.write_text(sentinel)
            environment = {"PREDECESSORS": json.dumps(needs), "GITHUB_OUTPUT": str(output)}
            with patch.dict(os.environ, environment, clear=True):
                if rejected:
                    with self.assertRaises((KeyError, TypeError, ValueError)):
                        exec(compile(source, "sdk-ios-parent", "exec"), {})
                    self.assertEqual(sentinel, output.read_text())
                    return None
                exec(compile(source, "sdk-ios-parent", "exec"), {})
            return dict(line.split("=", 1) for line in output.read_text().splitlines())

    def test_early_binary_election_and_worker_use_only_the_required_sources(self):
        plan = self.job("sdk-ios-binary-plan")
        self.assertRegex(plan, r"(?m)^    needs: \[plan, product-resume, contract-validation\]$")
        self.assertIn("uses: ./.github/actions/capture-runtime-state/route", plan)
        self.assertIn("family: ios-binary", plan)
        self.assertIn("routing: ${{ needs.product-resume.outputs.routing }}", plan)
        self.assertIn("artifact-id: ${{ needs.product-resume.outputs.artifact_id }}", plan)
        self.assertIn("artifact-sha256: ${{ needs.product-resume.outputs.artifact_digest }}", plan)
        self.assertNotIn("uses: ./.github/actions/capture-sdk-tooling", plan)
        self.assertNotIn("runtime-continuation", plan)
        self.assertNotIn("runtime-aggregate-continuation", plan)
        binary = self.job("sdk-ios-binary")
        self.assertIn("timeout-minutes: 360", binary)
        self.assertIn("needs: [plan, product-resume, sdk-ios-binary-plan, apple, contract-validation]", binary)
        self.assertIn("uses: ./.github/actions/capture-sdk-tooling", binary)
        for name in ("native_tests", "rust_device", "rust_simulator"):
            self.assertIn(f"needs.apple.outputs.{name}_artifact_id", binary)
            self.assertIn(f"needs.apple.outputs.{name}_artifact_digest", binary)
        self.assertIn("needs.apple.result == 'success'", binary)
        for name in ("native_tests", "rust_device", "rust_simulator"):
            self.assertIn(f"needs.apple.outputs.{name}_artifact_id != ''", binary)
        self.assertEqual(9, binary.count("needs.apple.outputs."))
        self.assertIn("DEVELOPER_DIR: /Applications/Xcode_26.6.app/Contents/Developer", binary)

    def test_sdk_recovery_excludes_runtime_execution_signing_and_phase10(self):
        names = ('android', 'android-runtime-evidence', 'consumers',
                 'runtime-linux-arm64-supervisor', 'runtime-signing-prepare-native',
                 'runtime-native-attestation', 'runtime-aggregate',
                 'runtime-signing-prepare-aggregate', 'runtime-aggregate-attestation',
                 'runtime-phase10-maven', 'contract-phase10-pgp-authority',
                 'contract-phase10-maven', 'contract-phase10-output-record')
        names += tuple(f'runtime-{kind}-{wave}' for wave in range(1, 5) for kind in ('workers', 'collect'))
        for name in names:
            with self.subTest(job=name):
                guard = self.job(name).split('    if: ', 1)[1].split('    runs-on:', 1)[0].split('    strategy:', 1)[0]
                self.assertTrue('!inputs.sdkRecoveryOnly' in guard or 'inputs.sdkRecoveryOnly != true' in guard)
        self.assertIn('test "$CONTRACT_NEXT_PHASE" = none', self.job('plan'))
        self.assertIn('test "$RUNTIME_WORKERS_REQUIRED" = false', self.job('product-resume'))
        self.assertIn('test -z "$SUPERVISOR_KEY"', self.job('product-resume'))
        self.assertIn('test "$AGGREGATE_STATE" = completed', self.job('runtime-continuation'))
        self.assertIn('test "$AGGREGATE_PAYLOAD_COMPLETE" = true', self.job('runtime-continuation'))

    def test_aggregate_requalification_keeps_other_runtime_and_phase10_jobs_disabled(self):
        allowed = {"runtime-signing-prepare-native", "runtime-native-attestation",
                   "runtime-aggregate", "runtime-collect-5",
                   "runtime-signing-prepare-aggregate", "runtime-aggregate-attestation"}
        names = set(re.findall(r"^  ([a-z][a-z0-9-]*):$", self.workflow, re.MULTILINE))
        for name in names:
            job = self.job(name)
            guard = re.search(r"(?ms)^    if: (.*?)(?=^    [a-z]|\Z)", job)
            if guard and "runtimeAggregateRequalification" in guard[1]:
                self.assertIn(name, allowed)
                allowed.remove(name)
        self.assertFalse(allowed)
        self.assertIn("test \"$RUNTIME_WORKERS_REQUIRED\" = false", self.job("product-resume"))
        self.assertIn("test \"$CONTRACT_NEXT_PHASE\" = none", self.job("plan"))
        self.assertIn("SDK_RECOVERY_ONLY: ${{ inputs.sdkRecoveryOnly && !inputs.runtimeAggregateRequalification }}",
                      self.job("sdk-inputs"))
        continuation = self.job("runtime-continuation")
        self.assertIn("if: inputs.sdkRecoveryOnly && !inputs.runtimeAggregateRequalification", continuation)
        self.assertIn("if: inputs.sdkRecoveryOnly != true || inputs.runtimeAggregateRequalification", continuation)
        caller = self.sdk_caller
        self.assertIn("sdkRecoveryOnly: true\n      runtimeAggregateRequalification: false", caller)
        original = json.loads(re.search(r"(?m)^      runtimeNativeHandoffRecovery: '([^']+)'$", caller)[1])
        self.assertEqual(37081083913, original["producer"]["runId"])
        self.assertEqual("cec458a479c0556d39aa6a75b18311500ce66d71", original["trustedWorkflowSha"])
        self.assertEqual({11265028687, 11264924644, 11265498341, 11265627180, 11265542901},
                         {row["artifactId"] for row in original["artifacts"]})

    def test_sdk_recovery_preserves_original_handoff_and_separates_replay_authority(self):
        caller = self.sdk_caller
        locator = json.loads(re.search(r"^      runtimeAggregateHandoffRecovery: '([^']+)'$", caller, re.MULTILINE)[1])
        self.assertEqual({'artifactId', 'artifactSha256', 'originalProducer', 'trustedWorkflowSha'}, set(locator))
        # Historical SDK inputs retain the recipe from their original caller.
        qualified = json.loads(subprocess.check_output(
            ['git', 'show', SDK_RECOVERY_SOURCE + ':ci/tests/data/requalified-frozen-reuse.json'], cwd=ROOT))
        original = qualified['requalification']['signedSource']
        self.assertEqual({**{key: original[key] for key in ('artifactId', 'artifactSha256')},
                          'originalProducer': original['producer'],
                          'trustedWorkflowSha': original['workflowSha']}, locator)
        signed = subprocess.check_output(
            ['git', 'show', SIGNED_RUNTIME_CALLER + ':.github/workflows/ci.yml'], cwd=ROOT, text=True)
        signed_locator = json.loads(re.search(
            r"^      runtimeAggregateHandoffRecovery: '([^']+)'$", signed, re.MULTILINE)[1])
        signed_source = json.loads(subprocess.check_output(
            ['git', 'show', SIGNED_RUNTIME_CALLER + ':ci/tests/data/requalified-frozen-reuse.json'],
            cwd=ROOT))['requalification']['signedSource']
        self.assertEqual({**{key: signed_source[key] for key in ('artifactId', 'artifactSha256')},
                          'originalProducer': signed_source['producer'],
                          'trustedWorkflowSha': signed_source['workflowSha']}, signed_locator)
        current = (ROOT / '.github/workflows/ci.yml').read_text()
        now = json.loads((ROOT / "ci/tests/data/requalified-frozen-reuse.json").read_bytes())["requalification"]["signedSource"]
        expected = dict(artifactId=now["artifactId"], artifactSha256=now["artifactSha256"],
                        originalProducer=now["producer"], trustedWorkflowSha=now["workflowSha"])
        self.assertEqual(["'"+json.dumps(expected,sort_keys=True,separators=(",",":"))+"'"],
                         re.findall(r"^      runtimeAggregateHandoffRecovery: (.*)$", current, re.MULTILINE))
        current = subprocess.check_output(["git", "show", "da26150aa62f02766f576f1869ebe45f5990ae2f:.github/workflows/ci.yml"], cwd=ROOT, text=True)
        self.assertEqual(["''"], re.findall(r"^      runtimeAggregateHandoffRecovery: (.*)$", current, re.MULTILINE))
        inputs = self.job('sdk-inputs')
        # Execute the real writer/strict reader with the preserved caller locator.
        block = re.search(
            r'(?ms)^            if \[ "\$SDK_RECOVERY_ONLY" = true \] && \[ "\$SDK_SOURCE" = current-runtime \]; then\n'
            r'(.*?)^            fi$', inputs,
        )[1]
        with tempfile.TemporaryDirectory(prefix="sdk-original-locator-") as temporary:
            environment = dict(os.environ, RUNNER_TEMP=str(Path(temporary).resolve()),
                               ORIGINAL_RUNTIME_HANDOFF=re.search(r"^      runtimeAggregateHandoffRecovery: '([^']+)'$", caller, re.MULTILINE)[1])
            result = subprocess.run(["bash", "-e", "-u", "-o", "pipefail", "-c", textwrap.dedent(block)],
                                    cwd=ROOT, env=environment, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            from ci.products.inventory import load_canonical_json_bytes
            self.assertEqual(locator, load_canonical_json_bytes((Path(temporary) / 'runtime-original-locator.json').read_bytes()))
            self.assertEqual(locator['originalProducer'], load_canonical_json_bytes((Path(temporary) / 'runtime-original-producer.json').read_bytes()))
        for value in ('needs.runtime-aggregate-continuation.outputs.aggregate_key',
                      'needs.runtime-aggregate-continuation.outputs.aggregate_receipt_sha256',
                      '--runtime-original-producer', '--runtime-original-workflow-sha',
                      '--trusted-workflow-sha "$TRUSTED_WORKFLOW_SHA"'):
            self.assertIn(value, inputs)
        self.assertNotIn('ssh-keygen', inputs)
        self.assertNotIn('PRIVATE_KEY', inputs)
        apple = self.job('apple')
        self.assertIn('needs.sdk-ios-binary-plan.outputs.sdk_workers_required', apple)
        self.assertIn('needs.runtime-continuation.result', apple)
        self.assertIn('sdkBinaryOnly: ${{ inputs.sdkRecoveryOnly }}', apple)
        child = (ROOT / '.github/workflows/apple-runtime-evidence.yml').read_text()
        selected = re.search(r'(?ms)^      - id: lanes\n.*?(?=^  native-tests:)', child)[0]
        self.assertIn('lanes=(--lane ios-native-tests --lane ios-rust-device --lane ios-rust-simulator)', selected)
        self.assertIn('if [ "$SDK_BINARY_ONLY" != true ]; then', selected)
        self.assertIn('RECOVERY_ONLY: ${{ inputs.runtimeRecoveryOnly || inputs.sdkRecoveryOnly }}', self.job('merge-gate'))

    def test_binary_collection_uses_latest_runtime_state_and_rejects_incomplete_state(self):
        collect = self.job("sdk-collect-3")
        self.assertIn("sdk-ios-binary", collect.split("runs-on:", 1)[0])
        self.assertIn("artifact-id: ${{ steps.parent.outputs.artifact_id }}", collect)
        self.assertNotIn("needs.product-resume", collect)
        runtime = {"result": "success", "outputs": {
            "aggregate_state": "not-selected", "artifact_id": "101",
            "artifact_digest": "sha256:" + "1" * 64, "state_wave": "4",
        }}
        aggregate = {"result": "success", "outputs": {
            "artifact_id": "202", "artifact_digest": "sha256:" + "2" * 64,
            "state_wave": "5",
        }}
        actual = self.run_parent(self.collect_parent, {
            "runtime-continuation": runtime,
            "runtime-aggregate-continuation": aggregate,
        })
        self.assertEqual({"artifact_id": "101", "artifact_digest": "sha256:" + "1" * 64,
                          "state_wave": "4"}, actual)
        selected = {**runtime, "outputs": {**runtime["outputs"], "aggregate_state": "completed"}}
        actual = self.run_parent(self.collect_parent, {
            "runtime-continuation": selected,
            "runtime-aggregate-continuation": aggregate,
        })
        self.assertEqual({"artifact_id": "202", "artifact_digest": "sha256:" + "2" * 64,
                          "state_wave": "5"}, actual)
        for broken in (
            {"runtime-continuation": {**runtime, "result": "failure"},
             "runtime-aggregate-continuation": aggregate},
            {"runtime-continuation": selected,
             "runtime-aggregate-continuation": {**aggregate, "result": "skipped"}},
            {"runtime-continuation": {"result": "success", "outputs": {"aggregate_state": "not-selected"}},
             "runtime-aggregate-continuation": aggregate},
        ):
            with self.subTest(broken=broken):
                self.run_parent(self.collect_parent, broken, rejected=True)

    def test_sdk_plan_selects_collected_binary_wave_and_js_forwards_it(self):
        runtime = {"result": "success", "outputs": {
            "sdk_input_selection": json.dumps({"source": "released-default"}),
            "aggregate_state": "completed",
            "artifact_id": "101", "artifact_digest": "sha256:" + "1" * 64,
            "state_wave": "4",
        }}
        aggregate = {"result": "success", "outputs": {
            "artifact_id": "202", "artifact_digest": "sha256:" + "2" * 64,
            "state_wave": "5",
        }}
        binary = {"result": "success", "outputs": {
            "artifact_id": "303", "artifact_digest": "sha256:" + "3" * 64,
            "wave_failed": "false",
        }}
        needs = {"runtime-continuation": runtime, "runtime-aggregate-continuation": aggregate,
                 "product-resume": {"result": "success", "outputs": {"native_sdk_direct": "false"}},
                 "sdk-ios-binary-plan": {"outputs": {"sdk_workers_required": "true"}},
                 "sdk-collect-3": binary}
        self.assertEqual({
            "artifact_id": "303", "artifact_digest": "sha256:" + "3" * 64,
            "state_wave": "0", "sdk_state_wave": "3",
        }, self.run_parent(self.sdk_parent, needs))
        for field, value in (("sdk_workers_required", None), ("sdk_workers_required", "unknown")):
            broken = json.loads(json.dumps(needs))
            if value is None:
                del broken["sdk-ios-binary-plan"]["outputs"][field]
            else:
                broken["sdk-ios-binary-plan"]["outputs"][field] = value
            with self.subTest(field=field, value=value):
                self.run_parent(self.sdk_parent, broken, rejected=True)
        for field, value in (("wave_failed", "true"), ("artifact_id", None)):
            broken = json.loads(json.dumps(needs))
            if value is None:
                del broken["sdk-collect-3"]["outputs"][field]
            else:
                broken["sdk-collect-3"]["outputs"][field] = value
            with self.subTest(field=field, value=value):
                self.run_parent(self.sdk_parent, broken, rejected=True)
        forwarding = "sdk-state-wave: ${{ needs.sdk-plan.outputs.sdk_state_wave }}"
        self.assertIn(forwarding, self.job("sdk-workers-1"))
        self.assertIn(forwarding, self.job("sdk-collect-1"))


if __name__ == "__main__":
    unittest.main()
