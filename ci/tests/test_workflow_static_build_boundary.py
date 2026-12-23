"""Structural workflow-lint build-boundary checks; not compiler execution evidence."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from ci.tests.shared_check import expand


ROOT = Path(__file__).resolve().parents[2]


class WorkflowStaticBuildBoundaryTest(unittest.TestCase):
    def test_all_pinned_android_callers_select_supported_packages_explicitly(self):
        callers = []
        for path in (ROOT / ".github").rglob("*.yml"):
            text = path.read_text()
            for match in re.finditer(r"(?m)^([ \t]*)(- )?uses: android-actions/setup-android@[^\n]+\n", text):
                callers.append(path)
                indent = match[1] + ("  " if match[2] else "")
                remaining = text[match.end():]
                if remaining.startswith(indent + "if: "):
                    remaining = remaining.split("\n", 1)[1]
                self.assertTrue(remaining.startswith(
                    indent + "with:\n" + indent + "  packages: platform-tools\n"), path)
        self.assertGreaterEqual(len(callers), 7)

    def test_focused_diagnostics_are_exact_source_and_unprivileged(self):
        caller = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        match = re.search(r"^  build-logic-diagnostics:\n(.*?)(?=^  [a-z0-9-]+:\n)",
                          caller, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        job = match.group(1)
        self.assertIn("inputs.purpose == 'build-logic-diagnostics'", job)
        for binding in ('test "$VALIDATION_COMMIT" = "$GITHUB_SHA"',
                        "git rev-parse 'HEAD^{tree}'", 'persist-credentials: false'):
            self.assertIn(binding, job)
        for forbidden in ("secrets:", "environment:", "id-token:", "ciProductPhase", "verifyRuntime"):
            self.assertNotIn(forbidden, job)
        self.assertIn("if: always()", job)
        self.assertIn("build/test-results/test/*.xml", job)
        # S90: the fixtures run in the hosted suite's context after its two prefetches, never as a bare Gradle test.
        steps = ("run: bash .github/actions/run-ci-lane/root-dependency-prefetch.sh --no-daemon "
                 "-Pkotlin.daemon.jvmargs=-Xmx2g",
                 'run: python3 -B .github/actions/run-ci-lane/build-logic-tests.py --prefetch-dependencies '
                 '--repository-root "$GITHUB_WORKSPACE"',
                 'run: python3 -B .github/actions/run-ci-lane/build-logic-tests.py --diagnose-nested-fixtures '
                 '--repository-root "$GITHUB_WORKSPACE"')
        self.assertEqual([1, 1, 1], [job.count(step) for step in steps])
        self.assertEqual(sorted(job.index(step) for step in steps), [job.index(step) for step in steps])
        self.assertNotIn("./gradlew", job)
        self.assertNotIn("gradle_retry.py", job)
        self.assertIn("inputs.purpose == 'build-logic-diagnostics' && 'Build logic diagnostics / complete'", caller)

    @classmethod
    def setUpClass(cls):
        cls.workflow = expand((ROOT / ".github/workflows/product-validation.yml").read_text(encoding="utf-8"))
        cls.jobs = {}
        for name in ("workflow-lint", "workflow-source-checks", "workflow-build-logic"):
            match = re.search(
                rf"^  {name}:\n(?P<body>.*?)(?=^  [a-z0-9-]+:\n|\Z)",
                cls.workflow, re.MULTILINE | re.DOTALL,
            )
            if match is None:
                raise AssertionError(name + " job is missing")
            cls.jobs[name] = match.group("body")
        cls.job = cls.jobs["workflow-build-logic"]

    def test_settings_boundaries_explain_the_standalone_build(self):
        root = (ROOT / "settings.gradle.kts").read_text(encoding="utf-8")
        runtime = (ROOT / "runtime/settings.gradle.kts").read_text(encoding="utf-8")
        build_logic = (ROOT / "gradle/build-logic/settings.gradle.kts").read_text(encoding="utf-8")
        self.assertNotIn('include(":codex-agent-runtime-desktop")', root)
        self.assertIn('include(":codex-agent-runtime-desktop")', runtime)
        self.assertNotIn('include(":codex-agent-runtime-desktop")', build_logic)
        self.assertIn('rootProject.name = "build-logic"', build_logic)

    def test_workflow_build_logic_runs_only_the_guarded_standalone_build_logic_tests(self):
        normalized = " ".join(self.job.split())
        # S90: the job starts Gradle only through the shared strict root prefetch and the suite runner.
        self.assertEqual(0, self.job.count("./gradlew"))
        self.assertIn("        run: bash .github/actions/run-ci-lane/root-dependency-prefetch.sh --no-daemon -Pkotlin.daemon.jvmargs=-Xmx2g\n", self.job)
        helper = ".github/actions/run-ci-lane/build-logic-tests.py"
        command = (f'python3 -B {helper} --repository-root "$GITHUB_WORKSPACE" '
                   '--tooling-policy "$TEST_TOOLING_POLICY" --policy-revision "$TEST_POLICY_REVISION"')
        self.assertEqual(1, normalized.count(command))
        self.assertIn('TEST_TOOLING_POLICY: ${{ steps.test-tooling.outputs.tooling-policy }}', self.job)
        self.assertIn('TEST_POLICY_REVISION: ${{ needs.plan.outputs.validation_commit }}', self.job)
        self.assertNotIn("--dry-run", self.job)
        for forbidden in (
            ":build-logic:test", ":codex-agent-sdk:", ":codex-agent-runtime-desktop:",
            "ciProductPhase", "releaseToolingJar", "--tests", "python3 -m unittest",
        ):
            self.assertNotIn(forbidden, self.job)
        helper_source = (ROOT / helper).read_text()
        self.assertIn('"-p", "gradle/build-logic", "test"', helper_source)
        self.assertIn('"-x", "releaseToolingJar", "--init-script"', helper_source)
        self.assertIn('with verified_tooling_capture(', helper_source)
        self.assertIn('required_trust_domain="release"', helper_source)

        event = "needs.plan.outputs.event_authorized == 'true'"
        remote = "needs.plan.outputs.remote_build_authorized == 'true'"
        # YAML single-quoted conditions escape a literal quote by doubling it.
        guarded = self.job.replace("''", "'")
        condition = guarded.split("    needs:", 1)[0]
        for guard in ("always()", "!cancelled()", "!inputs.toolingOnly", "!inputs.runtimeRecoveryOnly",
                      "!inputs.sdkRecoveryOnly", "needs.plan.result == 'success'", event, remote):
            self.assertIn(guard, condition)
        self.assertIn("needs: [plan, contract-validation]", self.job)
        steps = guarded.split("      - ")[1:]
        for marker in ("uses: ./.github/actions/setup-kmp", "id: test-tooling",
                       "root-dependency-prefetch.sh", "id: build-logic"):
            step, = [step for step in steps if marker in step]
            for guard in ("!inputs.runtimeRecoveryOnly", "!inputs.sdkRecoveryOnly", event, remote):
                self.assertIn(guard, step.split("\n        run:", 1)[0])
        self.assertNotIn("restore-reuse-qualification@", self.job)
        self.assertLess(guarded.index("id: test-tooling"), guarded.index("root-dependency-prefetch.sh"))
        self.assertLess(guarded.index("root-dependency-prefetch.sh"), guarded.index("id: build-logic"))
        capture, = [step for step in steps if "id: test-tooling" in step]
        for field, output in (("artifact-id", "tooling_artifact_id"),
                              ("artifact-sha256", "tooling_artifact_sha256"),
                              ("transport-producer", "tooling_transport_producer")):
            self.assertIn(field + ": ${{ needs.contract-validation.result == 'success' && "
                          f"needs.contract-validation.outputs.{output} || needs.plan.outputs.{output}" + " }}", capture)
        for binding in ("trusted-workflow-sha: ${{ needs.plan.outputs.publisher_sha }}",
                        "policy-revision: ${{ needs.plan.outputs.validation_commit }}",
                        "trusted-workflow-path: .github/workflows/contract-validation.yml",
                        "trusted-job-name: product-validation / contract-validation / tooling-attestation"):
            self.assertIn(binding, capture)
        self.assertIn("if: always() && steps.build-logic.outcome != 'success' && steps.build-logic.outcome != 'skipped'", self.job)
        self.assertIn("path: |\n            gradle/build-logic/build/test-results/test/TEST-*.xml\n            runtime/build-logic/build/test-results/test/TEST-*.xml\n", self.job)
        self.assertIn("if-no-files-found: error", self.job)
        self.assertIn("overwrite: false", self.job)

    def test_every_root_dependency_is_prefetched_strictly_without_a_resident_daemon(self):
        # S71: strictly verified against the root build's tracked pins (9.5.8 step 1), so the shared retry reads the
        # Central mirror first.
        # S90 (job 150194343771): nested builds of the checkout and of the copied Contract run offline, so the
        # prefetch resolves every root configuration (root-dependency-prefetch.sh, as the Contract path does).
        # --no-daemon (D16): the root build daemon must not stay resident beside the build-logic tests.
        step = self.job.split("      - name: Prefetch every root dependency for offline build-logic fixtures\n", 1)[1]
        step = step.split("\n      - name: ", 1)[0]
        run, = [line.strip() for line in step.splitlines() if line.strip().startswith("run: ")]
        self.assertEqual("run: bash .github/actions/run-ci-lane/root-dependency-prefetch.sh --no-daemon -Pkotlin.daemon.jvmargs=-Xmx2g", run)
        for forbidden in ("for attempt", "continue-on-error", "timeout-minutes"):
            self.assertNotIn(forbidden, step)
        lane = ".github/actions/run-ci-lane"
        # 9.5.8 step 1: the pins are the root build's own file; the lane copy is gone.
        self.assertFalse((ROOT / lane / "root-configuration-verification-metadata.xml").exists())
        metadata = (ROOT / "gradle/verification-metadata.xml").read_text(encoding="utf-8")
        self.assertIn("<verify-metadata>true</verify-metadata>", metadata)
        self.assertNotIn("<trusted-artifacts>", metadata)
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary).resolve()
            (work / lane).mkdir(parents=True)
            (work / "gradle").mkdir()
            script = f"{lane}/root-dependency-prefetch.sh"
            (work / script).write_text((ROOT / script).read_text())
            pins = work / "gradle/verification-metadata.xml"
            pins.write_text("<reviewed root pins/>\n")
            bin_dir = work / "bin"
            bin_dir.mkdir()
            calls = work / "calls"
            # Records each launch and whether the tracked root pins were present while it ran.
            (bin_dir / "python3").write_text('#!/bin/sh\nprintf "%s pins=%s\\n" "$*" "$(cat gradle/verification-metadata.xml '
                                             '2>/dev/null || echo none)" >> "' + str(calls) + '"\nexit "${EXIT:-0}"\n')
            (bin_dir / "python3").chmod(0o755)
            environment = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
            subprocess.run(["bash", "-e", "-c", run.removeprefix("run: ")], cwd=work, env=environment, check=True)
            self.assertEqual(f"-B {lane}/gradle_retry.py ./gradlew --dependency-verification=strict --no-configuration-cache "
                             f"--no-daemon -Pkotlin.daemon.jvmargs=-Xmx2g --init-script {work}/{lane}/root-dependency-prefetch.init.gradle "
                             "help --stacktrace pins=<reviewed root pins/>\n", calls.read_text())
            self.assertEqual("<reviewed root pins/>\n", pins.read_text())
            # A failed fetch fails the step and leaves the tracked pins alone; missing pins stop it before any fetch.
            calls.unlink()
            failed = subprocess.run(["bash", "-e", "-c", run.removeprefix("run: ")], cwd=work,
                                    env={**environment, "EXIT": "7"})
            self.assertEqual(7, failed.returncode)
            self.assertEqual("<reviewed root pins/>\n", pins.read_text())
            calls.unlink()
            pins.unlink()
            missing = subprocess.run(["bash", "-e", "-c", run.removeprefix("run: ")], cwd=work, env=environment)
            self.assertNotEqual(0, missing.returncode)
            self.assertFalse(calls.exists())

    def test_build_logic_dependencies_are_prefetched_outside_the_bounded_test_step(self):
        # S49: Maven Central refused (429) longer than the bounded test step's resolution retries.
        prefetch = "      - name: Prefetch build-logic test dependencies into the local Gradle cache\n"
        verify = "      - name: Verify standalone build logic and isolated offline fixtures\n"
        self.assertLess(self.job.index("      - name: Prefetch every root dependency for offline build-logic fixtures\n"),
                        self.job.index(prefetch))
        self.assertLess(self.job.index(prefetch), self.job.index(verify))
        step = self.job.split(prefetch, 1)[1].split("\n      - name: ", 1)[0]
        guarded = step.replace("''", "'")
        for guard in ("!inputs.runtimeRecoveryOnly", "!inputs.sdkRecoveryOnly",
                      "needs.plan.outputs.event_authorized == 'true'",
                      "needs.plan.outputs.remote_build_authorized == 'true'"):
            self.assertIn(guard, guarded)
        self.assertIn('run: python3 -B .github/actions/run-ci-lane/build-logic-tests.py --prefetch-dependencies '
                      '--repository-root "$GITHUB_WORKSPACE"', step)
        for forbidden in ("timeout-minutes", "continue-on-error", "--tooling-policy", "TEST_TOOLING_POLICY"):
            self.assertNotIn(forbidden, step)
        # D56 reserves ten additional minutes for one fresh Contract fixture.
        self.assertIn("d56_retries: ${{ steps.build-logic.outputs.d56_retries }}", self.job)
        self.assertIn("      - name: D56 Contract isolation retry 1/1\n"
                      "        if: always() && steps.build-logic.outputs.d56_retries == '1'\n", self.job)
        self.assertIn("    timeout-minutes: 65\n", self.job)
        bounded = self.job.split(verify, 1)[1].split("\n      - ", 1)[0]
        self.assertIn("        timeout-minutes: 35\n", bounded)
        self.assertNotIn("continue-on-error", bounded)

    def test_android_firebase_and_apple_are_guarded_before_job_creation(self):
        for name, selector in (("android", "lane_android"),
                               ("android-runtime-evidence", "android_evidence_required"),
                               ("apple", "any_apple")):
            with self.subTest(job=name):
                match = re.search(
                    rf"^  {re.escape(name)}:\n(?P<body>.*?)(?=^  [a-z0-9-]+:\n|\Z)",
                    self.workflow, re.MULTILINE | re.DOTALL,
                )
                self.assertIsNotNone(match)
                job = match.group("body")
                condition = job.split("    needs:", 1)[0]
                for guard in ("needs.plan.outputs.event_authorized == 'true'",
                              "needs.plan.outputs.remote_build_authorized == 'true'",
                              "needs.plan.outputs.validation_reused != 'true'",
                              f"needs.plan.outputs.{selector} == 'true'"):
                    self.assertIn(guard, condition)
                self.assertLess(job.index("    if:"), job.index("    needs:"))
                if name != "android":
                    self.assertIn("    uses:", job)
                    self.assertLess(job.index("    if:"), job.index("    uses:"))
                else:
                    self.assertLess(job.index("    if:"), job.index("setup-android@"))


if __name__ == "__main__":
    unittest.main()
