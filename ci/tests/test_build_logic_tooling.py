"""Runner/lifetime fixtures only; no Gradle, toolkit execution or product admission."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ci.products import tooling
from ci.products.inventory import canonical_json_bytes
from ci.products.registry import PHASE_INSTANCE_IDS
from ci.products.selection import phase_inventory_paths


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/actions/run-ci-lane/build-logic-tests.py"
spec = importlib.util.spec_from_file_location("build_logic_tests", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def _suite_init(root, suite):
    return runner._suite_build_init(runner._suite_build_directory(root, suite), runner._suite_test_kit_directory(root, suite))


def _read_through_mirror(test, command):
    """9.5.8: a strict suite reads Maven Central through its mirror from the first attempt."""
    test.assertEqual("-I", command[1])
    test.assertTrue(command[2].endswith("maven-central-mirror.init.gradle"))
    return [command[0], *command[3:]]


class BuildLogicToolingTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="build-logic-tooling-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        pins = self.root / runner._BUILD_LOGIC_PINS
        pins.parent.mkdir(parents=True)
        pins.write_bytes(b"<verification-metadata/>")
        evidence = self.root / "evidence"
        evidence.mkdir()
        (evidence / "original.jar").write_bytes(b"synthetic original; never executed")
        public_key = self.root / "public.pub"
        public_key.write_bytes(b"synthetic key; signature boundary mocked")
        self.policy = {"evidence": str(evidence), "publicKey": str(public_key),
            "javaExecutable": str(self.root / "jdk/bin/java"), "requiredTrustDomain": "release",
            "keyring": str(self.root / "keyring.json"), "keysDirectory": str(self.root / "keys")}
        self.policy_path = self.root / "policy.json"
        self.policy_path.write_bytes(canonical_json_bytes(self.policy))
        self.options = dict(repository_root=self.root, tooling_policy=self.policy_path,
                            policy_revision="a" * 40)
        self.addCleanup(patch.stopall)
        self.gradle_home = self.root / "gradle-home"
        patch.dict("os.environ", {"GITHUB_ACTIONS": "false", "GRADLE_USER_HOME": str(self.gradle_home)}).start()

    def test_new_runner_and_test_have_no_product_input_owners(self):
        paths = (SCRIPT.relative_to(ROOT).as_posix(), Path(__file__).relative_to(ROOT).as_posix())
        for instance in PHASE_INSTANCE_IDS:
            self.assertEqual((), phase_inventory_paths(paths, instance))

    def test_fixed_command_uses_private_jar_last_for_whole_subprocess_and_preserves_exit(self):
        observed = {}

        def execute(command, cwd):
            jar = Path(next(value.split("=", 1)[1] for value in command
                            if value.startswith("-DcodexAgent.verifiedTestTooling=")))
            init, events, build = [Path(command[i + 1]) for i, value in enumerate(command) if value == "--init-script"]
            cache = command[command.index("--project-cache-dir") + 1]
            self.assertEqual(str(runner._suite_project_cache_directory(self.root, "gradle/build-logic")), cache)
            observed.update(jar=jar, init=init, events=events, build=build)
            self.assertEqual(runner._TEST_EVENTS_INIT, events.read_text())
            self.assertEqual(_suite_init(self.root, "gradle/build-logic"), build.read_text())
            self.assertEqual(b"synthetic original; never executed", jar.read_bytes())
            self.assertNotEqual(jar, Path(self.policy["evidence"]) / "original.jar")
            self.assertEqual(runner._INIT, init.read_text())
            self.assertIn("test.classpath = test.classpath + project.files(jar)", init.read_text())
            self.assertIn("test.systemProperty('codexAgent.releaseToolingJar', jar)", init.read_text())
            self.assertNotIn("maxHeapSize", init.read_text())
            self.assertIn("test.maxParallelForks = Math.min(test.maxParallelForks, 2)", init.read_text())
            command = _read_through_mirror(self, command)
            self.assertEqual([str(self.root / "gradlew"), "-p", "gradle/build-logic", "test", "--dependency-verification=strict",
                "-Pkotlin.daemon.jvmargs=-Xmx2g",
                "-Dorg.gradle.jvmargs=-Xmx768m -XX:MaxMetaspaceSize=512m -Dfile.encoding=UTF-8",
                "--max-workers=2", "--configuration-cache",
                "--configuration-cache-problems=fail", "--no-build-cache", "-x", "releaseToolingJar",
                "--init-script", str(init), "--init-script", str(events), "--init-script", str(build),
                "--project-cache-dir", cache, f"-DcodexAgent.verifiedTestTooling={jar}",
                "--tests", "SdkVerificationTaskGraphTest"], command)
            self.assertEqual(self.root, cwd)
            return 7, ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar") as signature, \
                patch.object(tooling, "_verify_tooling_policy") as policy, \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(7, runner.run(**self.options, tests=["SdkVerificationTaskGraphTest"]))
        self.assertEqual((self.root, observed["jar"].parents[1] / "pinned.pub", "release",
                          Path(self.policy["keyring"]), Path(self.policy["keysDirectory"]), None),
                         signature.call_args.args[1:])
        self.assertEqual((observed["jar"], observed["jar"].parent, self.root, "a" * 40), policy.call_args.args)
        self.assertEqual({"use": "full"}, policy.call_args.kwargs)
        self.assertFalse(observed["jar"].exists())
        self.assertFalse(observed["init"].exists())
        self.assertFalse(observed["events"].exists())
        self.assertFalse(observed["build"].exists())

    def test_a_full_run_also_tests_runtime_build_logic_without_the_jar(self):
        commands = []

        inits = []

        def execute(command, cwd):
            commands.append(command)
            self.assertEqual(self.root, cwd)
            inits.append([Path(command[i + 1]).read_text() for i, value in enumerate(command) if value == "--init-script"])
            return {1: 0, 2: 5}[len(commands)], ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(5, runner.run(**self.options))
        self.assertEqual(2, len(commands))
        commands = [_read_through_mirror(self, command) for command in commands]
        self.assertEqual(["-p", "gradle/build-logic", "test"], commands[0][1:4])
        self.assertNotIn("--tests", commands[0])
        self.assertEqual([str(self.root / "gradlew"), "-p", "runtime/build-logic", "test",
                          "--dependency-verification=strict", "-Pkotlin.daemon.jvmargs=-Xmx2g", runner._GRADLE_JVM_ARGS, runner._MAX_WORKERS,
                          "--no-build-cache", "--init-script"], commands[1][:-7])
        self.assertEqual(["--init-script", "--init-script", "--project-cache-dir",
                          str(runner._suite_project_cache_directory(self.root, "runtime/build-logic"))],
                         [commands[1][-6], commands[1][-4], *commands[1][-2:]])
        self.assertFalse(any("verifiedTestTooling" in value for value in commands[1]))
        # The Runtime suite gets the test-event, one-case exclusion and private build directory init scripts: no
        # tooling jar. The Contract suite excludes nothing.
        build = {suite: _suite_init(self.root, suite) for suite in runner._SUITES}
        self.assertEqual([runner._INIT, runner._TEST_EVENTS_INIT, build["gradle/build-logic"]], inits[0])
        self.assertEqual([runner._TEST_EVENTS_INIT, runner._RUNTIME_SUITE_INIT, build["runtime/build-logic"]], inits[1])
        self.assertNotEqual(build["gradle/build-logic"], build["runtime/build-logic"])

    def test_the_hosted_runtime_suite_excludes_exactly_one_existing_case(self):
        self.assertEqual(1, runner._RUNTIME_SUITE_INIT.count("excludeTestsMatching("))
        owner, case = runner._RUNTIME_SUITE_EXCLUDED_TEST
        self.assertIn(f"excludeTestsMatching('{owner}.{case}')", runner._RUNTIME_SUITE_INIT)
        self.assertNotIn("*", owner + case)
        # A renamed case would be excluded by nothing and then fail hosted for its missing input: name it here.
        root = Path(__file__).resolve().parents[2]
        source = (root / f"runtime/build-logic/src/test/kotlin/{owner}.kt").read_text(encoding="utf-8")
        self.assertEqual(1, source.count(f"fun `{case}`()"))
        # The exclusion stays out of the Runtime build logic, whose bytes key every Runtime product.
        self.assertNotIn("excludeTestsMatching", (root / "runtime/build-logic/build.gradle.kts").read_text(encoding="utf-8"))

    def test_the_first_failing_exit_is_preserved_and_both_suites_still_run(self):
        commands = []

        def execute(command, cwd):
            commands.append(command)
            return 7 if len(commands) == 1 else 0, ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(7, runner.run(**self.options))
        self.assertEqual(2, len(commands))

    def test_actions_runs_are_wrapped_in_the_memory_monitor_and_local_runs_are_not(self):
        entered = []

        class Monitor:
            def __enter__(self):
                entered.append("enter")

            def __exit__(self, *exc):
                entered.append("exit")
                return False

        def execute(command, cwd):
            entered.append("gradle")
            return 0, ""

        class Watchdog:
            def __enter__(self):
                entered.append("watch")

            def __exit__(self, *exc):
                entered.append("unwatch")
                return False

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_MemoryMonitor", Monitor), \
                patch.object(runner, "_StallWatchdog", Watchdog), \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(0, runner.run(**self.options))
            self.assertEqual(["gradle", "gradle"], entered)
            entered.clear()
            with patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}):
                self.assertEqual(0, runner.run(**self.options))
            # One monitor and one stall watchdog span both suites (Contract and Runtime build logic).
            self.assertEqual(["enter", "watch", "gradle", "gradle", "unwatch", "exit"], entered)

    def test_memory_monitor_samples_memory_processes_and_only_new_oom_lines(self):
        outputs = {
            "free": "              total        used\nMem:          15995        9000\nSwap:          4095           0\n",
            "ps": "".join(f"{pid} {pid * 10} 5 java -Xmx{pid}m\n" for pid in range(1, 20)),
            "sudo": "[Sat] Out of memory: Killed process 42 (java)\n[Sat] eth0: link up\n",
        }
        with patch.object(runner, "_capture", side_effect=lambda argv, timeout=20: outputs[argv[0]]):
            emitted = []
            monitor = runner._MemoryMonitor(interval=3600, emit=emitted.append)
            with monitor:
                pass
        self.assertEqual(2, len(emitted))
        first, last = (text.splitlines() for text in emitted)
        self.assertTrue(all(line.startswith("[memory-monitor] ") for line in first + last))
        self.assertIn("[memory-monitor] Mem:          15995        9000", first)
        self.assertEqual(9, sum(" java -Xmx" in line for line in first))
        self.assertIn("[memory-monitor] [Sat] Out of memory: Killed process 42 (java)", first)
        self.assertNotIn("link up", emitted[0])
        self.assertIn("[memory-monitor] kernel OOM lines: 1 new", first)
        self.assertIn("[memory-monitor] kernel OOM lines: none new", last)

    def test_memory_monitor_failures_never_escape(self):
        emitted = []
        with patch.object(runner, "_capture", side_effect=RuntimeError("boom")):
            with runner._MemoryMonitor(interval=3600, emit=emitted.append):
                pass
        self.assertEqual(2, len(emitted))
        self.assertTrue(all("sample failed" in text for text in emitted))

    def test_capture_reports_missing_commands_instead_of_raising(self):
        self.assertIn("unavailable", runner._capture(["/nonexistent/codex-agent-memory-probe"]))

    def test_real_capture_exit_rejects_mutation_even_after_failed_gradle(self):
        def execute(command, cwd):
            for value in command:
                if value.startswith("-DcodexAgent.verifiedTestTooling="):
                    Path(value.split("=", 1)[1]).write_bytes(b"mutated private executable")
            return 7, ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_run_once", side_effect=execute), \
                self.assertRaisesRegex(ValueError, "changed during use"):
            runner.run(**self.options)

    def test_launch_failure_still_exits_capture_before_reraising(self):
        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(tooling, "regular_file_inventory", wraps=tooling.regular_file_inventory) as inventory, \
                patch.object(runner, "_run_once", side_effect=OSError("launch failed")), \
                self.assertRaisesRegex(OSError, "launch failed"):
            runner.run(**self.options)
        self.assertEqual(4, inventory.call_count)

    def test_policy_and_selector_rejections_happen_before_capture(self):
        with patch.object(runner, "verified_tooling_capture") as capture:
            for change in ({"policy_revision": "HEAD"}, {"tests": ["--init-script=evil"]},
                           {"tests": ["SomeTest.method"] + ["*"]}, {"tests": ["build test"]}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    runner.run(**{**self.options, **change})
            with patch.dict("os.environ", {"GITHUB_ACTIONS": "true"}), self.assertRaisesRegex(ValueError, "local-only"):
                runner.run(**self.options, tests=["SomeTest"])
            for policy in ({**self.policy, "requiredTrustDomain": "development"},
                           {**self.policy, "keyring": None}, {**self.policy, "evidence": "relative"},
                           {key: value for key, value in self.policy.items() if key != "javaExecutable"},
                           {**self.policy, "extra": "unexpected"}):
                self.policy_path.write_bytes(canonical_json_bytes(policy))
                with self.subTest(policy=policy), self.assertRaises(ValueError):
                    runner.run(**self.options)
            capture.assert_not_called()

    def test_cli_rejects_arbitrary_task_passthrough(self):
        with patch.object(runner, "run") as execute, self.assertRaises(SystemExit):
            runner.main(["--repository-root", str(self.root), "--tooling-policy", str(self.policy_path),
                         "--policy-revision", "a" * 40, "releaseToolingJar"])
        execute.assert_not_called()

    S44_REFUSAL = (
        "> Task :compileTestKotlin FAILED\nFAILURE: Build failed with an exception.\n"
        "> Could not resolve all files for configuration ':testCompileClasspath'.\n"
        "   > Could not resolve org.jetbrains.kotlin:kotlin-test-junit:2.4.0.\n"
        "      > Could not GET 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-test-junit/2.4.0/"
        "kotlin-test-junit-2.4.0.pom'. Received status code 429 from server: Too Many Requests\n")

    def test_only_a_refused_dependency_fetch_is_transient(self):
        self.assertTrue(runner._transient_resolution_failure(self.S44_REFUSAL))
        self.assertTrue(runner._transient_resolution_failure(
            self.S44_REFUSAL.replace("status code 429 from server: Too Many Requests", "status code 503 from server")))
        timed_out = ("FAILURE: Build failed with an exception.\n> Could not resolve all files for configuration "
                     "':testCompileClasspath'.\n   > Could not GET 'https://repo.maven.apache.org/x.pom'.\n"
                     "      > Read timed out\n")
        self.assertTrue(runner._transient_resolution_failure(timed_out))
        for text in (
                self.S44_REFUSAL.replace("429 from server: Too Many Requests", "404 from server: Not Found"),
                self.S44_REFUSAL.replace("https://", "http://"),
                self.S44_REFUSAL + "Dependency verification failed for configuration ':testCompileClasspath'\n",
                self.S44_REFUSAL + "There were failing tests. See the report.\n",
                self.S44_REFUSAL + "12 tests completed, 1 failed\n",
                self.S44_REFUSAL.replace("FAILURE: Build failed with an exception.\n", ""),
                "FAILURE: Build failed with an exception.\n> Task :test FAILED\nRead timed out\n"):
            with self.subTest(text=text[-60:]):
                self.assertFalse(runner._transient_resolution_failure(text))

    def test_a_refused_fetch_is_retried_with_backoff_and_anything_else_is_not(self):
        sleeps = []
        with patch.object(runner, "_run_once", side_effect=[(1, self.S44_REFUSAL), (1, self.S44_REFUSAL), (0, "")]) as once:
            self.assertEqual(0, runner._run_with_resolution_retry(["gradlew"], self.root, sleep=sleeps.append,
                                                                   clock=lambda: 0))
        self.assertEqual(3, once.call_count)
        self.assertEqual([30, 90], sleeps)
        for answers in ([(5, "FAILURE: Build failed with an exception.\n12 tests completed, 1 failed\n")], [(0, "")]):
            sleeps = []
            with self.subTest(answers=answers), patch.object(runner, "_run_once", side_effect=answers) as once:
                self.assertEqual(answers[0][0], runner._run_with_resolution_retry(
                    ["gradlew"], self.root, sleep=sleeps.append, clock=lambda: 0))
            self.assertEqual((1, []), (once.call_count, sleeps))

    def test_resolution_retries_are_bounded_and_fit_the_step_budget(self):
        sleeps = []
        with patch.object(runner, "_run_once", return_value=(1, self.S44_REFUSAL)) as once:
            self.assertEqual(1, runner._run_with_resolution_retry(["gradlew"], self.root, sleep=sleeps.append,
                                                                   clock=lambda: 0))
        self.assertEqual(len(runner._RESOLUTION_DELAYS_SECONDS) + 1, once.call_count)
        self.assertEqual(list(runner._RESOLUTION_DELAYS_SECONDS), sleeps)
        # Retries start only while a healthy 12-minute run still fits the 25-minute step timeout.
        self.assertLessEqual(runner._RESOLUTION_RETRY_DEADLINE_SECONDS + 12 * 60, 25 * 60)
        times = iter([0, 9 * 60 + 45])
        sleeps = []
        with patch.object(runner, "_run_once", return_value=(1, self.S44_REFUSAL)) as once:
            self.assertEqual(1, runner._run_with_resolution_retry(["gradlew"], self.root, sleep=sleeps.append,
                                                                   clock=lambda: next(times)))
        self.assertEqual((1, []), (once.call_count, sleeps))

    def test_prefetch_resolves_both_suites_without_tests_or_the_tooling_jar(self):
        (self.root / "gradlew").write_text("synthetic")
        with patch.object(runner, "_run_with_resolution_retry", return_value=0) as retry, \
                patch.object(runner, "verified_tooling_capture") as capture:
            self.assertEqual(0, runner.prefetch(repository_root=self.root))
        capture.assert_not_called()
        commands = [call.args[0] for call in retry.call_args_list]
        self.assertEqual([["-p", "gradle/build-logic", "testClasses", "-x", "releaseToolingJar"],
                          ["-p", "runtime/build-logic", "testClasses"]],
                         [command[1:6 if "-x" in command else 4] for command in commands])
        for command, call in zip(commands, retry.call_args_list):
            self.assertEqual(str(self.root / "gradlew"), command[0])
            for flag in ("--dependency-verification=strict", "--no-daemon", "--no-configuration-cache",
                         "--no-build-cache", "--init-script"):
                self.assertIn(flag, command)
            for forbidden in ("test", "--offline", "--tests") + tuple(a for a in command if a.startswith("-DcodexAgent")):
                self.assertNotIn(forbidden, command)
            self.assertEqual(runner._PREFETCH_DELAYS_SECONDS, call.kwargs["delays"])
            self.assertLessEqual(call.kwargs["deadline"], runner._PREFETCH_RETRY_DEADLINE_SECONDS)
            self.assertGreater(call.kwargs["deadline"], runner._PREFETCH_RETRY_DEADLINE_SECONDS - 60)
        self.assertIn("it.name in ['runtimeClasspath', 'testRuntimeClasspath']", runner._PREFETCH_INIT)
        self.assertIn("lenient(false)", runner._PREFETCH_INIT)

    def test_a_strict_suite_reads_the_mirror_first_and_central_after_the_mirror_refuses(self):
        seen = []
        mirror_refusal = self.S44_REFUSAL.replace("repo.maven.apache.org", "maven-central.storage-download.googleapis.com")
        self.assertNotEqual(self.S44_REFUSAL, mirror_refusal)

        def answer(command, cwd):
            seen.append(command)
            return (1, mirror_refusal) if len(seen) == 1 else (0, "BUILD SUCCESSFUL")
        with patch.object(runner, "_run_once", side_effect=answer):
            self.assertEqual(0, runner._run_with_resolution_retry(
                ["gradlew", "--dependency-verification=strict", "test"], self.root, sleep=lambda _: None,
                clock=lambda: 0))
        self.assertEqual(["gradlew", "--dependency-verification=strict", "test"], _read_through_mirror(self, seen[0]))
        self.assertEqual(["gradlew", "--dependency-verification=strict", "test"], seen[1])

    def test_both_build_logic_suites_pin_every_dependency(self):
        repository = Path(__file__).resolve().parents[2]
        for path in (runner._BUILD_LOGIC_PINS, "runtime/build-logic/gradle/verification-metadata.xml"):
            text = (repository / path).read_text()
            self.assertIn("<verify-metadata>true</verify-metadata>", text)
            self.assertIn('name="kotlin-test-junit" version="2.4.0"', text)
        # Composite and tooling builds of gradle/build-logic never see the suite pins.
        self.assertFalse((repository / runner._BUILD_LOGIC_VERIFICATION).exists())

    def test_build_logic_pins_exist_only_during_a_suite_run(self):
        target = self.root / runner._BUILD_LOGIC_VERIFICATION
        with runner._build_logic_verification(self.root):
            self.assertEqual(b"<verification-metadata/>", target.read_bytes())
        self.assertFalse(target.parent.exists())
        with self.assertRaises(RuntimeError), runner._build_logic_verification(self.root):
            raise RuntimeError("suite interrupted")
        self.assertFalse(target.parent.exists())
        target.parent.mkdir()
        target.write_bytes(b"foreign")
        with self.assertRaisesRegex(ValueError, "must not exist"), runner._build_logic_verification(self.root):
            pass
        self.assertEqual(b"foreign", target.read_bytes())

    def test_offline_fixtures_see_mirror_cache_entries_only_during_a_suite_run(self):
        # S72: entries a mirrored fetch stored are keyed to the mirror; offline fixtures declare Central.
        view = self.gradle_home / "init.d" / runner._OFFLINE_MIRROR_VIEW_NAME
        seen = []

        def execute(command, cwd):
            seen.append(view.read_text())
            return 0, ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(0, runner.run(**self.options))
        self.assertEqual([runner._OFFLINE_MIRROR_VIEW] * 2, seen)
        self.assertFalse(view.parent.exists())
        text = runner._OFFLINE_MIRROR_VIEW
        # S90 Linux proof: one view for the suite and the Contract lane. It reads the mirror in Maven Central's place
        # (Gradle takes a component's files only from the repository whose metadata it used) and Central after it.
        lane = ROOT / ".github/actions/run-ci-lane/maven-central-mirror-offline.init.gradle"
        self.assertEqual(lane.read_text(encoding="utf-8"), text)
        code = [line for line in text.split("\n") if line and not line.startswith("//")]
        self.assertEqual(["if (!gradle.startParameter.offline) {", "    return", "}"], code[:3])
        self.assertIn("            repository.url = mirror\n", text)
        self.assertLess(text.index("repository.url = mirror"), text.index("url = new URI(central + '/')"))
        self.assertNotIn("url = mirror }", text)
        self.assertIn("def central = 'https://repo.maven.apache.org/maven2'", text)
        self.assertIn(f"new URI('https://{runner._GRADLE_RETRY.MIRROR_HOST}/maven2/')", text)
        for handler in ("settings.buildscript", "settings.pluginManagement", "settings.dependencyResolutionManagement",
                        "project.buildscript", "project"):
            self.assertIn(f"view({handler}.repositories)", text)

    def test_the_offline_mirror_view_never_replaces_a_foreign_script_and_is_removed_on_failure(self):
        directory = self.gradle_home / "init.d"
        directory.mkdir(parents=True)
        (directory / "gradle-actions.init.gradle").write_text("// foreign")
        with self.assertRaises(RuntimeError), runner._offline_mirror_view():
            raise RuntimeError("suite interrupted")
        self.assertEqual(["gradle-actions.init.gradle"], sorted(p.name for p in directory.iterdir()))
        (directory / runner._OFFLINE_MIRROR_VIEW_NAME).write_text("// stale")
        with self.assertRaisesRegex(ValueError, "must not exist"), runner._offline_mirror_view():
            pass
        self.assertEqual("// stale", (directory / runner._OFFLINE_MIRROR_VIEW_NAME).read_text())

    def _guards(self):
        name = runner._NESTED_OFFLINE_GUARD_NAME
        return [self.gradle_home / "init.d" / name] + [
            runner._suite_test_kit_directory(self.root, suite) / "init.d" / name for suite in runner._SUITES]

    def test_online_nested_builds_fail_in_every_gradle_home_they_can_get_only_during_a_suite_run(self):
        # S90: nested builds that reached Maven Central failed only when Central refused them. During a suite run,
        # both Gradle user homes a nested build can get (the suite's, and each suite's TestKit directory that the
        # test JVMs get) fail a marked online build, so such a build fails on every run.
        guards = self._guards()
        seen = []

        def execute(command, cwd):
            seen.append([guard.read_text() if guard.is_file() else None for guard in guards])
            return 0, ""

        with patch.object(tooling, "_verify_capture", side_effect=lambda root, *args: root / "original.jar"), \
                patch.object(tooling, "_verify_tooling_policy"), \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(0, runner.run(**self.options))
        self.assertEqual([[runner._NESTED_OFFLINE_GUARD] * 3] * 2, seen)
        self.assertFalse(any(guard.exists() for guard in guards))
        self.assertFalse(any(guard.parent.exists() for guard in guards))
        for suite in runner._SUITES:
            self.assertTrue(runner._suite_test_kit_directory(self.root, suite).is_dir())
        guard = runner._NESTED_OFFLINE_GUARD
        self.assertIn(f"if (System.getenv('{runner._NESTED_BUILD_MARK}') == 'true' && !gradle.startParameter.offline) {{",
                      guard)
        self.assertIn("    throw new GradleException(", guard)
        self.assertEqual(1, guard.count("throw"))
        self.assertNotIn("return", guard)

    def test_the_nested_offline_guard_never_replaces_a_script_and_is_removed_on_failure(self):
        guards = self._guards()
        foreign = guards[0].with_name("gradle-actions.init.gradle")
        foreign.parent.mkdir(parents=True)
        foreign.write_text("// foreign")
        with self.assertRaises(RuntimeError), runner._nested_offline_guard(self.root):
            self.assertTrue(all(guard.is_file() for guard in guards))
            raise RuntimeError("suite interrupted")
        self.assertEqual(["gradle-actions.init.gradle"], sorted(p.name for p in foreign.parent.iterdir()))
        self.assertFalse(any(guard.parent.exists() for guard in guards[1:]))
        for stale in guards:
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_text("// stale")
            with self.assertRaisesRegex(ValueError, "must not exist"), runner._nested_offline_guard(self.root):
                pass
            self.assertEqual("// stale", stale.read_text())
            self.assertEqual([stale], [guard for guard in guards if guard.exists()])
            stale.unlink()

    def test_diagnostics_run_the_nested_fixtures_in_the_suite_context_without_the_tooling_jar(self):
        # S90: the diagnostics dispatch reruns the nested-build fixtures, whose builds run --offline from the suite's
        # caches; outside the suite's context (pins, offline mirror view, isolation, nested guard) it reported that
        # missing context instead of the fixture.
        (self.root / "gradlew").write_text("synthetic")
        view = self.gradle_home / "init.d" / runner._OFFLINE_MIRROR_VIEW_NAME
        pins = self.root / runner._BUILD_LOGIC_VERIFICATION
        seen = []

        def execute(command, cwd):
            command = _read_through_mirror(self, command)
            isolation = [Path(command[i + 1]).read_text(encoding="utf-8") for i, argument in enumerate(command)
                         if argument == "--init-script" and command[i + 1].endswith("-build-directory.init.gradle")]
            seen.append((command, view.read_text() if view.is_file() else None, pins.is_file(),
                         [guard.read_text() if guard.is_file() else None for guard in self._guards()], isolation))
            return 3, ""

        with patch.object(runner, "verified_tooling_capture") as capture, \
                patch.object(runner, "_run_once", side_effect=execute):
            self.assertEqual(3, runner.main(["--diagnose-nested-fixtures", "--repository-root", str(self.root)]))
        capture.assert_not_called()
        self.assertEqual(1, len(seen))
        command, installed_view, installed_pins, guards, isolation = seen[0]
        self.assertEqual([_suite_init(self.root, "gradle/build-logic")], isolation)
        self.assertEqual(str(runner._suite_project_cache_directory(self.root, "gradle/build-logic")),
                         command[command.index("--project-cache-dir") + 1])
        self.assertEqual(runner._OFFLINE_MIRROR_VIEW, installed_view)
        self.assertTrue(installed_pins)
        self.assertEqual([runner._NESTED_OFFLINE_GUARD] * 3, guards)
        self.assertEqual([str(self.root / "gradlew"), "-p", "gradle/build-logic", "test", runner._STRICT], command[:5])
        for flag in ("--configuration-cache", "--configuration-cache-problems=fail", "--no-build-cache", "--info",
                     "--stacktrace", runner._GRADLE_JVM_ARGS, runner._MAX_WORKERS):
            self.assertIn(flag, command)
        self.assertEqual("releaseToolingJar", command[command.index("-x") + 1])
        self.assertEqual(list(runner._DIAGNOSTIC_FIXTURES),
                         [command[i + 1] for i, argument in enumerate(command) if argument == "--tests"])
        self.assertEqual(6, len(runner._DIAGNOSTIC_FIXTURES))
        for fixture in runner._DIAGNOSTIC_FIXTURES:
            self.assertIn("GradleRunner.create",
                          (ROOT / "gradle/build-logic/src/test/kotlin" / f"{fixture}.kt").read_text(encoding="utf-8"))
        self.assertFalse([argument for argument in command if argument.startswith("-DcodexAgent")])
        self.assertNotIn("--offline", command)
        self.assertFalse(view.exists())
        self.assertFalse(pins.exists())
        self.assertFalse(any(guard.exists() for guard in self._guards()))
        for arguments in (["--diagnose-nested-fixtures", "--prefetch-dependencies"],
                          ["--diagnose-nested-fixtures", "--tests", "ContractTaskGraphTest"],
                          ["--diagnose-nested-fixtures", "--policy-revision", "0" * 40]):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit), \
                    patch("sys.stderr"):
                runner.main([*arguments, "--repository-root", str(self.root)])

    def test_prefetch_installs_no_nested_offline_guard(self):
        with patch.object(runner, "_run_with_resolution_retry", return_value=0):
            self.assertEqual(0, runner.prefetch(repository_root=self.root))
        self.assertFalse(any(guard.exists() for guard in self._guards()))

    def test_prefetch_does_not_install_the_offline_mirror_view(self):
        with patch.object(runner, "_run_with_resolution_retry", return_value=0):
            self.assertEqual(0, runner.prefetch(repository_root=self.root))
        self.assertFalse((self.gradle_home / "init.d").exists())

    def test_prefetch_suites_share_one_retry_deadline(self):
        (self.root / "gradlew").write_text("synthetic")
        now = [0.0]

        def first_suite_waits(*args, **kwargs):
            now[0] += 20 * 60
            return 0
        with patch.object(runner, "_run_with_resolution_retry", side_effect=first_suite_waits) as retry:
            self.assertEqual(0, runner.prefetch(repository_root=self.root, clock=lambda: now[0]))
        self.assertEqual([25 * 60, 5 * 60], [call.kwargs["deadline"] for call in retry.call_args_list])

    def test_prefetch_stops_at_the_first_failing_suite(self):
        (self.root / "gradlew").write_text("synthetic")
        with patch.object(runner, "_run_with_resolution_retry", return_value=4) as retry:
            self.assertEqual(4, runner.prefetch(repository_root=self.root))
        self.assertEqual(1, retry.call_count)

    def test_prefetch_retries_refusals_longer_and_both_suites_fit_the_job_budget(self):
        sleeps = []
        with patch.object(runner, "_run_once", return_value=(1, self.S44_REFUSAL)) as once:
            self.assertEqual(1, runner._run_with_resolution_retry(
                ["gradlew"], self.root, sleep=sleeps.append, clock=lambda: 0,
                delays=runner._PREFETCH_DELAYS_SECONDS, deadline=runner._PREFETCH_RETRY_DEADLINE_SECONDS))
        self.assertEqual(list(runner._PREFETCH_DELAYS_SECONDS), sleeps)
        self.assertEqual(len(runner._PREFETCH_DELAYS_SECONDS) + 1, once.call_count)
        self.assertGreater(sum(runner._PREFETCH_DELAYS_SECONDS), sum(runner._RESOLUTION_DELAYS_SECONDS))
        # One deadline shared by both suites, plus setup (5), a healthy test step (12) and compiles, stays under
        # the 55-minute job.
        self.assertLessEqual(runner._PREFETCH_RETRY_DEADLINE_SECONDS + (5 + 12 + 10) * 60, 55 * 60)
        with patch.object(runner, "_run_once", return_value=(1, "FAILURE: Build failed with an exception.\n"
                                                                "e: Unresolved reference: x\n")) as once:
            self.assertEqual(1, runner._run_with_resolution_retry(
                ["gradlew"], self.root, sleep=sleeps.append, clock=lambda: 0,
                delays=runner._PREFETCH_DELAYS_SECONDS, deadline=runner._PREFETCH_RETRY_DEADLINE_SECONDS))
        self.assertEqual(1, once.call_count)

    def test_cli_prefetch_takes_only_the_repository_root(self):
        with patch.object(runner, "prefetch", return_value=0) as execute:
            self.assertEqual(0, runner.main(["--repository-root", str(self.root), "--prefetch-dependencies"]))
        execute.assert_called_once_with(repository_root=self.root)
        for extra in (["--tooling-policy", str(self.policy_path)], ["--policy-revision", "a" * 40],
                      ["--tests", "SomeTest"]):
            with self.subTest(extra=extra), patch.object(runner, "prefetch") as execute, \
                    patch.object(runner, "run") as test_run, self.assertRaises(SystemExit):
                runner.main(["--repository-root", str(self.root), "--prefetch-dependencies", *extra])
            execute.assert_not_called(); test_run.assert_not_called()
        with patch.object(runner, "run") as test_run, self.assertRaises(SystemExit):
            runner.main(["--repository-root", str(self.root)])
        test_run.assert_not_called()

    def test_run_once_streams_output_and_keeps_a_bounded_tail(self):
        import io, sys
        script = "import sys; sys.stdout.write('x' * 10 + chr(10)); sys.stdout.write('tail line' + chr(10)); sys.exit(3)"
        buffer = io.BytesIO()
        class Out:
            pass
        out = Out(); out.buffer = buffer
        with patch.object(runner, "_OUTPUT_TAIL_BYTES", 12), patch.object(runner.sys, "stdout", out):
            code, tail = runner._run_once([sys.executable, "-c", script], self.root)
        self.assertEqual(3, code)
        self.assertEqual("xxxxxxxxxx\ntail line\n".encode(), buffer.getvalue())
        self.assertEqual("\ntail line\n", tail[-11:])
        self.assertLessEqual(len(tail), 12)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# The S85 attempt-3 shape: a test executor waiting on a forked tool JVM that waits on a socket.
PS = """\
  100     1   12:00 90000 S    do_wait /usr/bin/python3 -B build-logic-tests.py
  200   100   11:59 104000 Sl   futex_wait_queue /usr/lib/jvm/bin/java -Dorg.gradle.appname=gradlew -classpath /a/gradle-wrapper.jar org.gradle.wrapper.GradleWrapperMain -p gradle/build-logic test -Dsecret.token=abc
  300     1   11:58 600000 Sl   futex_wait_queue /usr/lib/jvm/bin/java -Xmx768m -cp /a.jar:/b.jar:/c.jar org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.7.1
  400   300   11:00 450000 Sl   futex_wait_queue /usr/lib/jvm/bin/java -cp /w.jar worker.org.gradle.process.internal.worker.GradleWorkerMain 'Gradle Test Executor 1'
  500   400   01:12 159000 Sl   sk_wait_data /usr/lib/jvm/bin/java -jar /tmp/release-tooling.jar self-check
  600     1   30:00 50000 S    ep_poll /usr/sbin/unrelated-daemon
