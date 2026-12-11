"""No CI Gradle command fetches from a repository unverified, except the known ones listed here (S85).

S58 and S85 tries 1 and 3 each lost a campaign to a different Gradle command that downloaded from
Maven Central without dependency verification: Central refused the runner (HTTP 429) for the whole
retry window, and gradle_retry.py never moves an unverified command to the mirror. Each one was found
only when Central happened to refuse that command during a campaign. Every place CI starts Gradle is
therefore classified here, in the fast gate:

  offline     --offline: reads only what a strict prefetch or a verified seed already fetched;
  strict      --dependency-verification=strict: gradle_retry.py and the seeds read the mirror first;
  version     only ``gradlew --version``: the distribution is checked by distributionSha256Sum;
  delegated   hands the wrapper to a registered Python launcher (LAUNCHERS);
  wrapper     gradle_retry.py itself: runs the command its caller passes, classified at the caller;
  reference   names the wrapper without starting it (file inventories, recorded-command checks);
  unverified  a known exception. UNVERIFIED_SHELL and the unverified Python entries may only shrink
              (9.5.8 step 1 converts them): a new unverified command fails here.

Shell and workflow commands are classified one by one from their text. Python launch sites are
registered per function, because their commands are assembled across helpers: a function that newly
names the wrapper fails until it is registered, and each registered claim must still appear in its
source.

Nested builds that the build-logic suites' tests start through Gradle TestKit are not listed here: during
a suite run, build-logic-tests.py fails every online one at run time (S90), so they all run offline.
"""

import ast
import collections
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STRICT = "--dependency-verification=strict"
RUN_LANE = "ci/run-lane.sh"
_DIRECT = re.compile(r"(?<![\w/.-])\./gradlew(?![\w.-])")
_RUN_LANE_CALL = re.compile(r"(?<![\w-])(?:offline_gradlew|gradlew)(?=\s)")
_RUN_LANE_DEFINITION = re.compile(r"^(?:offline_)?gradlew\(\) \{")

# Unverified shell and workflow commands: (file, the command's first four words from the wrapper) -> count.
# Only ever remove entries (and lower the ceiling): convert the command to a strict prefetch plus --offline.
UNVERIFIED_SHELL = {
    (".github/actions/run-ci-lane/action.yml",
     './gradlew --stacktrace -PcodexAgent.candidateCommit="$VALIDATION_COMMIT" "-P$property=$evidence"'): 1,
    (".github/workflows/android-runtime-evidence.yml",
     "./gradlew :tooling:android-runtime-evidence:recordFirebaseAndroidRuntimeEvidence"): 1,
    (".github/workflows/ci.yml", "./gradlew help -Pkotlin.daemon.jvmargs=-Xmx2g --no-configuration-cache"): 1,
    (".github/workflows/ci.yml", "./gradlew -p gradle/build-logic test"): 1,
    (".github/workflows/sdk-binding-parity.yml",
     "./gradlew :codex-agent-sdk:verifyPythonBindingParity :codex-agent-sdk:verifyCSharpBindingParity "
     ":codex-agent-sdk:verifyRustBindingParity"): 1,
    (".github/workflows/sdk-binding-parity.yml",
     './gradlew verifySdkBindingParity -PcodexAgent.sdkBindingEvidenceDirectory="$PWD/$binding_root/m11" '
     '-PcodexAgent.sdkCanonicalApiReport="$PWD/$api_report"'): 1,
    (RUN_LANE, 'gradlew "${tasks[@]}" "${args[@]}"'): 2,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:exportCodexAgentIosNativeTestsProof "${args[@]}"'): 1,
    (RUN_LANE, "gradlew :codex-agent-runtime-ios:verifyAppleToolchain "
               ":codex-agent-runtime-ios:exportCodexAgentIosArm64RustSlice \"${args[@]}\""): 1,
    (RUN_LANE, "gradlew :codex-agent-runtime-ios:verifyAppleToolchain "
               ":codex-agent-runtime-ios:exportCodexAgentIosSimulatorArm64RustSlice \"${args[@]}\""): 1,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:linkReleaseFrameworkIosArm64 "${args[@]}"'): 1,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:linkReleaseFrameworkIosSimulatorArm64 "${args[@]}"'): 1,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:iosSimulatorArm64Test "${args[@]}"'): 1,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:verifyCodexAgentSwiftSimulatorCompilation "${args[@]}"'): 2,
    (RUN_LANE, 'gradlew :codex-agent-runtime-ios:generateCodexAgentAppleBindingEvidence "${args[@]}"'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerCommon "${args[@]}" ;;'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerAndroid "${args[@]}"; exit'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerDesktop "${args[@]}" ;;'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerIosDevice "${args[@]}" ;;'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerIosSimulator "${args[@]}" ;;'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerNodeJs "${args[@]}" ;;'): 1,
    (RUN_LANE, 'gradlew verifyStagedKmpConsumerNodeWasm "${args[@]}" ;;'): 1,
}
UNVERIFIED_SHELL_CEILING = 24

