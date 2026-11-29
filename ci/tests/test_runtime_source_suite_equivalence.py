"""9.5.1: every Runtime source suite the retired legacy lanes ran has a phase producer that gates staging.

Static pins over the build scripts; the hosted campaign's receipts prove execution (33 / 34 / 21 / 244).
"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "runtime/build-logic/src/main/kotlin/codexagent.desktop-runtime.gradle.kts"
MODULE = ROOT / "codex-agent-runtime-desktop/build.gradle.kts"
RUNNER = ROOT / ".github/actions/run-ci-lane/build-logic-tests.py"
LANES = ROOT / "ci/run-lane.sh"


def _block(text: str, start: str) -> str:
    index = text.index(start)
    body = index + len(start.rstrip("{ "))  # braces inside the header (e.g. "${targetTitle}") do not count
    depth, seen = 0, False
    for offset, character in enumerate(text[body:], start=body - index):
        if character == "{":
            depth, seen = depth + 1, True
        elif character == "}":
            depth -= 1
            if seen and depth == 0:
                return text[index:index + offset + 1]
    raise AssertionError(f"unterminated block {start}")


class RuntimeSourceSuiteEquivalenceTest(unittest.TestCase):
    plugin = PLUGIN.read_text(encoding="utf-8")
    module = MODULE.read_text(encoding="utf-8")

    def test_the_retired_lanes_ran_exactly_these_runtime_source_suites(self):
        lanes = LANES.read_text(encoding="utf-8")
        self.assertIn("runtime_gradle jvm :codex-agent-runtime-desktop:jvmTest", lanes)
        self.assertIn("runtime_gradle node-wasm :codex-agent-runtime-desktop:wasmJsNodeTest", lanes)
        self.assertIn("./gradlew :build-logic:test --tests '*RuntimeEvidence*'", lanes)
        self.assertNotIn("jsNodeTest", lanes)  # D36: never ran before 9.5.1

    def test_jvm_binary_staging_requires_the_exact_jvm_suite(self):
        verify = _block(self.plugin, 'tasks.register<VerifyRuntimeSourceTestsTask>("verifyJvmRuntimeSourceTests")')
        self.assertIn('dependsOn("jvmTest")', verify)
        self.assertIn('listOf("commonTest", "desktopTest", "jvmTest")', verify)
        self.assertIn('executedNameSuffix.set("[jvm]")', verify)
        stage = _block(self.plugin, 'tasks.register<Sync>("stageJvmRuntimeBinaryOutputs")')
        self.assertIn("verifyJvmRuntimeSourceTests", stage)

    def test_node_suites_gate_the_phases_their_test_changes_reselect(self):
        helper = _block(self.module, "fun registerNodeRuntimeSourceTestVerification(")
        self.assertIn('listOf("commonTest", "webTest", backendSourceSet)', helper)
        self.assertIn('executedClassPrefix.set("$testTask.")', helper)
        self.assertIn('registerNodeRuntimeSourceTestVerification("verifyNodeJsRuntimeSourceTests", "jsNodeTest", "jsTest", "[js, node]")',
                      self.module)
        self.assertIn('registerNodeRuntimeSourceTestVerification("verifyNodeWasmRuntimeSourceTests", "wasmJsNodeTest", "wasmJsTest", "[wasmJs, node]")',
                      self.module)
        stage = _block(self.module, 'tasks.register<Sync>("stageNodeJsRuntimeBinaryOutputs")')
        self.assertIn("verifyNodeJsRuntimeSourceTests", stage)
        self.assertIn('tasks.named("stageNodeWasmRuntimeValidation") { dependsOn(verifyNodeWasmRuntimeSourceTests) }',
                      self.module)

    def test_native_validation_requires_the_full_packaged_suite_on_every_host(self):
        suite = _block(self.plugin, "val verifyNativeSourceSuite = run {")
        self.assertNotIn("linuxArm64", suite.replace("linux-arm64 included", ""))
        self.assertIn('outputs/validation-runner/$executableName', suite)
        self.assertIn("filter.excludeTestsMatching(DESKTOP_RUNTIME_TEST_CLASS)", suite)
        self.assertIn('excludedTests.set(desktopRuntimeTestMethods.map { "$DESKTOP_RUNTIME_TEST_CLASS#$it" })', suite)
        self.assertIn('listOf("commonTest", "desktopTest", "nativeTest")', suite)
        stage = _block(self.plugin, 'tasks.register<Sync>("stage${targetTitle}RuntimeValidation")')
        self.assertIn("dependsOn(verifyNativeSourceSuite)", stage)
        self.assertNotRegex(stage, r"if \(verifyNativeSourceSuite")

    def test_runtime_build_logic_tests_run_hosted_with_one_named_exclusion(self):
        runner = RUNNER.read_text(encoding="utf-8")
        self.assertIn('"-p", "runtime/build-logic", "test"', runner)
        build = (ROOT / "runtime/build-logic/build.gradle.kts").read_text(encoding="utf-8")
        self.assertEqual(1, len(re.findall(r"excludeTestsMatching\(", build)))
        self.assertIn("RuntimeIsolationFixtureTest.standalone Runtime authenticates genuine Contract", build)


if __name__ == "__main__":
    unittest.main()
