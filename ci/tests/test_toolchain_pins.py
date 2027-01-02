"""D9. Check parsed setup calls and version forwarding, including omitted inputs."""
from collections import Counter
import unittest

from ci.tests.test_sdk_recovery_wiring import ROOT, load_documents


SETUP = {f"actions/setup-{tool}": tool + "-version" for tool in ("java", "python", "node", "dotnet")}
SETUP["dtolnay/rust-toolchain"] = "toolchain"
VERSIONS = {
    "java-version": "17.0.21+9", "python-version": "3.11.17", "node-version": "24.18.0",
    "toolchain": "1.95.0", "rust-version": "1.95.0", "dotnet-version": "8.0.419", "xcode-version": "26.6",
}
# Inputs are checked again at every caller. Reject new expression forms until reviewed.
FORWARD = {
    ("setup-kmp", "node-version"): "${{ inputs.node-version }}",
    ("run-ci-lane", "node-version"): "${{ inputs.node-version != 'none' && inputs.node-version || '' }}",
    ("run-ci-lane", "toolchain"): "${{ inputs.rust-version }}",
    ("run-runtime-product-phase", "node-version"):
        "${{ (inputs.component == 'node-js' || inputs.component == 'node-wasm') && "
        "(inputs.phase == 'binary' || inputs.phase == 'validation') && '24.18.0' || '' }}",
}
# The systems each exact release is published for: actions/python-versions, nodejs.org,
# the .NET release metadata and Temurin, read 2026-12-29. Python 3.11.9 is the last 3.11
# with Windows and macOS builds.
EVERY = {"Linux", "macOS", "Windows"}
PUBLISHED = {
    "python-version": {"3.11.17": {"Linux"}, "3.11.9": EVERY, "3.12.10": EVERY},
    "node-version": {"24.18.0": EVERY}, "dotnet-version": {"8.0.419": EVERY}, "java-version": {"17.0.21+9": EVERY},
}
BY_SYSTEM = {"python-version": ("${{ runner.os == 'Linux' && '3.11.17' || '3.11.9' }}",
                                {"Linux": "3.11.17", "macOS": "3.11.9", "Windows": "3.11.9"})}
# Composite actions that do not run on every system. The Python packager pins its Linux prefix.
ACTION_SYSTEMS = {"sdk-native-package-worker": {"Linux"}}
# Keep the release and diagnostic routes out of product policy. Each exception
# names one job and its exact observed input, so it cannot hide another call.
RUST_195 = "dtolnay/rust-toolchain@a5f673d0ba8626c3977bb416a1612774bc82181b"
EXCEPTIONS = Counter([
    ("approved-reuse", "frozen", "python-version", "3.11"),
    *(("reuse-qualification", job, "python-version", "3.12")
      for job in ("qualify", "completed-sdk", "completed-sdk-checkpoint")),
    ("ci", "build-logic-diagnostics", "python-version", "3.12.10"),
    ("publish", "publish-core", "java-version", "21"),
    ("release-candidate", "stage-candidate", "java-version", "21"),
])


class ToolchainPinsTest(unittest.TestCase):
    def test_setup_versions_and_callers(self):
        exceptions = Counter()
        workflow = ROOT / ".github/workflows"
        paths = sorted(workflow.glob("*.y*ml")) + sorted((ROOT / ".github/actions").rglob("action.y*ml"))
        for path, doc in zip(paths, load_documents(paths), strict=True):
            # This historical diagnostic workflow cannot publish product phases.
            if path == workflow / "portable-reuse-proof.yml":
                continue
            name = path.stem if path.parent == workflow else path.parent.name
            for key, spec in doc.get("inputs", {}).items():
                if key in VERSIONS:
                    self.assertIn(spec.get("default"), (None, "", "none", VERSIONS[key]), (name, key))
            for job, definition in doc.get("jobs", {"action": doc.get("runs", {})}).items():
                for step in definition.get("steps", []):
                    uses = step.get("uses", "").split("@")[0]
                    params = step.get("with", {})
                    keys = set(params).intersection(VERSIONS)
                    if uses in SETUP:
                        keys.add(SETUP[uses])
                    for key in keys:
                        value = params.get(key)
                        # These two uses select 1.95.0 by the exact release action revision.
                        if (key == "toolchain" and key not in params
                                and step.get("uses") == RUST_195 and (name, job) in {
                                    ("sdk-validation", "native-wrapper-source-checks"),
                                    ("sdk-native-validation-worker", "action")}):
                            continue
                        if value == VERSIONS[key] or (name, key) in FORWARD and value == FORWARD[name, key]:
                            continue
                        if name == "sdk-native-validation-worker" and key in BY_SYSTEM and value == BY_SYSTEM[key][0]:
                            continue
                        if name == "sdk-consumer-validation" and key == "node-version" and value in (
                                "${{ contains(matrix.lane, 'node') && '24.18.0' || 'none' }}",
                                "${{ contains(matrix.lane, 'node') && '24.18.0' || '' }}"):
                            continue
                        exceptions[name, job, key, value] += 1
        self.assertFalse(exceptions - EXCEPTIONS, exceptions - EXCEPTIONS)
        self.assertFalse(EXCEPTIONS - exceptions, EXCEPTIONS - exceptions)

    def test_exact_versions_are_published_for_every_system_that_uses_them(self):
        labels = {"ubuntu": "Linux", "macos": "macOS", "windows": "Windows"}
        workflow, checked = ROOT / ".github/workflows", set()
        paths = sorted(workflow.glob("*.y*ml")) + sorted((ROOT / ".github/actions").rglob("action.y*ml"))
        for path, doc in zip(paths, load_documents(paths), strict=True):
            name = path.stem if path.parent == workflow else path.parent.name
            for job, definition in doc.get("jobs", {"action": doc.get("runs", {})}).items():
                system = labels.get(str(definition.get("runs-on", "")).split("-")[0])
                systems = {system} if system else ACTION_SYSTEMS.get(name, EVERY) if path.parent != workflow else EVERY
                for step in definition.get("steps", []):
                    key = SETUP.get(step.get("uses", "").split("@")[0])
                    value = step.get("with", {}).get(key)
                    if key not in PUBLISHED or value is None:
                        continue
                    expression, selected = BY_SYSTEM.get(key, (None, {}))
                    for system in systems:
                        version = selected[system] if value == expression else value
                        # A major or minor selects whatever that system has. Forwarded inputs are pinned at the caller.
                        if version in PUBLISHED[key] or str(version).count(".") >= 2 and "${{" not in str(version):
                            self.assertIn(system, PUBLISHED[key].get(version, ()), (name, job, key, version))
                            checked.add((name, key, version, system))
        for system, version in BY_SYSTEM["python-version"][1].items():
            self.assertIn(("sdk-native-validation-worker", "python-version", version, system), checked)

    def test_wrapper_is_exact_and_checksum_pinned(self):
        text = (ROOT / "gradle/wrapper/gradle-wrapper.properties").read_text()
        self.assertRegex(text, r"(?m)^distributionSha256Sum=[0-9a-f]{64}$")
        self.assertRegex(text, r"(?m)^distributionUrl=.*gradle-[0-9]+\.[0-9]+(\.[0-9]+)?-bin\.zip$")