# Python launchers that receive the wrapper from a delegating site: (file, function) and the strict or
# offline argument their command must carry.
LAUNCHERS = {
    "_runtime_worker_command": ("ci/product_reuse.py",
                                '*(["--dependency-verification=strict"] if verified_fetch else ["--offline"])'),
    "seed_sdk_gradle_dependencies": ("ci/products/gradle_bootstrap.py",
                                     '"resolveSdkBuildDependencies", "--dependency-verification=strict"'),
    "seed_sdk_maven_binary_dependencies": ("ci/products/gradle_bootstrap.py",
                                           "'--dependency-verification=strict'"),
}
# Workflow lines that name the wrapper only to pass it to a registered launcher.
EMBEDDED = {(".github/workflows/cache-warm.yml", "seed_sdk_gradle_dependencies")}

_WORKER = "_runtime_worker_command"
# Python functions (or "<module>") that name the Gradle wrapper: mode and the source text proving it.
PYTHON = {
    (".github/actions/run-ci-lane/apple_source_validation.py", "run_retained_swift_source"):
        ("offline", 'command = [str(wrapper), _TASK, "--offline"'),
    (".github/actions/run-ci-lane/build-logic-tests.py", "_runtime_command"):
        ("strict", '"runtime/build-logic", "test", _STRICT,'),
    (".github/actions/run-ci-lane/build-logic-tests.py", "prefetch"):
        ("strict", "common = [_STRICT,"),
    (".github/actions/run-ci-lane/build-logic-tests.py", "run"):
        ("strict", '"gradle/build-logic", "test", _STRICT,'),
    (".github/actions/run-ci-lane/gradle_retry.py", "launcher"): ("wrapper", None),
    (".github/actions/run-ci-lane/gradle_retry.py", "run"): ("wrapper", None),
    (".github/actions/run-ci-lane/installed-consumer/dependencies.py", "prepare_dependencies"):
        ("strict", '"resolveInstalledConsumerDependencies", "--dependency-verification=strict"'),
    (".github/actions/run-ci-lane/installed-consumer/dependencies.py", "prepare_dependencies.unchanged"):
        ("reference", None),
    (".github/actions/run-ci-lane/runtime_reviewed_validation.py", "<module>"): ("reference", None),
    ("ci/product_reuse.py", "_runtime_worker_command"):
        ("strict", LAUNCHERS["_runtime_worker_command"][1]),
    ("ci/product_reuse.py", "_runtime_worker_environment"): ("reference", None),
    ("ci/products/gradle_bootstrap.py", "prepare_core_consumer_dependencies"):
        ("delegated", "seed_sdk_maven_binary_dependencies"),
    ("ci/products/sdk_facade_execution_observation.py", "capture_facade_execution_observation"):
        ("offline", 'prefix + ["--offline", "--no-daemon", "--version"]'),
    ("ci/products/sdk_facade_execution_observation.py", "verify_facade_execution_observation"):
        ("reference", None),
    ("ci/products/sdk_facade_source.py", "<module>"): ("reference", None),
    ("ci/products/sdk_facade_validation.py", "verify_facade_consumer_evidence"): ("reference", None),
    ("ci/products/sdk_facade_validation_admission.py", "_context"): ("reference", None),
    ("ci/products/selection.py", "_classify"): ("reference", None),
    ("ci/products/toolchain.py", "observe_producer"):
        ("version", '(str(wrapper_executable), "--version", "--no-daemon")'),
    ("ci/runner_identity.py", "observe_identity"): ("version", '("./gradlew", "--version", "--no-daemon")'),
    ("ci/runtime_phase10_library_caller.py", "verify_imported_original_source"): ("reference", None),
    ("ci/sdk_android_evidence_capture.py", "<module>"): ("reference", None),
    ("ci/sdk_android_evidence_capture.py", "command"): ("unverified", None),
    ("ci/sdk_android_evidence_capture.py", "source_checks"): ("unverified", None),
    ("ci/sdk_android_metadata_original.py", "_worker"): ("delegated", _WORKER),
    ("ci/sdk_android_validation_workflow.py", "_prepare_installed_dependencies"):
        ("delegated", "seed_sdk_gradle_dependencies"),
    # --offline except for the legacy Android projection, which still fetches unverified.
    ("ci/sdk_android_validation_workflow.py", "_run_retained_installed_consumer"): ("unverified", None),
    ("ci/sdk_completion.py", "run_local_repository_gradle"): ("offline", '[str(root / "gradlew"), "--offline",'),
    ("ci/sdk_facade_metadata_original.py", "_worker"): ("delegated", _WORKER),
    ("ci/sdk_ios_original_validation.py", "_worker"): ("delegated", _WORKER),
    ("ci/sdk_maven_original.py", "_worker"): ("delegated", _WORKER),
    ("ci/sdk_workflow.py", "execute_java_parity"):
        ("offline", '"--offline", "--no-configuration-cache", "--no-build-cache", "--console=plain"]'),
    ("ci/sdk_workflow.py", "execute_parity"): ("unverified", None),
}
UNVERIFIED_PYTHON_CEILING = 4