"""
JCMD_L = """\
300 org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.7.1
400 worker.org.gradle.process.internal.worker.GradleWorkerMain 'Gradle Test Executor 1'
500 /tmp/release-tooling.jar self-check
700 jdk.jcmd/sun.tools.jcmd.JCmd -l
800 com.example.UnrelatedDesktopApp
"""
EXECUTOR_DUMP = """\
2026-12-10 01:20:00
Full thread dump OpenJDK 64-Bit Server VM:

"Test worker" #1 prio=5 os_prio=0 cpu=10ms elapsed=700s tid=0x1 nid=0x2 waiting on condition
   java.lang.Thread.State: WAITING
\tat java.lang.ProcessImpl.waitFor(ProcessImpl.java:434)
\tat ReleaseToolingCliFunctionalTest.runTool(ReleaseToolingCliFunctionalTest.kt:381)

"pool-1-thread-1" #20 prio=5 os_prio=0 waiting on condition
   java.lang.Thread.State: WAITING (parking)
\tat jdk.internal.misc.Unsafe.park(Native Method)
\tat java.util.concurrent.ThreadPoolExecutor.getTask(ThreadPoolExecutor.java:1070)

"Reference Handler" #2 daemon prio=10 os_prio=0 runnable
   java.lang.Thread.State: RUNNABLE
