"""Execute actual composite routing shell with a recording Python stand-in.

No controller, product command, setup step or network operation is executed.
These checks prove shell argument routing only; Python retains plan admission.
"""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from ci.tests.upload_retry_shape import collapse


ROOT = Path(__file__).resolve().parents[2]
FAMILY_WAVES = {
    "native-package": 4,
    "ios-package": 5,
    "javascript-metadata": 6,
    "native-validation": 7,
    "native-metadata": 8,
    "ios-validation": 9,
}


class SdkFamilyActionsTest(unittest.TestCase):
    def test_generic_success_uploads_keep_original_shard_and_execution_without_staged_inputs(self):
        for action, directory in {
            "sdk-javascript-worker": "sdk-worker",
            "sdk-csharp-binary-worker": "sdk-csharp-binary-worker",
            "sdk-native-package-worker": "sdk-worker",
            "sdk-javascript-metadata-worker": "sdk-worker",
            "sdk-native-metadata-worker": "sdk-worker",
        }.items():
            with self.subTest(action=action):
                source = collapse((ROOT / ".github/actions" / action / "action.yml").read_text())
                block = source.split("        path: |\n", 1)[1].split("        if-no-files-found:", 1)[0]
                self.assertEqual([
                    f"build/{directory}/shard", f"build/{directory}/worker/execution.json",
                    f"build/{directory}/worker/gradle.log",
                    *([f"build/{directory}/worker/package.log"] if action == "sdk-javascript-worker" else []),
                    "${{ job.status != 'success' && 'build/" + directory + "' || '' }}",
                ], [line.strip() for line in block.splitlines()])

    def setUp(self):
        self.capture = collapse((ROOT / ".github/actions/capture-runtime-state/action.yml").read_text())
        self.collect = collapse((ROOT / ".github/actions/collect-runtime-wave/action.yml").read_text())
        self.shell = shutil.which("bash")
        self.assertIsNotNone(self.shell, "Composite routing tests require the repository's Bash shell")

    def run_action(self, name, **changes):
        source = self.capture if name == "capture" else self.collect
        block = re.search(rf"(?ms)^    - id: {name}\n(.*?)(?=^    - |\Z)", source)
        self.assertIsNotNone(block)
        script = textwrap.dedent(block[1].split("script: |\n", 1)[1])
        with tempfile.TemporaryDirectory(prefix="sdk-family-shell-") as temporary:
            root = Path(temporary)
            binary = root / "bin"
            binary.mkdir()
            python = binary / "python3"
            python.write_text("#!/bin/sh\nprintf '%s\\0' \"$@\" >> \"$RECORDED_ARGS\"\n"
                              "printf '\\0' >> \"$RECORDED_ARGS\"\n"
                              "printf '%s' \"$GITHUB_TOKEN\" > \"$RECORDED_TOKEN\"\n"
                              "exit \"${PYTHON_EXIT:-0}\"\n")
            python.chmod(0o700)
            record, token = root / "arguments", root / "token"
            output = root / "output with spaces"
            environment = {
                "PATH": str(binary), "RECORDED_ARGS": str(record), "RECORDED_TOKEN": str(token),
                "GITHUB_WORKSPACE": str(root),
                "GITHUB_OUTPUT": str(output), "GITHUB_TOKEN": "synthetic environment-only token",
                "ARTIFACT_ID": "71", "ARTIFACT_SHA256": "sha256:" + "a" * 64,
                "TRUSTED_WORKFLOW_SHA": "b" * 40, "STATE_WAVE": "0", "STATE_PRODUCT": "runtime",
                "SDK_STATE_WAVE": "", "SDK_FAMILY": "", "COMPONENT": "", "PHASE": "", "TARGET": "",
                "BUILD_KEY": "", "PRODUCT": "runtime", "COLLECT_INPUT_ROOT": "/original input/with spaces",
                "PLAN_DIRECTORY": "build/runtime-plan", "PREFLIGHT_WAVE": "",
                "WAVE": "1", "CHECKPOINT_CONTROLS": "false",
                "SDK_APPLE_VALIDATION_POLICY": "", "CONTINUATION": "", **changes,
            }
            result = subprocess.run([self.shell, "--noprofile", "--norc", "-c", script], cwd=root,
                                    env=environment, capture_output=True, text=True, check=False)
            self.invocations = ([call.split("\0") for call in
                                 record.read_bytes().decode().split("\0\0")[:-1]]
                                if record.exists() else [])
            args = self.invocations[0] if self.invocations else None
            observed_token = token.read_text() if token.exists() else None
            return result, args, observed_token, str(output)

    @staticmethod
    def capture_arguments(output, selected=(), *, sdk=False, state_wave="0"):
        return (["-B", "-m", "ci.sdk_workflow", "capture"] if sdk else
                ["-B", "ci/runtime_workflow.py", "capture"]) + [
            "--plan", "build/runtime-plan/impact-plan.json", "--destination", "build/runtime-input",
            "--artifact-id", "71", "--artifact-sha256", "sha256:" + "a" * 64,
            "--trusted-workflow-sha", "b" * 40, "--state-wave", state_wave,
            "--github-output", output, *selected]

    @staticmethod
    def collect_arguments(output, selected=(), *, sdk=False, wave="1"):
        return (["-B", "-m", "ci.sdk_workflow", "collect"] if sdk else
                ["-B", "ci/runtime_workflow.py", "collect"]) + [
            "--input-root", "/original input/with spaces", "--destination", "build/runtime-next",
            "--wave", wave, *selected, "--trusted-workflow-sha", "b" * 40, "--github-output", output]


    def test_android_checkpoint_routes_only_current_metadata_worker_and_collector(self):
        policy = {"CODEX_AGENT_COMPLETED_REUSE_POLICY": "/held/current.json",
                  "CODEX_AGENT_CHECKPOINT_OWNER_POLICY": "/held/owner.json",
                  "CODEX_AGENT_SDK_CHECKPOINT": '{"kind":"sdk-checkpoint"}'}
        worker = {"STATE_PRODUCT": "sdk", "SDK_FAMILY": "android-metadata",
                  "SDK_STATE_WAVE": "17", "GITHUB_JOB": "sdk-android-metadata"}
        capture = {**worker, "GITHUB_JOB": "sdk-collect-18", "PREFLIGHT_WAVE": "18"}
        collect = {"PRODUCT": "sdk", "SDK_FAMILY": "android-metadata", "WAVE": "18",
                   "SDK_STATE_WAVE": "17", "GITHUB_JOB": "sdk-collect-18",
                   "CHECKPOINT_CONTROLS": "true", "CORE_METADATA_REPLAY": '{"kind":"core"}'}
        for name, selected in (("capture", worker), ("capture", capture), ("collect", collect),
                               ("collect", {**collect, "CAPTURE_DEFERRED": "true"})):
            with self.subTest(action=name, selected=selected):
                result, args, token, _ = self.run_action(name, **policy, **selected)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(1, args.count("--sdk-checkpoint-owner"))
                self.assertEqual(policy["CODEX_AGENT_CHECKPOINT_OWNER_POLICY"],
                                 args[args.index("--sdk-checkpoint-owner") + 1])
                self.assertEqual(1, args.count("--sdk-checkpoint"))
                self.assertEqual(policy["CODEX_AGENT_SDK_CHECKPOINT"],
                                 args[args.index("--sdk-checkpoint") + 1])
                self.assertEqual("synthetic environment-only token", token)
                self.assertNotIn("--token", args)
                if name == "collect":
                    self.assertIn("--checkpoint-controls", args)
                    # The signed checkpoint carries Core metadata; a second replay would compete with it.
                    self.assertNotIn("--core-metadata-replay", args)
                    self.assertEqual(2, len(self.invocations))
                    if selected.get("CAPTURE_DEFERRED") == "true":
                        self.assertNotIn("--input-root", args)
                        self.assertEqual("17", args[args.index("--capture-sdk-state-wave") + 1])
        for family, wave in (("ios-metadata", "10"), ("core-binary", "11"), ("core-package", "12")):
            for name, selected in (("capture", {**capture, "PREFLIGHT_WAVE": wave}),
                                   ("collect", {**collect, "WAVE": wave})):
                with self.subTest(legacy_family=family, action=name):
                    selected.update(SDK_FAMILY=family, SDK_STATE_WAVE=str(int(wave)-1),
                                    GITHUB_JOB="sdk-collect-" + wave)
                    result, args, _, _ = self.run_action(name, **policy, **selected)
                    self.assertEqual(0, result.returncode, result.stderr)
                    self.assertIn("--sdk-checkpoint", args)
        result, args, token, _ = self.run_action("capture", **policy, **capture, DEFER_TRANSPORT="true")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIsNone(args)
        self.assertIsNone(token)
        for name, selected in (("capture", worker), ("capture", capture), ("collect", collect)):
            faults = [{"CODEX_AGENT_CHECKPOINT_OWNER_POLICY": ""}, {"SDK_STATE_WAVE": ""},
                      {"SDK_STATE_WAVE": "16"}, {"SDK_STATE_WAVE": "18"},
                      {"SDK_FAMILY": "android-validation"}, {"SDK_FAMILY": "android-package"},
                      {"GITHUB_JOB": "unrelated"},
                      {"STATE_PRODUCT" if name == "capture" else "PRODUCT": "runtime"}]
            faults.append({"WAVE": "17"} if name == "collect" else {"PREFLIGHT_WAVE": "17"})
            if name == "capture":
                faults.append({"GITHUB_JOB": "sdk-collect-18"} if not selected.get("PREFLIGHT_WAVE")
                              else {"GITHUB_JOB": "sdk-android-metadata"})
                faults.append({"TARGET": "android"})
            for fault in faults:
                with self.subTest(action=name, selected=selected, fault=fault):
                    result, args, token, _ = self.run_action(name, **{**policy, **selected, **fault})
                    self.assertNotEqual(0, result.returncode)
                    self.assertIsNone(args)
                    self.assertIsNone(token)

    def test_capture_routes_each_family_with_exact_original_sdk_state_arguments(self):
        for family, wave in FAMILY_WAVES.items():
            predecessor = str(wave - 1)
            with self.subTest(family=family, predecessor=predecessor):
                result, args, token, output = self.run_action("capture", STATE_PRODUCT="sdk",
                    SDK_FAMILY=family, SDK_STATE_WAVE=predecessor)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(self.capture_arguments(output,
                    ["--sdk-state-wave", predecessor, "--family", family]
                    + (["--scope-inputs"] if family in {"native-package", "javascript-metadata",
                                                       "native-validation", "native-metadata"} else []), sdk=True), args)
                self.assertEqual("synthetic environment-only token", token)
                self.assertNotIn("--token", args)

    def test_csharp_binary_uses_wave_nineteen_after_wave_three(self):
        result, args, _, output = self.run_action("capture", STATE_PRODUCT="sdk",
            SDK_FAMILY="csharp-binary", SDK_STATE_WAVE="3")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.capture_arguments(output,
            ["--sdk-state-wave", "3", "--family", "csharp-binary", "--scope-inputs"], sdk=True), args)
        result, args, _, output = self.run_action("collect", PRODUCT="sdk",
            SDK_FAMILY="csharp-binary", WAVE="19")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.collect_arguments(output,
            ["--family", "csharp-binary"], sdk=True, wave="19"), args)

    def test_capture_preserves_default_javascript_ios_binary_and_runtime_selection(self):
        cases = (
            ({}, False, []),
            ({"STATE_PRODUCT": "sdk"}, True, ["--scope-inputs"]),
            ({"STATE_PRODUCT": "sdk-ios-binary", "SDK_STATE_WAVE": "2"}, True,
             ["--sdk-state-wave", "2", "--ios-binary"]),
            ({"COMPONENT": "linux-arm64", "PHASE": "binary", "TARGET": "linux-arm64", "BUILD_KEY": "sha256:" + "c" * 64}, False,
             ["--component", "linux-arm64", "--phase", "binary", "--target", "linux-arm64", "--expected-build-key", "sha256:" + "c" * 64]),
        )
        for environment, sdk, selected in cases:
            with self.subTest(environment=environment):
                result, args, _, output = self.run_action("capture", **environment)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(self.capture_arguments(output, selected, sdk=sdk), args)

    def test_capture_forwards_only_explicit_sdk_metadata_caller_policies(self):
        before = self.capture.split("    - id: capture\n", 1)[1]
        for name in ("facade", "android"):
            self.assertIn(f"SDK_{name.upper()}_METADATA_POLICY: ${{{{ inputs.sdk-{name}-metadata-policy }}}}", before)
        for product in ("sdk", "sdk-ios-binary"):
            with self.subTest(product=product):
                result, args, _, output = self.run_action("capture", STATE_PRODUCT=product,
                    SDK_FACADE_METADATA_POLICY="/caller policy/core.json",
                    SDK_ANDROID_METADATA_POLICY="/caller policy/android.json")
                self.assertEqual(0, result.returncode, result.stderr)
                expected = ["--ios-binary"] if product == "sdk-ios-binary" else ["--scope-inputs"]
                expected += ["--sdk-facade-metadata-policy", "/caller policy/core.json",
                             "--sdk-android-metadata-policy", "/caller policy/android.json"]
                self.assertEqual(self.capture_arguments(output, expected, sdk=True), args)
        result, args, _, _ = self.run_action("capture", SDK_FACADE_METADATA_POLICY="/caller/core.json")
        self.assertNotEqual(0, result.returncode)
        self.assertIsNone(args)

    def test_capture_invalid_or_mixed_scopes_reject_before_python(self):
        cases = [{"STATE_PRODUCT": "unknown"}, {"SDK_STATE_WAVE": "2"}, {"SDK_FAMILY": "native-package"},
                 {"STATE_PRODUCT": "sdk", "SDK_FAMILY": "unknown"},
                 {"STATE_PRODUCT": "sdk", "SDK_FAMILY": "native-package ios-package"},
                 {"STATE_PRODUCT": "sdk-ios-binary", "SDK_FAMILY": "ios-package"}]
        cases += [{"STATE_PRODUCT": product, field: "not-empty"}
                  for product in ("sdk", "sdk-ios-binary") for field in ("COMPONENT", "PHASE", "TARGET", "BUILD_KEY")]
        for environment in cases:
            with self.subTest(environment=environment):
                result, args, token, _ = self.run_action("capture", **environment)
                self.assertNotEqual(0, result.returncode)
                self.assertIsNone(args)
                self.assertIsNone(token)

    def test_binary_worker_scopes_inputs_while_preflight_defers_full_state_to_collector(self):
        for family in ("core-binary", "android-binary"):
            for preflight in ("", "11"):
                with self.subTest(family=family, preflight=preflight):
                    result, args, _, output = self.run_action("capture", STATE_PRODUCT="sdk",
                        SDK_FAMILY=family, PREFLIGHT_WAVE=preflight)
                    self.assertEqual(0, result.returncode, result.stderr)
                    selected = (["--repository-root", str(Path(output).parent)] if preflight
                                else ["--family", family, "--scope-inputs"])
                    expected = self.capture_arguments(output, selected, sdk=True)
                    if preflight:
                        expected[3] = "capture-transport"
                    self.assertEqual(expected, args)

    def test_collect_routes_exact_family_and_preserves_legacy_scopes(self):
        cases = [({"PRODUCT": "sdk", "SDK_FAMILY": family, "WAVE": str(wave)}, True,
                  ["--family", family], str(wave)) for family, wave in FAMILY_WAVES.items()]
        cases += [({}, False, ["--state-wave", "0"], "1"),
                  ({"STATE_WAVE": "3", "WAVE": "4"}, False, ["--state-wave", "3"], "4"),
                  ({"PRODUCT": "sdk"}, True, [], "1"),
                  ({"PRODUCT": "sdk-ios-binary", "WAVE": "3"}, True, ["--ios-binary"], "3")]
        for environment, sdk, selected, wave in cases:
            with self.subTest(environment=environment):
                result, args, token, output = self.run_action("collect", **environment)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(self.collect_arguments(output, selected, sdk=sdk, wave=wave), args)
                self.assertEqual("synthetic environment-only token", token)

    def test_collect_rejects_unknown_and_cross_family_scopes_before_python(self):
        for environment in ({"PRODUCT": "unknown"}, {"SDK_FAMILY": "native-package"},
                {"PRODUCT": "sdk-ios-binary", "SDK_FAMILY": "ios-package"},
                {"PRODUCT": "sdk", "SDK_FAMILY": "unknown"},
                {"PRODUCT": "sdk", "SDK_FAMILY": "native-package javascript-metadata"}):
            with self.subTest(environment=environment):
                result, args, token, _ = self.run_action("collect", **environment)
                self.assertNotEqual(0, result.returncode)
                self.assertIsNone(args)
                self.assertIsNone(token)

    def test_runtime_reference_export_is_a_separate_post_collection_call(self):
        result, _, _, _ = self.run_action("collect")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(2, len(self.invocations))
        self.assertEqual(["-B", "ci/runtime_workflow.py", "export-references",
            "--handoff", "build/runtime-next/handoff", "--base-root", "/original input/with spaces",
            "--base-capture", "/original input/with spaces/capture-transport.json",
            "--destination", "build/runtime-reference-handoff", "--state-wave", "1"], self.invocations[1])
        result, _, _, _ = self.run_action("collect", PRODUCT="sdk")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(2, len(self.invocations))
        self.assertEqual(["--state-wave", "0", "--sdk-state-wave", "1"], self.invocations[1][-4:])
        for wave in ('4', '5'):
            result, _, _, _ = self.run_action("collect", PRODUCT="runtime", WAVE=wave)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(1, len(self.invocations))

    def test_python_failure_propagates_and_collection_forwards_capture_family(self):
        for name in ("capture", "collect"):
            with self.subTest(action=name):
                result, args, _, _ = self.run_action(name, PYTHON_EXIT="17")
                self.assertEqual(17, result.returncode)
                self.assertIsNotNone(args)
        before_collect = self.collect.split("    - id: collect", 1)[0]
        for name in ("product", "sdk-state-wave", "sdk-family", "state-wave"):
            self.assertIn(f"{name}: ${{{{ inputs.{name} }}}}", before_collect)


if __name__ == "__main__":
    unittest.main()