def tracked(*patterns):
    """Tracked files matching the patterns, without test files (their fixtures name the wrapper)."""
    output = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=ROOT, check=True,
                            capture_output=True).stdout.decode()
    return sorted(path for path in output.split("\0")
                  if path and not re.search(r"(^|/)tests?/|(^|/)test_[^/]*$", path))


def shell_commands(text):
    """(line, command) for every non-comment line naming gradlew, with continuation lines joined."""
    lines, result, index = text.split("\n"), [], 0
    while index < len(lines):
        line = lines[index]
        if "gradlew" not in line or line.lstrip().startswith("#"):
            index += 1
            continue
        start, command = index, line
        while command.rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            command = command.rstrip()[:-1] + " " + lines[index].strip()
        index += 1
        result.append((start + 1, " ".join(command.split())))
    return result


def classify_shell(relative, command):
    """Return (mode, key); key is the command's first four words from the wrapper, for unverified ones."""
    if relative == RUN_LANE and _RUN_LANE_DEFINITION.match(command):
        return "definition", None
    match = _DIRECT.search(command) or (_RUN_LANE_CALL.search(command) if relative == RUN_LANE else None)
    if match is None:
        launcher = next((name for name in LAUNCHERS if f"{name}(" in command), None)
        if launcher is not None and (relative, launcher) in EMBEDDED:
            return "delegated", None
        return "unclassified", command
    tail = command[match.start():]
    arguments = [word.strip("\"')") for word in tail.split()[1:]]
    if tail.startswith("offline_gradlew") or "--offline" in arguments:
        return "offline", None
    if STRICT in arguments:
        return "strict", None
    if arguments and set(arguments) <= {"--version", "--no-daemon"} and "--version" in arguments:
        return "version", None
    return "unverified", " ".join(tail.split()[:4])


def _names_wrapper(value):
    return value in ("gradlew", "gradlew.bat", "./gradlew") or value.endswith("/gradlew") or \
        "appname=gradlew" in value


def python_sites(text):
    """{qualified function or "<module>": its source} for every scope that names the Gradle wrapper."""
    tree, found = ast.parse(text), {}

    def visit(node, stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, stack + [child])
                continue
            if isinstance(child, ast.Constant) and isinstance(child.value, str) and _names_wrapper(child.value):
                name = ".".join(scope.name for scope in stack) or "<module>"
                found[name] = ast.get_source_segment(text, stack[-1]) if stack else text
            visit(child, stack)

    visit(tree, [])
    return found


def function_source(relative, name):
    text = (ROOT / relative).read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(text, node)
    raise AssertionError(f"{relative} has no function {name}")