\tat java.lang.ref.Reference.waitForReferencePendingList(Native Method)
"""
TOOL_DUMP = """\
"main" #1 prio=5 os_prio=0 runnable
   java.lang.Thread.State: RUNNABLE
\tat sun.nio.ch.NioSocketImpl.read(NioSocketImpl.java:331)
\tat CodexReleaseDownloadKt.downloadHttps(CodexReleaseDownload.kt:20)
"""


class StallWatchdogTest(unittest.TestCase):
    def capture(self, argv, timeout=20):
        self.captured.append(argv)
        if argv[0] == "ps":
            return PS
        if argv == ["jcmd", "-l"]:
            return JCMD_L
        if argv[0] == "ss":
            return ("ESTAB 0 0 10.1.0.4:50112 104.18.1.1:443 users:((\"java\",pid=500,fd=42))\n"
                    "ESTAB 0 0 10.1.0.4:22 10.0.0.1:5000 users:((\"sshd\",pid=600,fd=3))\n")
        if argv[:2] == ["jcmd", "400"]:
            return EXECUTOR_DUMP
        if argv[:2] == ["jcmd", "500"]:
            return TOOL_DUMP
        return "Full thread dump\n"

    def setUp(self):
        self.captured = []
        self.emitted = []
        self.clock = Clock()

    def watchdog(self, **options):
        return runner._StallWatchdog(emit=self.emitted.append, clock=self.clock, poll=3600, **options)

    def test_the_test_event_init_prints_every_start_and_result_with_full_failures(self):
        init = runner._TEST_EVENTS_INIT
        self.assertIn("events 'started', 'passed', 'skipped', 'failed'", init)
        self.assertIn("exceptionFormat 'full'", init)
        self.assertIn("withType(org.gradle.api.tasks.testing.Test).configureEach", init)
        self.assertNotIn("classpath", init)

    def test_running_tests_are_tracked_from_gradle_output(self):
        watch = self.watchdog()
        watch.line(b"ReleaseToolingCliFunctionalTest > packaged release tool runs without Gradle STARTED\n")
        watch.line(b"ProductVersionsTest > reads versions STARTED\n")
        watch.line(b"ProductVersionsTest > reads versions PASSED\n")
        watch.line(b"SdkTest > a test named STARTED in the middle FAILED\n")
        self.assertEqual(["ReleaseToolingCliFunctionalTest > packaged release tool runs without Gradle"],
                         list(watch._running))

    def test_reports_are_due_after_a_silence_repeat_at_most_three_times_and_once_at_the_lead(self):
        watch = self.watchdog(stall=480, repeat=300, reports=3, lead=1260)
        self.assertIsNone(watch.due())
        self.clock.now += 479
        self.assertIsNone(watch.due())
        watch.line(b"output\n")
        self.clock.now += 479
        self.assertIsNone(watch.due())
        self.clock.now += 1
        self.assertEqual("no build output for 480 s", watch.due())
        due = []
        with patch.object(runner, "_capture", side_effect=self.capture), \
                patch.object(runner, "_jcmd", return_value="jcmd"), patch.object(runner.shutil, "which", return_value=None):
            for _ in range(40):
                reason = watch.due()
                if reason:
                    due.append((self.clock.now, reason))
                    watch.report(reason)
                self.clock.now += 60
        # Three silence reports 5 minutes apart; the lead (21 minutes after start) fell within 3 minutes of one.
        self.assertEqual(3, len(due), due)
        self.assertEqual([300.0, 300.0], [b[0] - a[0] for a, b in zip(due, due[1:])])

    def test_the_lead_report_is_made_once_even_while_output_flows(self):
        watch = self.watchdog(stall=480, lead=1260)
        reasons = []
        for _ in range(30):
            watch.line(b"Some > test STARTED\n")
            reason = watch.due()
            if reason:
                reasons.append(reason)
                watch._reported_at = self.clock.now
            self.clock.now += 60
        self.assertEqual(["the suite is still running 1260 s after it started"], reasons)

    def test_a_report_names_the_running_test_the_process_tree_sockets_and_the_waiting_threads(self):
        watch = self.watchdog()
        watch.started(200)
        watch.line(b"ReleaseToolingCliFunctionalTest > packaged release tool runs without Gradle STARTED\n")
        self.clock.now += 500
        with patch.object(runner, "_capture", side_effect=self.capture), \
                patch.object(runner, "_jcmd", return_value="jcmd"), \
                patch.object(runner.shutil, "which", return_value="/usr/bin/ss"):
            watch.report("no build output for 500 s")
        self.assertEqual(1, len(self.emitted))
        lines = self.emitted[0].splitlines()
        self.assertTrue(all(line.startswith("[stall-watchdog] ") for line in lines))
        text = self.emitted[0]
        self.assertIn("no build output for 500 s; tests started without a result:", text)
        self.assertIn("ReleaseToolingCliFunctionalTest > packaged release tool runs without Gradle (running 500 s)", text)
        # The client, the daemon (reparented, found through jcmd) and every descendant; nothing unrelated.
        start = lines.index("[stall-watchdog] process tree (pid ppid elapsed rss-KiB state wait-channel command):")
        tree = []
        for line in lines[start + 1:]:
            if not line.startswith("[stall-watchdog]   | "):
                break
            tree.append(line.removeprefix("[stall-watchdog]   | "))
        self.assertEqual(["200", "300", "400", "500"], [row.split()[0] for row in tree])
        self.assertNotIn("unrelated-daemon", text)
        self.assertIn("sk_wait_data /usr/lib/jvm/bin/java -jar /tmp/release-tooling.jar self-check", text)
        # No -D/-P value or classpath reaches the log.
        self.assertNotIn("abc", text)
        self.assertNotIn("/b.jar", text)
        self.assertIn("-Dsecret.token=…", text)
        self.assertIn("-cp <3 entries>", text)
        self.assertIn("104.18.1.1:443", text)
        self.assertNotIn("sshd", text)
        # The executor's test thread and the tool's socket read; idle pool and JDK threads are left out.
        self.assertIn("ReleaseToolingCliFunctionalTest.runTool", text)
        self.assertIn("CodexReleaseDownloadKt.downloadHttps", text)
        self.assertNotIn("pool-1-thread-1", text)
        self.assertNotIn("Reference Handler", text)
        self.assertNotIn(["jcmd", "700", "Thread.print", "-l"], self.captured)
        # A JVM outside the build's tree that is no Gradle or Kotlin daemon or worker is not the build's.
        self.assertNotIn(["jcmd", "800", "Thread.print", "-l"], self.captured)
        self.assertNotIn("UnrelatedDesktopApp", text)
        self.assertEqual(["jcmd", "300", "Thread.print", "-l"], self.captured[[a[:2] for a in self.captured].index(["jcmd", "300"])])

    def test_report_failures_never_escape_the_watchdog_thread(self):
        watch = self.watchdog()
        with patch.object(watch, "due", side_effect=RuntimeError("boom")):
            watch._stop.set = lambda: None
            stop = []
            watch._stop.wait = lambda interval: bool(stop) or stop.append(1) or False
            watch._loop()
        self.assertEqual(["[stall-watchdog] report failed: RuntimeError('boom')"], self.emitted)

    def test_run_once_feeds_the_watchdog_every_line_and_the_gradle_pid(self):
        import io
        import sys

        class Watch:
            def __init__(self):
                self.pids, self.lines = [], []

            def started(self, pid):
                self.pids.append(pid)

            def line(self, raw):
                self.lines.append(raw)

        watch = Watch()
        stdout = io.TextIOWrapper(io.BytesIO())
        with patch.object(runner, "_WATCHDOG", watch), patch.object(sys, "stdout", stdout):
            code, tail = runner._run_once([sys.executable, "-c", "print('A > b STARTED'); print('A > b PASSED')"],
                                          ROOT)
        self.assertEqual(0, code)
        self.assertEqual(1, len(watch.pids))
        self.assertEqual([b"A > b STARTED\n", b"A > b PASSED\n"], watch.lines)
        self.assertIn("A > b PASSED", tail)

    def test_the_watchdog_is_reachable_only_while_entered(self):
        watch = runner._StallWatchdog(emit=self.emitted.append, poll=3600)
        with watch:
            self.assertIs(watch, runner._WATCHDOG)
        self.assertIsNone(runner._WATCHDOG)
        self.assertEqual([], self.emitted)


class SuiteBuildDirectoryTest(unittest.TestCase):
    def test_each_suite_builds_outside_the_checkout_in_a_stable_directory_of_its_own(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first, second = Path(first), Path(second)
            gradle = runner._suite_build_directory(first, "gradle/build-logic")
            runtime = runner._suite_build_directory(first, "runtime/build-logic")
            caches = [runner._suite_project_cache_directory(first, suite) for suite in runner._SUITES]
            caches += [runner._suite_test_kit_directory(first, suite) for suite in runner._SUITES]
            self.assertEqual(6, len({gradle, runtime, *caches}))
            for cache in caches:
                self.assertFalse(cache.is_relative_to(first))
                self.assertFalse(cache.is_relative_to(gradle) or cache.is_relative_to(runtime))
            self.assertEqual(gradle, runner._suite_build_directory(first, "gradle/build-logic"))
            self.assertNotEqual(gradle, runner._suite_build_directory(second, "gradle/build-logic"))
            for directory in (gradle, runtime):
                self.assertEqual(directory, directory.resolve())  # no symlinked parent (Gradle's stale output check)
                self.assertFalse(directory.is_relative_to(first))
                self.assertFalse(directory.is_relative_to(ROOT))
                self.assertTrue(directory.is_absolute())

    def test_the_init_moves_only_the_root_build_and_keeps_test_results_in_place(self):
        init = runner._suite_build_init(Path("/tmp/it's a \\ dir"), Path("/tmp/kit's \\ dir"))
        self.assertIn("new File('/tmp/it\\'s a \\\\ dir')", init)
        # S90: test JVMs get the suite's own TestKit directory and the mark their nested builds inherit.
        self.assertIn("def suiteTestKit = '/tmp/kit\\'s \\\\ dir'", init)
        self.assertIn("test.systemProperty('org.gradle.testkit.dir', suiteTestKit)", init)
        self.assertIn(f"test.environment('{runner._NESTED_BUILD_MARK}', 'true')", init)
        self.assertIn("if (gradle.parent == null)", init)
        self.assertIn("if (project == project.rootProject)", init)
        self.assertIn("project.layout.buildDirectory.set(suiteBuild)", init)
        self.assertIn("test.reports.junitXml.outputLocation.set(new File(standard, 'test-results/' + test.name))", init)
        self.assertIn("test.reports.html.outputLocation.set(new File(standard, 'reports/tests/' + test.name))", init)
        # The workflow's diagnostics upload still reads the standard JUnit XML location.
        workflow = (ROOT / ".github/workflows/product-validation.yml").read_text()
        self.assertIn("gradle/build-logic/build/test-results/test/TEST-*.xml", workflow)
        self.assertIn("runtime/build-logic/build/test-results/test/TEST-*.xml", workflow)

    def test_the_prefetch_compiles_into_the_directories_the_test_step_reads(self):
        commands = []
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "gradlew").write_text("")

            def answer(command, cwd, **_):
                index = command.index("--init-script", command.index("--init-script") + 1)
                commands.append((command[2], Path(command[index + 1]).read_text(),
                                 command[command.index("--project-cache-dir") + 1]))
                return 0

            with patch.object(runner, "_build_logic_verification"), \
                    patch.object(runner, "_run_with_resolution_retry", side_effect=answer):
                self.assertEqual(0, runner.prefetch(repository_root=root))
            self.assertEqual([(suite, _suite_init(root.resolve(), suite),
                               str(runner._suite_project_cache_directory(root.resolve(), suite)))
                              for suite in ("gradle/build-logic", "runtime/build-logic")], commands)


if __name__ == "__main__":
    unittest.main()
