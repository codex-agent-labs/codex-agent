"""Refuse new Gradle fetches outside the reviewed retry paths (S85, S88, PR 44).

Inspect each tracked command, including shell in workflow YAML. Python assembles commands
across helpers. Count launcher references even inside an already reviewed function, trace
Runtime and SDK command builders separately, and check both ends of each online delegation.
These structural checks complement the refusal fixtures. They cannot follow arbitrary eval.
The build-logic suites enforce the offline rule on nested TestKit builds at runtime (S90).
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
LANE = ".github/actions/run-ci-lane/"
SEED = "ci/products/gradle_bootstrap.py"
PRODUCT = "ci/product_reuse.py"
BUILD = LANE + "build-logic-tests.py"
ANDROID = "ci/sdk_android_evidence_capture.py"
LEGACY = "ci/sdk_android_validation_workflow.py"
_WRAPPER = re.compile(r"(?<![\w.-])(?:offline_)?gradlew(?:\.bat)?(?![\w.-])|"
                      r"org\.gradle\.(?:launcher\.GradleMain|wrapper\.GradleWrapperMain)|gradle-wrapper\.jar|"
                      r"(?<![\w.-])gradle(?:\.bat)?(?=\s)")
# The setup actions interpolate "$gradle" as a version string.
_SHELL = re.compile(_WRAPPER.pattern + r"""|(?<![\w.$-])gradle(?:\.bat)?(?=["';|&]|$)""")
_DRIVER = re.compile(r'python3 -B (?:\.github/actions/run-ci-lane/gradle_retry\.py|'
                     r'"(?:\$PWD/\.github/actions/run-ci-lane|\$lane)/gradle_retry\.py")'
                     r'( --prefetch-on-refusal)? $')


def tracked(*patterns):
    """Check callers, excluding the distribution wrapper itself and synthetic test fixtures."""
    output = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=ROOT, check=True,
                            capture_output=True).stdout.decode()
    return sorted(path for path in output.split("\0")
                  if path and path != "gradlew.bat" and not path.startswith("ci/tests/test_")
                  and (path.startswith(("ci/", ".github/"))
                       or not re.search(r"(^|/)tests?/|(^|/)test_[^/]*$", path)))


def shell_commands(text):
    """Join continuations before checking the driver and its flags."""
    lines = iter(enumerate(text.splitlines(), start=1))
    for start, line in lines:
        if line.lstrip().startswith("#"):
            continue
        while line.rstrip().endswith("\\"):
            line = line.rstrip()[:-1] + " " + next(lines, (0, ""))[1].strip()
        # "gradle" is also the name of the directory containing the root pins.
        # Remove only a complete file predicate, preserving every command around it.
        line = re.sub(r"\[\s+-L\s+gradle\s+\]", "[ -L DIR ]", line)
        if _SHELL.search(line):
            yield start, " ".join(line.split())


def shell_guarded(relative, command):
    # The driver definition is checked independently. Never skip a second invocation
    # sharing a logical line with an allowed one.
    if relative == RUN_LANE and command.startswith("gradlew() {"):
        command = command.removeprefix("gradlew() {").strip()
    if relative == RUN_LANE and command == "offline_gradlew() {":
        return True
    matches = list(_SHELL.finditer(command))
    if len(matches) != 1:
        return False
    match = matches[0]
    if relative == ".github/workflows/cache-warm.yml" and command.startswith("seed_sdk_gradle_dependencies("):
        return True
    prefix = command[:match.start()]
    if relative == RUN_LANE and match.group() in {"gradlew", "offline_gradlew"} and re.search(r"(?:^|\|\||\))\s*$", prefix):
        return True  # Both shell functions are checked below.
    if match.group() != "gradlew" or not prefix.endswith("./"):
        return False
    driver = _DRIVER.search(prefix[:-2])
    if not driver:
        return False
    tail = re.split(r"\s+#|;|&&|\|\|", command[match.end():], maxsplit=1)[0]
    args = [word.strip("\"')") for word in tail.split()]
    return bool(driver[1] or "--offline" in args or STRICT in args
                or ("--version" in args and set(args) <= {"--version", "--no-daemon"}))


