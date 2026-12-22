"""Workflow matrix selection for a missing authenticated tooling release."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/product-validation.yml"


class ToolingWorkflowSelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text(encoding="utf-8")
        cls.selection = cls.source.split("      - id: product-selection\n", 1)[1].split(
            "      - id: upload_plan\n", 1,
        )[0]
        embedded = cls.selection.split("          python3 - <<'PY'\n", 1)[1].split(
            "\n          PY\n", 1,
        )[0]
        cls.script = textwrap.dedent(embedded)

    def select(self, matrix, *, miss="false", authorized="true", reused="false",
               full_reuse="false", target_jobs="true", ordinary="true",
               native_ready="false", native_full_reuse="false", native_contract=""):
        with tempfile.TemporaryDirectory(prefix="tooling-workflow-selection-") as temporary:
            output = Path(temporary) / "github-output"
            result = subprocess.run(
                [sys.executable, "-B", "-c", self.script],
                env={
                    "ORIGINAL_PRODUCT_MATRIX": json.dumps(matrix),
                    "TOOLING_MISS": miss,
                    "PRODUCT_FULL_REUSE": full_reuse,
                    "PRODUCT_TARGET_JOBS_REQUIRED": target_jobs,
                    "AUTHORIZED": authorized,
                    "VALIDATION_REUSED": reused,
                    # Retained Node-JS selection inputs (f9779208).
                    "ORDINARY_MODE": ordinary,
                    "NATIVE_READY": native_ready,
                    "NATIVE_FULL_REUSE": native_full_reuse,
                    "NATIVE_CONTRACT_COMPLETE": native_contract,
                    "GITHUB_OUTPUT": str(output),
                },
                text=True,
                capture_output=True,
            )
            values = None
            if output.exists():
                lines = [line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(["retained_node_js", "product_matrix", "contract_matrix"],
                                 [key for key, _ in lines])
                values = {key: json.loads(value) for key, value in lines}
                self.assertIs(bool, type(values["retained_node_js"]))
            return result, values

    def test_native_full_reuse_retains_current_contract_checks_for_the_ordinary_gate(self):
        # Native Contract completion covers product phases. The retained gate also
        # validates a contracts lane receipt for the actual selected source duties.
        original = [dict(lane="contracts", build=True, test=True, metadata=True)]
        native = dict(native_ready="true", native_full_reuse="true", native_contract="true")
        for options, rows in [({}, original), (dict(ordinary="false"), []),
                              (dict(authorized="false"), []), (dict(reused="true"), []),
                              (dict(native_ready="false"), []), (dict(native_full_reuse="false"), [])]:
            with self.subTest(options=options):
                result, selected = self.select(original, **{**native, **options})
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual({"include": rows}, selected["contract_matrix"])
                self.assertEqual([], selected["product_matrix"])
        self.assertEqual({"include": []}, self.select([], **native)[1]["contract_matrix"])

    def test_retained_contract_checks_do_not_publish_an_unelected_shard(self):
        child = (WORKFLOW.parent / "contract-validation.yml").read_text()
        job = child.split("\n  contract-binary:\n", 1)[1].split("\n  tooling-attestation:\n", 1)[0]
        self.assertIn("fromJSON(inputs.planOutputs).native_contract_complete == 'true'",
                      job.split("    strategy:", 1)[0])
        self.assertIn("contract-checks-only: ${{ fromJSON(inputs.planOutputs).native_contract_complete == 'true' "
                      "&& fromJSON(inputs.planOutputs).tooling_miss == 'false' "
                      "&& fromJSON(inputs.planOutputs).contract_next_phase == 'none' }}", job)
        action = (WORKFLOW.parents[1] / "actions/run-ci-lane/action.yml").read_text()
        shard = action.split("    - id: contract-product\n", 1)[1].split("    - id: contract-product-shard\n", 1)[0]
        self.assertIn("inputs.contract-checks-only != 'true'", shard)
        self.assertEqual(2, action.count("inputs.contract-checks-only"))
        self.assertIn("inputs.contract-tooling-only != 'true' && inputs.build-only != 'true'", action)
        self.assertIn("steps.contract-product.outcome == 'success'", action)

    def test_tooling_miss_adds_only_a_disabled_contracts_row(self):
        original = [{"lane": "android", "build": True, "test": False, "metadata": True}]
        result, selected = self.select(original, miss="true")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(original, selected["product_matrix"])
        self.assertEqual({"include": [{"lane": "contracts", "build": False,
                                       "test": False, "metadata": False}]}, selected["contract_matrix"])
        self.assertIs(False, selected["retained_node_js"])

    def test_retained_node_js_is_selected_only_for_authorized_full_native_reuse(self):
        node = {"lane": "node-js", "build": False, "test": True, "metadata": False}
        portable = {"lane": "portable", "build": True, "test": False, "metadata": False}
        result, selected = self.select([node, portable], native_ready="true", native_full_reuse="true")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIs(True, selected["retained_node_js"])
        self.assertEqual([portable], selected["product_matrix"])
        self.assertEqual({"include": []}, selected["contract_matrix"])
        for ordinary, ready, full in (("false", "true", "true"), ("true", "false", "true"),
                                      ("true", "true", "false")):
            with self.subTest(ordinary=ordinary, ready=ready, full=full):
                result, selected = self.select([node, portable], ordinary=ordinary,
                                               native_ready=ready, native_full_reuse=full)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIs(False, selected["retained_node_js"])
                self.assertEqual([node, portable], selected["product_matrix"])

    def test_hit_and_empty_miss_preserve_the_original_matrix(self):
        original = [{"lane": "node-js", "build": False, "test": True, "metadata": False}]
        for miss in ("false", ""):
            with self.subTest(miss=miss):
                result, selected = self.select(original, miss=miss)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(original, selected["product_matrix"])
                self.assertEqual({"include": []}, selected["contract_matrix"])

    def test_existing_contracts_row_is_not_replaced_or_duplicated(self):
        original = [
            {"lane": "contracts", "build": True, "test": True, "metadata": True},
            {"lane": "portable", "build": True, "test": False, "metadata": False},
        ]
        result, selected = self.select(original, miss="true")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(original[1:], selected["product_matrix"])
        self.assertEqual({"include": original[:1]}, selected["contract_matrix"])

    def test_unauthorized_or_reused_validation_suppresses_product_work(self):
        original = [{"lane": "contracts", "build": True, "test": True, "metadata": True}]
        for authorized, reused in (("false", "false"), ("true", "true")):
            with self.subTest(authorized=authorized, reused=reused):
                result, selected = self.select(
                    original, miss="true", authorized=authorized, reused=reused,
                )
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual([], selected["product_matrix"])
                self.assertEqual({"include": []}, selected["contract_matrix"])

    def test_verified_full_reuse_suppresses_both_product_matrices(self):
        original = [
            {"lane": "contracts", "build": True, "test": True, "metadata": True},
            {"lane": "portable", "build": True, "test": False, "metadata": False},
        ]
        result, selected = self.select(original, full_reuse="true", target_jobs="false")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([], selected["product_matrix"])
        self.assertEqual({"include": []}, selected["contract_matrix"])

    def test_inconsistent_reuse_state_fails_closed(self):
        for full_reuse, target_jobs, miss in (
            ("true", "true", "false"),
            ("false", "false", "false"),
            ("", "", "false"),
            ("true", "false", "true"),
        ):
            with self.subTest(full_reuse=full_reuse, target_jobs=target_jobs, miss=miss):
                result, selected = self.select(
                    [{"lane": "portable", "build": True, "test": False, "metadata": False}],
                    full_reuse=full_reuse, target_jobs=target_jobs, miss=miss,
                )
                self.assertNotEqual(0, result.returncode)
                self.assertIsNone(selected)

    def test_invalid_tooling_miss_is_rejected_without_output(self):
        for miss in ("TRUE", "0", " true"):
            with self.subTest(miss=miss):
                result, selected = self.select([], miss=miss)
                self.assertNotEqual(0, result.returncode)
                self.assertIsNone(selected)
                self.assertIn("Invalid tooling miss state", result.stderr)

    def test_duplicate_contract_rows_fail_before_work_is_selected(self):
        row = {"lane": "contracts", "build": True, "test": True, "metadata": True}
        result, selected = self.select([row, row])
        self.assertNotEqual(0, result.returncode)
        self.assertIsNone(selected)
        self.assertIn("Contract product lane is duplicated", result.stderr)

    def test_workflow_uses_selected_matrix_and_forces_only_missing_tooling_contracts(self):
        # 9.5.1 retired the reviewed-Runtime refinement: the plan output is this selection again.
        self.assertIn("      product_matrix: ${{ steps.product-selection.outputs.product_matrix }}\n",
                      self.source)
        self.assertNotIn("reviewed-runtime-selection", self.source)
        self.assertIn("contract_matrix: ${{ steps.product-selection.outputs.contract_matrix }}", self.source)
        self.assertIn("ORIGINAL_PRODUCT_MATRIX: ${{ steps.impact.outputs.product_matrix }}", self.selection)
        # 9.5.1: the product job ran only the retired portable/node lanes and is gone.
        self.assertNotIn("\n  product:\n", self.source)
        child = (WORKFLOW.parent / "contract-validation.yml").read_text(encoding="utf-8")
        contract = child.split("\n  contract-binary:\n", 1)[1].split("\n  tooling-attestation:\n", 1)[0]
        self.assertIn("name: product-contracts", contract)
        self.assertIn("force-build: ${{ fromJSON(inputs.planOutputs).tooling_miss == 'true' }}", contract)
        self.assertIn("reuse-disabled: ${{ fromJSON(inputs.planOutputs).tooling_miss == 'true' || "
                      "fromJSON(inputs.planOutputs).contract_next_phase == 'binary' || "
                      "fromJSON(inputs.planOutputs).native_contract_complete == 'true' }}", contract)
        self.assertIn("needs: [contract-binary]", child)
        self.assertIn("uses: ./.github/workflows/contract-validation.yml", self.source)

    def test_retained_contract_only_builds_tooling_and_never_claims_test_actions(self):
        child = (WORKFLOW.parent / "contract-validation.yml").read_text()
        job = child.split("\n  contract-binary:\n", 1)[1].split("\n  tooling-attestation:\n", 1)[0]
        self.assertIn("contract_next_phase == 'binary' ||", job)
        self.assertIn("contract-tooling-only: ${{ fromJSON(inputs.planOutputs).tooling_miss == 'true' && fromJSON(inputs.planOutputs).contract_next_phase != 'binary' }}", job)
        action = (WORKFLOW.parents[1] / "actions/run-ci-lane/action.yml").read_text()
        production = action.split("    - id: production-execution\n", 1)[1].split("    - id: contract-product\n", 1)[0]
        script = production.split("      run: |\n", 1)[1]
        script = textwrap.dedent(script).replace("${{ inputs.contract-tooling-only }}", "true")
        script = script.replace("${{ inputs.tooling-purpose }}", "full")
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "calls"
            gradle = Path(temporary) / "gradlew"
            gradle.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "' + str(log) + '"\n')
            gradle.chmod(0o755)
            prefetch = ".github/actions/run-ci-lane/root-dependency-prefetch.sh"
            (Path(temporary) / prefetch).parent.mkdir(parents=True)
            (Path(temporary) / prefetch).write_text((WORKFLOW.parents[2] / prefetch).read_text())
            (Path(temporary) / "gradle").mkdir()
            installed = Path(temporary) / "gradle/verification-metadata.xml"
            installed.write_text("<reviewed root pins/>\n")
            checker = Path(temporary) / "python3"
            checks = Path(temporary) / "checks"
            # Records each call and whether the reviewed root pins were installed while it ran.
            checker.write_text('#!/bin/sh\nprintf "%s pins=%s\\n" "$*" "$(cat gradle/verification-metadata.xml '
                               '2>/dev/null || echo none)" >> "' + str(checks) + '"\n')
            checker.chmod(0o755)
            environment = {**os.environ, "PATH": temporary + os.pathsep + os.environ["PATH"]}
            subprocess.run(["bash", "-e", "-c", script], cwd=temporary, env=environment, check=True)
            # S85: every root dependency is fetched by the shared strict, mirrored prefetch against the root build's
            # tracked pins (S57/S85: Maven Central 429; 9.5.8 step 1); the jar is then built offline through the
            # offline-only mirror view, and the classpath check runs last. The prefetch never writes the pins.
            self.assertFalse(log.exists())
            lane = f"{Path(temporary).resolve()}/.github/actions/run-ci-lane"
            self.assertEqual(f"-B .github/actions/run-ci-lane/gradle_retry.py ./gradlew --dependency-verification=strict --no-configuration-cache --init-script {lane}/root-dependency-prefetch.init.gradle --init-script {lane}/release_tooling.init.gradle help --stacktrace pins=<reviewed root pins/>\n"
                             f"-B .github/actions/run-ci-lane/gradle_retry.py ./gradlew --offline --init-script {lane}/maven-central-mirror-offline.init.gradle --init-script {lane}/release_tooling.init.gradle :build-logic:releaseToolingJar --info --stacktrace pins=<reviewed root pins/>\n"
                             "-B -m unittest ci.tests.test_tooling_apple_classpath pins=<reviewed root pins/>\n", checks.read_text())
            self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            checker.write_text("#!/bin/sh\nexit 7\n")
            failed = subprocess.run(["bash", "-e", "-c", script], cwd=temporary, env=environment)
            self.assertEqual(7, failed.returncode)
            self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            installed.unlink()
            checks.unlink()
            missing = subprocess.run(["bash", "-e", "-c", script], cwd=temporary, env=environment)
            self.assertNotEqual(0, missing.returncode)
            self.assertFalse(checks.exists())
            installed.symlink_to(Path(temporary) / "gradlew")
            linked = subprocess.run(["bash", "-e", "-c", script], cwd=temporary, env=environment)
            self.assertNotEqual(0, linked.returncode)
            self.assertFalse(checks.exists())
        # S85 try 4 (job 148373172924): the offline view reads the mirror first, exactly as the strict prefetch did,
        # and Central only after it, because a restored runner cache can hold Central-keyed metadata without files.
        view = (WORKFLOW.parents[1] / "actions/run-ci-lane/maven-central-mirror-offline.init.gradle").read_text()
        self.assertIn("if (!gradle.startParameter.offline) {\n    return\n}", view)
        self.assertIn("def central = 'https://repo.maven.apache.org/maven2'\n"
                      "def mirror = new URI('https://maven-central.storage-download.googleapis.com/maven2/')\n", view)
        self.assertIn("if (repository.name != fallback && repository.url.toString().replaceAll('/+$', '') == central) {\n"
                      "            repository.url = mirror\n"
                      "            handler.maven {\n"
                      "                name = fallback\n"
                      "                url = new URI(central + '/')\n", view)
        self.assertNotIn("handler.maven { url = mirror }", view)
        for step, end in (("contract-product", "contract-product-shard"), ("execution", "runtime-validation-handoff")):
            self.assertIn("inputs.contract-tooling-only != 'true'", action.split("    - id: " + step + "\n", 1)[1].split("    - id: " + end + "\n", 1)[0])
        self.assertIn('forced=(--production-only)', action)


    def test_android_lane_builds_strictly_against_the_reviewed_root_pins(self):
        # S88 (job 149666893413): Maven Central refused the android lane's unverified root build (HTTP 429) for the
        # whole 30-minute retry window. The lane's one build now runs strictly, mirror first (gradle_retry.py), against
        # the root build's tracked pins (9.5.8 step 1); the pins hold the aapt2 binary that the Android Gradle plugin
        # resolves only at execution time, for every runner OS.
        root = WORKFLOW.parents[2]
        lane_dir = ".github/actions/run-ci-lane"
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary).resolve()
            (work / lane_dir).mkdir(parents=True)
            (work / "ci").mkdir()
            (work / "gradle").mkdir()
            for name in ("ci/run-lane.sh", f"{lane_dir}/strict-root-build.sh"):
                (work / name).write_text((root / name).read_text())
            installed = work / "gradle/verification-metadata.xml"
            installed.write_text("<reviewed root pins/>\n")
            checks = work / "checks"
            bin_dir = work / "bin"
            bin_dir.mkdir()
            checker = bin_dir / "python3"
            checker.write_text('#!/bin/sh\nprintf "%s pins=%s\\n" "$*" "$(cat gradle/verification-metadata.xml '
                               '2>/dev/null || echo none)" >> "' + str(checks) + '"\n')
            checker.chmod(0o755)
            args = f"--build-cache --parallel --stacktrace -PcodexAgent.candidateCommit={'c' * 40} -PcodexAgent.candidateTree={'t' * 40}"
            strict = f"-B {lane_dir}/gradle_retry.py ./gradlew --dependency-verification=strict"
            for build, test, metadata, tasks in (
                    ("true", "false", "false", ":codex-agent-runtime-android:assembleRelease "
                     ":tooling:android-runtime-evidence:assembleDebug :tooling:android-runtime-evidence:assembleDebugAndroidTest"),
                    ("true", "true", "true", ":codex-agent-runtime-android:assembleRelease "
                     ":tooling:android-runtime-evidence:assembleDebug :tooling:android-runtime-evidence:assembleDebugAndroidTest "
                     ":codex-agent-runtime-android:testDebugUnitTest :codex-agent-runtime-android:lintRelease")):
                with self.subTest(build=build, test=test, metadata=metadata):
                    checks.unlink(missing_ok=True)
                    environment = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                                   "CI_LANE_BUILD": build, "CI_LANE_TEST": test, "CI_LANE_METADATA": metadata,
                                   "CI_VALIDATION_COMMIT": "c" * 40, "CI_VALIDATION_TREE": "t" * 40}
                    subprocess.run(["bash", "ci/run-lane.sh", "android"], cwd=work, env=environment, check=True)
                    self.assertEqual(f"{strict} {tasks} {args} pins=<reviewed root pins/>\n", checks.read_text())
                    self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            # A failed build fails the lane and leaves the tracked pins alone; missing or linked pins stop the lane
            # before any fetch.
            checks.unlink()
            checker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "' + str(checks) + '"\nexit 7\n')
            lane = ["bash", "ci/run-lane.sh", "android"]
            self.assertEqual(7, subprocess.run(lane, cwd=work, env=environment).returncode)
            self.assertEqual(1, len(checks.read_text().splitlines()))
            self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            checks.unlink()
            installed.rename(work / "pins.xml")
            self.assertNotEqual(0, subprocess.run(lane, cwd=work, env=environment).returncode)
            self.assertFalse(checks.exists())
            installed.symlink_to(work / "pins.xml")
            self.assertNotEqual(0, subprocess.run(lane, cwd=work, env=environment).returncode)
            self.assertFalse(checks.exists())
        pins = (root / "gradle/verification-metadata.xml").read_text()
        # One component per module: a rename merge once pasted PR 40's aapt2 entry beside stage A's identical one.
        self.assertEqual(1, pins.count('<component group="com.android.tools.build" name="aapt2" version="9.2.1-15009934">'))
        component = pins.split('<component group="com.android.tools.build" name="aapt2" version="9.2.1-15009934">', 1)[1]
        component = component.split("</component>", 1)[0]
        for name in ("linux.jar", "osx.jar", "windows.jar"):
            self.assertRegex(component, rf'<artifact name="aapt2-9\.2\.1-15009934-{name.replace(".", "[.]")}">\s*'
                                        r'<sha256 value="[0-9a-f]{64}"')
        self.assertIn('<artifact name="aapt2-9.2.1-15009934.pom">', component)

    def test_contract_path_fetches_strictly_once_then_builds_offline(self):
        # S85 (job 148272987410; S58 job 144603739802): Maven Central refused the unverified Contract root build for
        # 30 min. Each Contract-path job now fetches every root dependency in one strict, mirrored `help` build against
        # the root build's tracked pins (9.5.8 step 1), and every Gradle command after it runs offline.
        root = WORKFLOW.parents[2]
        lane_dir = ".github/actions/run-ci-lane"
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary).resolve()
            (work / lane_dir).mkdir(parents=True)
            (work / "ci").mkdir()
            (work / "gradle").mkdir()
            for name in ("ci/run-lane.sh", f"{lane_dir}/root-dependency-prefetch.sh"):
                (work / name).write_text((root / name).read_text())
            installed = work / "gradle/verification-metadata.xml"
            installed.write_text("<reviewed root pins/>\n")
            checks = work / "checks"
            bin_dir = work / "bin"
            bin_dir.mkdir()
            checker = bin_dir / "python3"
            # Records each call and whether the reviewed root pins were installed while it ran.
            checker.write_text('#!/bin/sh\nprintf "%s pins=%s\\n" "$*" "$(cat gradle/verification-metadata.xml '
                               '2>/dev/null || echo none)" >> "' + str(checks) + '"\n')
            checker.chmod(0o755)
            environment = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                           "CI_LANE_BUILD": "true", "CI_LANE_TEST": "true", "CI_VALIDATION_COMMIT": "c" * 40,
                           "CI_VALIDATION_TREE": "t" * 40}
            lane = ["bash", "ci/run-lane.sh", "contracts"]
            subprocess.run(lane, cwd=work, env=environment, check=True)
            offline = (f"-B {work}/{lane_dir}/gradle_retry.py ./gradlew --offline "
                       f"--init-script {work}/{lane_dir}/maven-central-mirror-offline.init.gradle")
            args = f"--build-cache --parallel --stacktrace -PcodexAgent.candidateCommit={'c' * 40} -PcodexAgent.candidateTree={'t' * 40}"
            self.assertEqual(
                f"-B {lane_dir}/gradle_retry.py ./gradlew --dependency-verification=strict --no-configuration-cache "
                f"--init-script {work}/{lane_dir}/root-dependency-prefetch.init.gradle "
                f"--init-script {work}/{lane_dir}/release_tooling.init.gradle help --stacktrace pins=<reviewed root pins/>\n"
                f"{offline} :codex-agent-core:verifyProtocolSource :codex-agent-core:verifyKotlinBindingParity {args} pins=<reviewed root pins/>\n"
                f"{offline} --init-script {work}/{lane_dir}/release_tooling.init.gradle :build-logic:releaseToolingJar --stacktrace pins=<reviewed root pins/>\n"
                f"{offline} :codex-agent-core:jvmTest :tooling:protocol-generator:test {args} pins=<reviewed root pins/>\n",
                checks.read_text())
            self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            # A failed fetch stops the lane and leaves the tracked pins alone; missing pins are refused before any fetch.
            checks.unlink()
            checker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "' + str(checks) + '"\nexit 7\n')
            self.assertEqual(7, subprocess.run(lane, cwd=work, env=environment).returncode)
            self.assertEqual(1, len(checks.read_text().splitlines()))
            self.assertEqual("<reviewed root pins/>\n", installed.read_text())
            checks.unlink()
            installed.unlink()
            self.assertNotEqual(0, subprocess.run(lane, cwd=work, env=environment).returncode)
            self.assertFalse(installed.exists())
            self.assertFalse(checks.exists())
        # The prefetch resolves every configuration and fails closed: only a failure made purely of variant or
        # artifact selection (nothing left to fetch) is printed and skipped; refusals and verification always fail.
        init = (root / lane_dir / "root-dependency-prefetch.init.gradle").read_text()
        self.assertIn("it.canBeResolved", init)
        self.assertIn("artifacts.artifactFiles.files", init)
        self.assertIn("componentFilter { it instanceof org.gradle.api.artifacts.component.ModuleComponentIdentifier }", init)
        self.assertIn("repository.content { excludeGroup('org.jetbrains.kotlin') }", init)
        self.assertIn("def kind = selectionOnly(failure) ? 'variant selection only' :\n"
                      "                            localInputOnly(failure) ? 'reads a local input this host lacks' : null\n"
                      "                        if (kind == null) {\n                            throw new GradleException(", init)
        self.assertIn("def fetched = !(text =~ /Could not (?:GET|HEAD) '|Received status code|timed out|Connection reset|"
                      "UnknownHost|ConnectException|SocketException|offline mode/)", init)
        self.assertIn("def verified = !(text =~ /(?i)verification/)", init)
        self.assertIn("chain.any { it.class.name == 'org.gradle.api.internal.provider.MissingValueException' }", init)
        # Every Contract product phase runs offline through the view, after a prefetch in the same job.
        view_flags = ('--offline \\\n', '--init-script "$PWD/.github/actions/run-ci-lane/maven-central-mirror-offline.init.gradle" ciProductPhase')
        action = (root / lane_dir / "action.yml").read_text()
        product = action.split("    - id: contract-product\n", 1)[1].split("    - id: contract-product-shard\n", 1)[0]
        for flag in view_flags:
            self.assertIn(flag, product)
        self.assertEqual(1, product.count("gradle_retry.py ./gradlew"))
        continuation = (root / ".github/workflows/contract-validation.yml").read_text()
        phases = continuation.split("gradle_retry.py ./gradlew")[1:]
        self.assertEqual(3, len(phases))
        for before, phase in zip(continuation.split("gradle_retry.py ./gradlew")[:-1], phases):
            self.assertTrue(phase.startswith(" --offline \\\n"), phase[:120])
            self.assertIn(view_flags[1], phase.split("\n", 2)[1])
            self.assertTrue(before.rstrip().splitlines()[-2].strip()
                            == "bash .github/actions/run-ci-lane/root-dependency-prefetch.sh", before[-300:])


if __name__ == "__main__":
    unittest.main()
