"""Execute local workflow shell routing, never signing or hosted jobs."""

import os
from pathlib import Path
import re
import subprocess
import unittest

from ci.tests.test_contract_attestation_workflow import workflow_job
from ci.tests.upload_retry_shape import collapse
from ci.tests.shared_check import expand


ROOT = Path(__file__).resolve().parents[2]
PIN = "6e2df3aaab85bebb4655d6408323506422daf7cd"


def shell(step):
    return "\n".join(line[10:] for line in step.split("        run: |\n", 1)[1].splitlines())


class RuntimeAggregateAttestationWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = collapse(expand((ROOT / ".github/workflows/product-validation.yml").read_text()))
        cls.job = workflow_job(cls.source, "runtime-aggregate-attestation")
        cls.steps = re.split(r"(?=^      - )", cls.job, flags=re.MULTILINE)
        cls.signing_step, = [step for step in cls.steps
                            if "secrets." in step.replace("secrets.REUSE_AUTHORITY_READ_TOKEN", "")]
        cls.gate = workflow_job(cls.source, "merge-gate")

    def test_aggregate_resolves_pinned_dependencies_without_relying_on_warm_cache(self):
        from ci.product_reuse import _runtime_worker_command

        aggregate = workflow_job(self.source, "runtime-aggregate")
        execution, = [step for step in re.split(r"(?=^      - )", aggregate, flags=re.MULTILINE)
                      if "name: Execute only the elected aggregate metadata phase" in step]
        setting, = re.findall(r"^          CODEX_AGENT_VERIFIED_DEPENDENCY_FETCH: '([^']+)'$",
                             execution, flags=re.MULTILINE)
        command = _runtime_worker_command(Path("/trusted/gradlew"),
            {"codexAgent.product": "runtime", "codexAgent.component": "runtime-aggregate",
             "codexAgent.phase": "metadata"}, {"CODEX_AGENT_VERIFIED_DEPENDENCY_FETCH": setting},
            platform_name="posix")
        self.assertIn("--dependency-verification=strict", command)
        self.assertNotIn("--offline", command)
        self.assertEqual(1, command.count("ciProductPhase"))
        self.assertNotIn("--write-verification-metadata", command)

    def test_aggregate_uses_host_supporting_all_native_cinterop_publications(self):
        from ci.products.registry import PHASE_INSTANCE_IDS
        from ci.products.selection import phase_inventory_paths

        aggregate = workflow_job(self.source, "runtime-aggregate")
        self.assertIn("    runs-on: macos-15\n", aggregate)
        self.assertEqual(1, aggregate.count("Execute only the elected aggregate metadata phase"))
        # Runner routing does not change product inputs or authorize predecessor rebuilds.
        for path in (".github/workflows/product-validation.yml", __file__.removeprefix(str(ROOT) + "/")):
            self.assertFalse(any(phase_inventory_paths((path,), phase) for phase in PHASE_INSTANCE_IDS))

    def test_authorized_completed_state_and_pinned_code_precede_signing(self):
        bootstrap, = [step for step in self.steps if "secrets.REUSE_AUTHORITY_READ_TOKEN" in step]
        self.assertIn("uses: codex-agent-labs/codex-agent/.github/actions/restore-reuse-qualification@reuse-authority", bootstrap)
        self.assertIn("repository-root: ${{ github.workspace }}/trusted-source", bootstrap)
        self.assertNotIn("CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY", bootstrap)
        guards = self.job.split("    runs-on:", 1)[0]
        for guard in ("always()", "needs.plan.outputs.event_authorized == 'true'",
                      "needs.plan.outputs.remote_build_authorized == 'true'",
                      "github.event_name != 'workflow_dispatch'",
                      "needs.runtime-aggregate-continuation.result == 'success'",
                      "needs.runtime-aggregate-continuation.outputs.aggregate_payload_complete == 'true'",
                      "!contains(needs.*.result, 'failure')", "!contains(needs.*.result, 'cancelled')"):
            self.assertIn(guard, guards)
        self.assertIn("environment: product-attestation", self.job)
        self.assertEqual(2, self.job.count("uses: actions/checkout@"))
        self.assertEqual(2, self.job.count("persist-credentials: false"))
        for setting in ("ref: ${{ needs.plan.outputs.source_sha }}",
                        "TRUSTED_SOURCE_SHA: ${{ needs.plan.outputs.source_sha }}",
                        "TRUSTED_WORKFLOW_SHA: ${{ needs.plan.outputs.publisher_sha }}", "path: trusted-source",
                        "path: candidate-source", "fetch-depth: 0"):
            self.assertIn(setting, self.job)
        self.assertNotRegex(self.job, r"uses: (?:\./|actions/setup-|actions/cache)")
        self.assertNotRegex(self.job, r"(?:\./gradlew|\bcargo\s|\bcmake\s|\bxcodebuild\b|\bpip\s|\bnpm\s)")
        pinned = (ROOT / "ci/runtime_aggregate_release.py").read_text()
        self.assertIn("def attest_runtime_aggregate_state_ci(", pinned)
        self.assertIn("materialize_runtime_aggregate_release_evidence(", pinned)
        for field in ("artifact_id", "artifact_digest", "state_wave", "aggregate_key"):
            self.assertIn(f"needs.runtime-aggregate-continuation.outputs.{field}", self.signing_step)
        self.assertIn("artifact-ids: ${{ needs.plan.outputs.plan_id }}", self.job)
        for setting in ("overwrite: false", "if-no-files-found: error", "include-hidden-files: true",
                        "artifact_id: ${{ steps.upload.outputs.artifact-id }}",
                        "artifact_digest: sha256:${{ steps.upload.outputs.artifact-digest }}"):
            self.assertIn(setting, self.job)

    def test_shell_forwards_five_exact_handoffs_or_leaves_retained_selection_to_existing_gate(self):
        environment = {**os.environ, "GITHUB_WORKSPACE": "/candidate workspace", "RUNNER_TEMP": "/runner temp",
            "GITHUB_RUN_ATTEMPT": "2", "VALIDATION_TREE": "d" * 40, "TRUSTED_SOURCE_SHA": PIN,
            "TRUSTED_WORKFLOW_SHA": "e" * 40, "ARTIFACT_ID": "71", "ARTIFACT_SHA256": "sha256:" + "a" * 64,
            "STATE_WAVE": "5", "BUILD_KEY": "sha256:" + "b" * 64,
            "CODEX_AGENT_COMPLETED_REUSE_POLICY": "/private/native-policy.json",
            "PREPARATION_ID": "72", "PREPARATION_SHA256": "sha256:" + "f" * 64}
        # The shell runs, but the only Python invocation is replaced before it can execute any code.
        script = 'python3() { printf "%s\\n" "$@"; }\n' + shell(self.signing_step)
        for result, count, retained in (("success", 5, ""), ("skipped", 0, ""), ("failure", None, ""),
                ("cancelled", None, ""), ("", None, ""), ("skipped", 5, "71"), ("failure", None, "71")):
            with self.subTest(result=result, retained=retained):
                run = subprocess.run(["bash", "-c", script], env={**environment, "NATIVE_RESULT": result,
                                     "RETAINED_NATIVE_ID": retained},
                                     capture_output=True, text=True)
                if count is None:
                    self.assertNotEqual(0, run.returncode)
                    self.assertEqual("", run.stdout)
                    continue
                self.assertEqual(0, run.returncode, run.stderr)
                arguments = run.stdout.splitlines()
                self.assertEqual(count, arguments.count("--variant-handoff"))
                self.assertEqual("aggregate", arguments[arguments.index("--target") + 1])
                self.assertEqual("5", arguments[arguments.index("--state-wave") + 1])
                self.assertEqual("/private/native-policy.json",
                                 arguments[arguments.index("--completed-frozen-policy") + 1])
                self.assertEqual("72", arguments[arguments.index("--preparation-artifact-id") + 1])
                self.assertEqual("sha256:" + "f" * 64,
                                 arguments[arguments.index("--preparation-artifact-sha256") + 1])
                self.assertEqual("/candidate workspace/trusted-source", arguments[arguments.index("--repository-root") + 1])
                if count:
                    for target in ("macos-arm64", "macos-x64", "linux-arm64", "linux-x64", "windows-x64"):
                        expected = (f"{target}=/runner temp/runtime-aggregate-retained-native/{target}/runtime-input"
                            if retained else f"{target}=/runner temp/runtime-aggregate-native-handoffs/"
                                f"{target}/runtime-input")
                        self.assertIn(expected, arguments)

    def test_worker_and_signer_observe_each_independent_native_upload_before_secret(self):
        for signer, job in ((False, workflow_job(self.source, "runtime-aggregate")), (True, self.job)):
            cli = ("trusted-source/" if signer else "") + "ci/runtime_preparation_capture.py"
            self.assertIn("python3 -B " + cli, job)
            self.assertNotIn("pattern: codex-agent-runtime-release-handoff-", job)
            self.assertNotIn("attempt-$GITHUB_RUN_ATTEMPT/runtime-input", job)
            folder = "runtime-aggregate-native-handoffs" if signer else "runtime-native-handoffs"
            self.assertIn('--native-handoffs "$RUNNER_TEMP/' + folder + '"', job)
            self.assertIn("$RUNNER_TEMP/" + folder + "/$target/runtime-input", job)
            if signer:
                self.assertLess(job.index(cli), job.index("CODEX_AGENT_PRODUCT_ED25519_PRIVATE_KEY"))
                self.assertNotIn(cli, self.signing_step)

    def test_merge_gate_rejects_missing_or_failed_selected_aggregate_trust(self):
        self.assertIn("runtime-aggregate-attestation", self.gate.split("    runs-on:", 1)[0])
        step = re.split(r"(?=^      - )", self.gate, flags=re.MULTILINE)[1]
        environment = {**os.environ, "EVENT_AUTHORIZED": "true", "REMOTE_BUILD_AUTHORIZED": "true",
            "MERGE_READY": "true", "RESULTS": "success skipped", "SOURCE_CHECKS_RESULT": "success", "SOURCE_CHECKS_PASSED": "true", "CONTRACT_COMPLETE": "false",
            "AGGREGATE_STATE": "completed", "AGGREGATE_PAYLOAD_COMPLETE": "true",
            "AGGREGATE_ATTESTATION_RESULT": "success", "AGGREGATE_ATTESTATION_ARTIFACT_ID": "71",
            "AGGREGATE_ATTESTATION_ARTIFACT_DIGEST": "sha256:" + "c" * 64}
        for changes, success in (({}, True), ({"AGGREGATE_ATTESTATION_RESULT": "skipped"}, False),
                ({"AGGREGATE_ATTESTATION_RESULT": "failure"}, False), ({"AGGREGATE_PAYLOAD_COMPLETE": "false"}, False),
                ({"AGGREGATE_ATTESTATION_ARTIFACT_ID": ""}, False),
                ({"AGGREGATE_ATTESTATION_ARTIFACT_DIGEST": "bad"}, False),
                ({"AGGREGATE_STATE": "not-selected", "AGGREGATE_ATTESTATION_RESULT": "skipped"}, True)):
            with self.subTest(changes=changes):
                result = subprocess.run(["bash", "-c", shell(step)], env={**environment, **changes},
                                        capture_output=True, text=True)
                self.assertEqual(success, result.returncode == 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