# (File, scope) -> number of launcher references plus required command evidence.
# An empty evidence tuple denotes an inventory or reconstruction, not a launch.
PYTHON = {
    (LANE + "apple_source_validation.py", "run_retained_swift_source"):
        (3, 'command = [str(wrapper), _TASK, "--offline"', "seed_sdk_gradle_dependencies("),
    (BUILD, "_runtime_command"): (1, '"runtime/build-logic", "test", _STRICT,'),
    (BUILD, "diagnose_nested_fixtures"): (1, '"gradle/build-logic", "test", _STRICT,', "_run_with_resolution_retry("),
    (BUILD, "prefetch"): (3, "common = [_STRICT,", "_run_with_resolution_retry("),
    (BUILD, "run"): (1, '"gradle/build-logic", "test", _STRICT,', "_runtime_command(", "_run_with_resolution_retry("),
    (LANE + "gradle_retry.py", "launcher"): (2, 'with_name("gradlew.bat")'),
    (LANE + "gradle_retry.py", "run"): (1, "mirror(", "offline_command("),
    (LANE + "installed-consumer/dependencies.py", "prepare_dependencies"):
        (4, '"resolveInstalledConsumerDependencies", "--dependency-verification=strict"', "run_strict_online_seed("),
    (LANE + "installed-consumer/dependencies.py", "prepare_dependencies.unchanged"): (1,),
    (LANE + "runtime_reviewed_validation.py", "<module>"): (1,),
    (PRODUCT, "_runtime_worker_command"):
        (3, '*(["--dependency-verification=strict"] if verified_fetch else ["--offline"])',
         'verified_fetch and build_directory != "runtime"'),
    (PRODUCT, "_runtime_worker_environment"): (3, "seed_sdk_gradle_dependencies("),
    (SEED, "prepare_core_consumer_dependencies"): (1, "seed_sdk_maven_binary_dependencies("),
    ("ci/products/sdk_facade_execution_observation.py", "capture_facade_execution_observation"):
        (3, 'prefix + ["--offline", "--no-daemon", "--version"]'),
    ("ci/products/sdk_facade_execution_observation.py", "verify_facade_execution_observation"): (3,),
    ("ci/products/sdk_facade_source.py", "<module>"): (3,),
    ("ci/products/sdk_facade_validation.py", "verify_facade_consumer_evidence"): (3,),
    ("ci/products/sdk_facade_validation_admission.py", "_context"): (2,),
    ("ci/products/selection.py", "_classify"): (3,),
    ("ci/products/toolchain.py", "observe_producer"): (3, '(str(wrapper_executable), "--version", "--no-daemon")'),
    ("ci/products/tooling_local.py", "verify_local_original"): (1,),
    ("ci/products/tooling_local.py", "produce_local_tooling_attestation"): (1, 'prefix + ["--offline",'),
    ("ci/runner_identity.py", "observe_identity"): (1, '("./gradlew", "--version", "--no-daemon")'),
    ("ci/runtime_phase10_library_caller.py", "verify_imported_original_source"): (7,),
    ("ci/sdk_apple_export.py", "execute"): (1, "*_GRADLE_ARGUMENTS, FRESH_EXPORT_TASK"),
    ("ci/tests/phase9_adapter_validation.py", "execute"): (3, "'--offline'"),
    ("ci/tests/phase9_native_validation.py", "hosted"): (1, "'--offline'"),
    ("ci/tests/phase9_native_validation.py", "hosted_windows"): (2, "'--offline'"),
    ("ci/tests/phase9_sdk_validation.py", "native_execute"): (2, "build_directory='.'", "'--dry-run'"),
    ("ci/tests/sdk_seed_transport.py", "rehearse"): (1, "seed_sdk_gradle_dependencies(", "'--offline'"),
    (ANDROID, "<module>"): (2,),
    (ANDROID, "command"): (1, 'return [str(root / "gradlew"), *TASKS'),
    ("ci/sdk_android_metadata_original.py", "_worker"): (1, "_runtime_worker_command("),
    (LEGACY, "_prepare_installed_dependencies"): (1, "seed_sdk_gradle_dependencies("),
    (LEGACY, "_run_retained_installed_consumer"):
        (1, '"--offline"', "command[:0] =", "gradle_retry.py", "--prefetch-on-refusal"),
    ("ci/sdk_completion.py", "run_local_repository_gradle"): (1, '[str(root / "gradlew"), "--offline",'),
    ("ci/sdk_facade_metadata_original.py", "_worker"): (1, "_runtime_worker_command("),
    ("ci/sdk_ios_original_validation.py", "_worker"): (1, "_runtime_worker_command("),
    ("ci/sdk_maven_original.py", "_worker"): (1, "_runtime_worker_command("),
    ("ci/sdk_workflow.py", "execute_java_parity"):
        (1, '"--offline", "--no-configuration-cache", "--no-build-cache", "--console=plain"]'),
    ("ci/sdk_workflow.py", "execute_parity"): (1, "run_unverified_root_build("),
}