class GradleFetchGuardTest(unittest.TestCase):
    def test_every_shell_and_workflow_gradle_command_is_verified_or_a_known_exception(self):
        found, unclassified = collections.Counter(), []
        for relative in tracked("*.sh", "*.yml", "*.yaml"):
            for line, command in shell_commands((ROOT / relative).read_text()):
                mode, key = classify_shell(relative, command)
                if mode == "unclassified":
                    unclassified.append(f"{relative}:{line}: {key}")
                elif mode == "unverified":
                    found[(relative, key)] += 1
        self.assertEqual([], unclassified, "a line names gradlew but starts no wrapper this guard recognises")
        new = {key: count for key, count in found.items() if count > UNVERIFIED_SHELL.get(key, 0)}
        self.assertEqual({}, new, "new unverified Gradle command: fetch strictly (root-dependency-prefetch.sh) "
                                  "and run it --offline, or pass --dependency-verification=strict")
        self.assertEqual(UNVERIFIED_SHELL, dict(found), "a listed unverified command changed or was converted: "
                                                        "update UNVERIFIED_SHELL and lower the ceiling")
        self.assertLessEqual(sum(UNVERIFIED_SHELL.values()), UNVERIFIED_SHELL_CEILING)

    def test_run_lane_wrappers_keep_their_fetch_mode(self):
        text = (ROOT / RUN_LANE).read_text()
        self.assertIn('gradlew() { python3 -B "$PWD/.github/actions/run-ci-lane/gradle_retry.py" ./gradlew "$@"; }',
                      text)
        self.assertIn('offline_gradlew() {\n  gradlew --offline --init-script '
                      '"$PWD/.github/actions/run-ci-lane/maven-central-mirror-offline.init.gradle" "$@"\n}', text)
        self.assertIn(f'STRICT = "{STRICT}"', (ROOT / ".github/actions/run-ci-lane/gradle_retry.py").read_text())
        self.assertIn("_STRICT = _GRADLE_RETRY.STRICT",
                      (ROOT / ".github/actions/run-ci-lane/build-logic-tests.py").read_text())
        self.assertRegex((ROOT / "gradle/wrapper/gradle-wrapper.properties").read_text(),
                         r"(?m)^distributionSha256Sum=[0-9a-f]{64}$")

    def test_every_python_scope_naming_the_wrapper_is_registered_with_its_evidence(self):
        found = {}
        for relative in tracked("*.py"):
            for name, source in python_sites((ROOT / relative).read_text()).items():
                found[(relative, name)] = source
        self.assertEqual(sorted(PYTHON), sorted(found), "register each Python scope that names gradlew in PYTHON "
                                                        "with how its command fetches")
        for key, (mode, evidence) in PYTHON.items():
            with self.subTest(site=key):
                if mode == "delegated":
                    self.assertIn(evidence, LAUNCHERS)
                    self.assertIn(f"{evidence}(", found[key])
                elif mode in ("offline", "strict", "version"):
                    self.assertIn(evidence, found[key])
                else:
                    self.assertIn(mode, ("wrapper", "reference", "unverified"))
                    self.assertIsNone(evidence)
        unverified = [key for key, (mode, _) in PYTHON.items() if mode == "unverified"]
        self.assertLessEqual(len(unverified), UNVERIFIED_PYTHON_CEILING)

    def test_registered_launchers_fetch_strictly_or_stay_offline(self):
        for name, (relative, evidence) in LAUNCHERS.items():
            with self.subTest(launcher=name):
                self.assertIn(evidence, function_source(relative, name))

    def test_classifier_recognises_each_mode(self):
        cases = {
            "python3 -B gradle_retry.py ./gradlew --offline ciProductPhase": "offline",
            "python3 -B gradle_retry.py ./gradlew --dependency-verification=strict help": "strict",
            "gradle_output=$(python3 -B gradle_retry.py ./gradlew --version --no-daemon)": "version",
            "python3 -B gradle_retry.py ./gradlew help --stacktrace": "unverified",
            "python3 -B gradle_retry.py ./gradlew --version help": "unverified",
        }
        for command, mode in cases.items():
            with self.subTest(command=command):
                self.assertEqual(mode, classify_shell(".github/workflows/x.yml", command)[0])
        self.assertEqual("offline", classify_shell(RUN_LANE, 'offline_gradlew :a:b "${args[@]}"')[0])
        self.assertEqual("unverified", classify_shell(RUN_LANE, 'gradlew :a:b "${args[@]}"')[0])
        self.assertEqual("definition", classify_shell(RUN_LANE, "offline_gradlew() {")[0])
        self.assertEqual("unclassified", classify_shell(".github/workflows/x.yml", "sh gradlew build")[0])
        self.assertEqual([(1, "a ./gradlew b c")], shell_commands("a ./gradlew \\\n   b \\\n c"))
        self.assertEqual({"f": "def f():\n    return ['gradlew', '--offline']"},
                         python_sites("def f():\n    return ['gradlew', '--offline']\n"))


if __name__ == "__main__":
    unittest.main()
