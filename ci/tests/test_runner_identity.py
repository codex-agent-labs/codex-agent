from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CI_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CI_ROOT))

from runner_identity import (  # noqa: E402
    ROLES,
    TOOLCHAIN_KEYS,
    bound_toolchain,
    observe_identity,
    verify_directories,
    verify_manifest,
    write_manifest,
)


class RunnerIdentityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "gradle").mkdir()
        (self.root / "gradle/libs.versions.toml").write_text('kotlin = "2.3.10"\n', encoding="utf-8")
        self.identities = self.root / "identities"
        self.identities.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def identity(self, role: str) -> tuple[dict[str, str], dict[str, str]]:
        arch = "ARM64" if role == "linux-arm64-supervisor" else "X64"
        runner = {"os": "Linux", "arch": arch, "image": "ubuntu24", "imageVersion": "20260818.1"}
        toolchain = {key: f"observed-{key}" for key in TOOLCHAIN_KEYS}
        write_manifest(self.identities / ROLES[role][0], role, runner, toolchain)
        return runner, toolchain

    def test_capture_observes_installed_tools_and_normalizes_optional_tools(self) -> None:
        outputs = {
            ("./gradlew", "--version", "--no-daemon"): "Gradle 9.4.1\n",
            ("java", "-XshowSettings:properties", "-version"): (
                "    java.runtime.version = 17.0.15+6\n    java.vendor = Eclipse Adoptium\n"
            ),
            ("node", "--version"): "v24.18.0\n",
        }
        runner, toolchain = observe_identity(
            self.root,
            node_requested="24.18.0",
            environment={"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"},
            execute=lambda command, _root: outputs[command],
        )
        self.assertEqual({"os": "Linux", "arch": "X64", "image": "unavailable", "imageVersion": "unavailable"}, runner)
        self.assertEqual("9.4.1", toolchain["gradle"])
        self.assertEqual("2.3.10", toolchain["kotlinPlugin"])
        self.assertEqual("v24.18.0", toolchain["node"])
        self.assertEqual("unavailable", toolchain["rustc"])

    def test_apple_effective_compiler_sdk_and_flags_drive_lane_observation(self):
        from runner_identity import lane_inputs

        for tool in ("cc", "clang", "clang++", "ld", "ar", "swiftc", "override"):
            path = self.root / tool
            path.write_bytes(b"executable")
            path.chmod(0o755)
        env = dict(PATH=str(self.root), RUNNER_OS="macOS", DEVELOPER_DIR="/Xcode.app", RUST_REQUESTED="1.95.0")
        sdk = "24B2"

        def execute(command, cwd):
            if "--find" in command:
                return str(self.root / command[-1]) + "\n"
            return sdk if "--show-sdk-build-version" in command else "Apple clang version 17.0.0"

        def capture(**values):
            return lane_inputs("ios-rust-device", environment={**env, **values}, execute=execute)

        initial = capture()
        self.assertRegex(initial, "^sha256:[0-9a-f]{64}$")
        self.assertEqual(initial, capture(ImageVersion="20270501.01", GITHUB_RUN_ID="11", GITHUB_TOKEN="ignored"))
        for key in ("CFLAGS", "RUSTFLAGS", "IPHONEOS_DEPLOYMENT_TARGET", "DEVELOPER_DIR", "SDKROOT"):
            self.assertNotEqual(initial, capture(**{key:"other"}), key)
        sdk = "24B3"
        self.assertNotEqual(initial, capture())
        sdk = "24B2"
        self.assertEqual(initial, capture())
        (self.root / "clang").write_bytes(b"changed")
        self.assertNotEqual(initial, capture())
        alternate = capture(CC="override")
        self.assertRegex(alternate, "^sha256:[0-9a-f]{64}$")
        (self.root / "override").write_bytes(b"changed")
        self.assertNotEqual(alternate, capture(CC="override"))
        self.assertEqual("unavailable", capture(CC="missing"))
        self.assertEqual("unavailable", capture(CC="wrapper with arguments"))
        self.assertEqual("unavailable", capture(CARGO_TARGET_AARCH64_APPLE_IOS_LINKER="missing"))

    def test_android_rollover_binds_the_installed_sdk(self):
        from runner_identity import lane_inputs

        def capture():
            return lane_inputs("android", environment=dict(ANDROID_HOME=str(self.root), RUNNER_OS="Linux"),
                               execute=lambda command, cwd: "glibc 2.40")

        self.assertEqual("unavailable", capture())
        for name in ("platforms/android-37/android.jar", "platforms/android-37/source.properties",
                     "build-tools/37.0.0/source.properties", "build-tools/37.0.0/aapt2"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"tool")
        before = capture()
        self.assertRegex(before, "^sha256:[0-9a-f]{64}$")
        (self.root / "build-tools/37.0.0/aapt2").write_bytes(b"different")
        self.assertNotEqual(before, capture())
        (self.root / "platforms/android-37/android.jar").unlink()
        self.assertEqual("unavailable", capture())

    def test_only_reviewed_lane_tool_sets_can_omit_the_image_build(self):
        from receipt import _runner_matches
        from legacy_lanes import LANES
        from stage import TOOLCHAIN_IDENTITY

        mobile = {"ios-rust-device", "ios-rust-simulator", "ios-native-tests", "ios-framework-device",
                  "ios-framework-simulator", "ios-kotlin-tests", "ios-package", "ios-swift-tests",
                  "ios-privacy-metrics", "consumer-ios-device", "consumer-ios-simulator", "consumer-common"}
        apple = mobile | {"ios-swift-build"}
        node = {"contracts", "consumer-node-js", "consumer-node-wasm", "consumer-common"}
        observed = apple | node | {"consumer-desktop", "consumer-android", "android"}
        for lane in LANES:
            runner = dict(os="macOS" if lane in apple else "Linux", arch="X64", image="image", imageVersion="1")
            current = dict(runner, imageVersion="2")
            tools = {key: "tool" for key in TOOLCHAIN_IDENTITY}
            tools["platformInputs"] = "sha256:" + "1" * 64
            tools["rustc"] = "release=1.95.0;commit=" + "a" * 40 + ";host=aarch64-apple-darwin"
            self.assertEqual(lane in observed, _runner_matches(runner, current, lane, tools), lane)
            if lane not in observed:
                continue
            self.assertFalse(_runner_matches(runner, current, lane, None))
            self.assertFalse(_runner_matches(runner, dict(current, arch="ARM64"), lane, tools))
            for key, group in (("xcode", apple), ("swift", apple), ("node", node), ("rustc", mobile),
                               ("cargo", mobile), ("javaRuntime", observed), ("gradle", observed),
                               ("kotlinPlugin", observed), ("javaVendor", observed), ("platformInputs", observed)):
                with self.subTest(lane=lane, key=key):
                    self.assertEqual(lane not in group,
                                     _runner_matches(runner, current, lane, {**tools, key: "unavailable"}))
                    self.assertFalse(_runner_matches(runner, current, lane,
                                                     {k:v for k,v in tools.items() if k != key}))

    def test_bind_requires_both_canonical_role_manifests(self) -> None:
        self.identity("linux-arm64-supervisor")
        with self.assertRaisesRegex(ValueError, "file set mismatch"):
            bound_toolchain(self.identities)
        self.identity("linux-x64-cross-builder")
        bindings = dict(item.split("=", 1) for item in bound_toolchain(self.identities))
        for role, (filename, key, _) in ROLES.items():
            self.assertEqual(hashlib.sha256((self.identities / filename).read_bytes()).hexdigest(), bindings[key], role)

    def test_role_cannot_claim_the_wrong_runner(self) -> None:
        runner = {"os": "Linux", "arch": "X64", "image": "ubuntu24", "imageVersion": "20260818.1"}
        toolchain = {key: f"observed-{key}" for key in TOOLCHAIN_KEYS}
        with self.assertRaisesRegex(ValueError, "wrong or unidentified runner"):
            write_manifest(
                self.identities / ROLES["linux-arm64-supervisor"][0],
                "linux-arm64-supervisor",
                runner,
                toolchain,
            )

    def test_producer_requires_an_identified_hosted_image(self) -> None:
        runner = {"os": "Linux", "arch": "ARM64", "image": "unavailable", "imageVersion": "unavailable"}
        toolchain = {key: f"observed-{key}" for key in TOOLCHAIN_KEYS}
        with self.assertRaisesRegex(ValueError, "wrong or unidentified runner"):
            write_manifest(
                self.identities / ROLES["linux-arm64-supervisor"][0],
                "linux-arm64-supervisor",
                runner,
                toolchain,
            )

    def test_linux_arm_staging_fails_closed_without_producer_identities(self) -> None:
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({
            "lanes": {
                "desktop-linux-arm64": {
                    "build": True,
                    "test": False,
                    "metadata": False,
                },
            },
        }), encoding="utf-8")
        result = subprocess.run(
            [
                sys.executable,
                str(CI_ROOT / "stage.py"),
                "--plan", str(plan),
                "--lane", "desktop-linux-arm64",
                "--output", str(self.root / "output"),
                "--artifact-name", "codex-agent-ci-desktop-linux-arm64-tree",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Linux ARM64 staging requires exact producer identities", result.stdout)

    def test_noncanonical_or_mutated_transport_is_rejected(self) -> None:
        for role in ROLES:
            self.identity(role)
        actual = self.root / "actual"
        actual.mkdir()
        for filename, _, _ in ROLES.values():
            (actual / filename).write_bytes((self.identities / filename).read_bytes())
        verify_directories(self.identities, actual)
        target = actual / ROLES["linux-x64-cross-builder"][0]
        target.write_bytes(target.read_bytes().replace(b"observed-node", b"tampered-node"))
        with self.assertRaisesRegex(ValueError, "Transported producer identity mismatch"):
            verify_directories(self.identities, actual)
        with self.assertRaisesRegex(ValueError, "Current producer identity mismatch"):
            verify_manifest(
                self.identities / ROLES["linux-x64-cross-builder"][0],
                target,
                "linux-x64-cross-builder",
            )


if __name__ == "__main__":
    unittest.main()