# The worker builders construct commands without a wrapper literal in the caller.
# Only these sites may use the Runtime mode of the command builder, which admits
# --dependency-verification=strict online. The root SDK mode is forced offline.
RUNTIME = {
    (PRODUCT, "execute_runtime_phase"): ("_run_bounded_gradle(", "_with_maven_central_mirror("),
    (PRODUCT, "execute_runtime_aggregate"): ("_run_runtime_control_gradle(",),
    ("ci/runtime_supervisor.py", "execute_supervisor"): ("_run_runtime_control_gradle(",),
    ("ci/tests/phase9_runtime_mutation.py", "hosted_windows_binary"): ("_run_windows_fixture(",),
}

EDGES = {
    **RUNTIME,
    ("ci/tests/phase9_runtime_mutation.py", "_run_windows_fixture"):
        ("retry.STRICT not in command", "_transient_resolution_failure(", "_seed_route(True,", "--dry-run"),
    (PRODUCT, "_with_maven_central_mirror"):
        (STRICT, "maven-central-mirror.init.gradle", 'command[4:5] == ["-jar"]', '*command[:first], "-I"'),
    (BUILD, "_run_with_resolution_retry"): ("_GRADLE_RETRY.run(",),
    (SEED, "seed_sdk_gradle_dependencies"): (STRICT, "_run_online_seed("),
    (SEED, "_run_online_seed"): ("run_strict_online_seed(",),
    (SEED, "seed_sdk_maven_binary_dependencies"): (STRICT, "run_strict_online_seed("),
    (SEED, "seed_sdk_ios_native_distribution"): (STRICT, "run_strict_online_seed("),
    (SEED, "run_strict_online_seed"): ("_seed_route(", "_seed_refused_fetch("),
    (SEED, "run_unverified_root_build"): ("retry.run(", "prefetch=prefetch", "root-dependency-prefetch.sh"),
    (PRODUCT, "_run_runtime_control_gradle"): ("retry.STRICT not in command", "retry.run(",
                                              "mirror=_with_maven_central_mirror"),
    (ANDROID, "produce"): ("run_unverified_root_build(",),
    (ANDROID, "source_checks"): ('subprocess.run(["bash", ".github/actions/run-ci-lane/strict-root-build.sh"',),
}


def python_sites(relative, text):
    """Return launcher counts, Runtime calls, and source for each reviewed scope."""
    counts, runtime, functions = collections.Counter(), collections.Counter(), {}
    tree = ast.parse(text)
    lines = text.splitlines()

    def visit(node, name):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # docstring
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = name + "." + node.name if name else node.name
            functions[relative, name] = "\n".join(lines[node.lineno-1:node.end_lineno])
        key = (relative, name or "<module>")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            hits = _WRAPPER.findall(node.value)
            if hits:
                counts[key] += len(hits)
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value in {"gradle", "gradle.bat"}:
                if key != ("ci/runner_identity.py", "<module>"):  # TOOLCHAIN_KEYS
                    counts[key] += 1
            if isinstance(first, ast.Call) and getattr(first.func, "id", "") == "str" and first.args:
                first = first.args[0]
            if isinstance(first, ast.Name) and first.id in {"gradle", "gradlew", "wrapper", "wrapper_executable"}:
                counts[key] += 1
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "_runtime_worker_command":
            if not any(k.arg == "build_directory" and isinstance(k.value, ast.Constant) and k.value.value == "."
                       for k in node.keywords):
                runtime[key] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, name)

    visit(tree, "")
    return +counts, runtime, functions


def violations(relative, text):
    counts, runtime, functions = python_sites(relative, text)
    expected = {key: site[0] for key, site in PYTHON.items() if key[0] == relative}
    if dict(counts) != expected:
        before = collections.Counter(expected)
        yield f"{relative} launcher changes: added {counts - before}, removed {before - counts}"
    if dict(runtime) != {key: 1 for key in RUNTIME if key[0] == relative}:
        yield f"{relative} unreviewed Runtime command builder: {runtime}"
    for table in (PYTHON, EDGES):
        for key, evidence in table.items():
            if key[0] != relative or key[1] == "<module>":
                continue
            body = functions.get(key, "")
            for marker in evidence[1:] if table is PYTHON else evidence:
                if marker not in body:
                    yield f"{key} lost {marker}"
            if key in RUNTIME or key[0] == BUILD:
                if re.search(r"\bsubprocess\.(?:Popen|run|call|check_call|check_output)\(", body):
                    yield f"{key} bypassed its Gradle launcher"


class GradleFetchGuardTest(unittest.TestCase):
    maxDiff = None

    def test_every_shell_and_workflow_gradle_command_uses_the_reviewed_driver(self):
        rejected = []
        paths = set(tracked("*.sh", "*.bash", "*.zsh", "*.yml", "*.yaml", "*.ps1", "*.cmd", "*.bat"))
        for path in tracked(".github", "ci"):
            if Path(path).suffix in {"", ".js", ".ts", ".mjs", ".java", ".gradle", ".kt", ".kts", ".groovy", ".rb"}:
                paths.add(path)
        for relative in sorted(paths):
            for line, command in shell_commands((ROOT / relative).read_text()):
                if not shell_guarded(relative, command):
                    rejected.append(f"{relative}:{line}: {command}")
        self.assertEqual([], rejected)

    def test_run_lane_wrappers_keep_their_fetch_mode(self):
        text = (ROOT / RUN_LANE).read_text()
        self.assertIn('gradlew() { python3 -B "$PWD/.github/actions/run-ci-lane/gradle_retry.py" '
                      '--prefetch-on-refusal ./gradlew "$@"; }', text)
        self.assertRegex(text.replace("\\\n", ""), r'offline_gradlew\(\) \{\s+python3 -B "\$PWD/\.github/actions/run-ci-lane/'
                               r'gradle_retry\.py" ./gradlew --offline\s+--init-script ')
        self.assertRegex((ROOT / "ci/sdk_apple_export.py").read_text(), r'_GRADLE_ARGUMENTS = \(\s+"--offline",')
        self.assertIn(f'STRICT = "{STRICT}"', (ROOT / LANE / "gradle_retry.py").read_text())
        self.assertIn("_STRICT = _GRADLE_RETRY.STRICT", (ROOT / BUILD).read_text())
        self.assertRegex((ROOT / "gradle/wrapper/gradle-wrapper.properties").read_text(),
                         r"(?m)^distributionSha256Sum=[0-9a-f]{64}$")

    def test_every_python_launcher_and_delegation_is_reviewed(self):
        paths = tracked("*.py")
        self.assertFalse(({path for path, _ in PYTHON} | {path for path, _ in EDGES}) - set(paths))
        rejected = []
        for path in paths:
            text = (ROOT / path).read_text()
            if "gradle" in text.lower() or "wrapper" in text or "_runtime_worker_command" in text or any(
                    key[0] == path for key in EDGES):
                rejected.extend(violations(path, text))
        self.assertEqual([], rejected)

    def test_rejects_unprotected_invocations_in_new_and_existing_files(self):
        driver = "python3 -B " + LANE + "gradle_retry.py "
        guarded = driver + "--prefetch-on-refusal ./gradlew help"
        path = ".github/workflows/new.yml"
        self.assertTrue(shell_guarded(path, guarded))
        for bad in ("./gradlew test", "gradle help", "sh gradlew test", "gradlew.bat test", driver + "./gradlew test",
                    guarded + " && ./gradlew test", "./gradlew " + STRICT + " help", driver + "./gradlew help # --offline"):
            with self.subTest(command=bad):
                self.assertFalse(shell_guarded(path, bad))
        for direct in ("gradle", '"gradle" help', "subprocess.run(['gradle', 'help'])", guarded + ' && "gradle" test'):
            with self.subTest(direct=direct):
                [(line, command)] = shell_commands(direct)
                self.assertFalse(shell_guarded(path, command))
        self.assertEqual([], list(shell_commands('if [ -L gradle ]; then exit 1; fi')))
        [(line, command)] = shell_commands('if [ -L gradle ]; then gradle build; fi')
        self.assertFalse(shell_guarded(path, command))
        self.assertFalse(shell_guarded(RUN_LANE, "bash gradlew test"))
        self.assertTrue(list(violations("ci/new.py", "import subprocess\nsubprocess.run(['./gradlew', 'help'])")))
        self.assertTrue(list(violations("ci/new.py", "command = _runtime_worker_command(w, p, env)")))
        self.assertTrue(list(violations("ci/new.py", "subprocess.run(['gradle', 'help'])")))
        self.assertTrue(list(violations("ci/new.py", "subprocess.run([str(wrapper), 'help'])")))
        path = "ci/runner_identity.py"
        text = (ROOT / path).read_text()
        self.assertFalse(list(violations(path, text)))
        extra = "    execute(('./gradlew', 'help'), root)\n    gradle_output ="
        self.assertTrue(list(violations(path, text.replace("    gradle_output =", extra))))
        for path, launcher in (("ci/runtime_supervisor.py", "_run_runtime_control_gradle("),
                               ("ci/tests/phase9_runtime_mutation.py", "_run_windows_fixture("),
                               (ANDROID, "run_unverified_root_build("), (BUILD, "_GRADLE_RETRY.run(")):
            with self.subTest(path=path):
                text = (ROOT / path).read_text()
                self.assertFalse(list(violations(path, text)))
                self.assertTrue(list(violations(path, "subprocess.run(".join(text.rsplit(launcher, 1)))))


if __name__ == "__main__":
    unittest.main()
