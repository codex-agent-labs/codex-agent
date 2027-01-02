"""Synthetic official-API evidence and real Git; not hosted acceptance."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from ci.tests.shared_check import EXPANDED, expand
from ci.tests.test_contract_attestation_workflow import workflow_job
from ci.tests.test_runtime_aggregate_attestation_workflow import shell

HELPER = Path(__file__).resolve().parents[2] / ".github/actions/prepare-runtime-signing/recovery_acceptance.py"
SPEC = importlib.util.spec_from_file_location("runtime_recovery_acceptance", HELPER)
recovery = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = recovery
SPEC.loader.exec_module(recovery)
SELECTOR = "ci/products/selection.py"
# Last reviewed source using the S95 aggregate before the cold product rebuild.
HISTORICAL_CALLER = "e654211a41a1c4cb48500c3a9f77eda644642e77"


# D39 (9.5.1): reviewed inputs changed since the 2026-10 POSIX correction. The SDK recovery route is re-pinned
# to the signed aggregate that already contains them, so it admits no difference at all; only the historical
# RUNTIME_POSIX_CORRECTION comparison still uses this list.
REVIEWED_RUNTIME_CHANGES = frozenset({
    "codex-agent-runtime-desktop/build.gradle.kts",
    "runtime/build-logic/build.gradle.kts",
    "runtime/build-logic/src/main/kotlin/RuntimeSourceTestVerification.kt",
    "runtime/build-logic/src/main/kotlin/codexagent.desktop-runtime.gradle.kts",
    # 9.5.4 batch (D35): metadata-owned controls changed by D1 and the 9.5.1 retirement (PROMOTED_LANES,
    # native_wrappers_required). They ride the same full-rebuild campaign as the Runtime inputs above.
    "ci/promote.py",
    "ci/validation_reuse.py",
    # S52: GitHub refusals become self-describing; documented rate limits retry, bounded.
    "ci/reuse.py",
    # D30 (S35): hang guards of the slow-consumer test raised from 5 s to 60 s; same assertion, test-only bytes.
    "codex-agent-core/src/jvmTest/kotlin/io/github/codex_agent_labs/codexagent/agent/CodexRuntimeEventTest.kt",
    # S49: wasmJsNodeTest tooling installed from our own sha512 lock instead of Kotlin's bundled install.
    "runtime/build.gradle.kts",
    "runtime/gradle/kotlin-js-store/wasm-tooling/package-lock.json",
    "runtime/gradle/kotlin-js-store/wasm-tooling/package.json",
    # S52: C-ABI native test races made deterministic (held callback; contract-shaped close step); test-only bytes.
    "codex-agent-runtime-desktop/src/nativeTest/kotlin/io/github/codex_agent_labs/codexagent/capi/"
    "CodexAgentCConversationDerivedFlowsTest.kt",
    "codex-agent-runtime-desktop/src/nativeTest/kotlin/io/github/codex_agent_labs/codexagent/capi/"
    "CodexAgentCLifecycleTest.kt",
    "codex-agent-runtime-desktop/src/nativeTest/kotlin/io/github/codex_agent_labs/codexagent/capi/"
    "CodexAgentCSuspendConversationOperationsTest.kt",
    # S67: kotlin-dsl resolves only from the Gradle Plugin Portal (exclusiveContent), so a Maven Central 429 on its
    # marker no longer fails plugin resolution; same plugin bytes from the same host.
    "runtime/build-logic/settings.gradle.kts",
    "gradle/build-logic/settings.gradle.kts",
    "settings.gradle.kts",
    # S84: the Kotlin/Native bootstrap reads Google's Maven Central mirror on a refused fetch and retries both,
    # bounded; the Git-pinned SHA-256 still decides which compiler and plugin bytes are accepted.
    "ci/products/toolchain_capture_bootstrap.py",
    # S88: a restarted app-server runtime is used only after the client has discarded the failed runtime's state
    # (authentication, conversations, turns, pending requests); the race failed S87's Contract fixture. Contract
    # binary inputs only, with two deterministic race tests.
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/agent/CodexAgentClient.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/agent/authentication/"
    "AgentAuthentication.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/agent/extensions/"
    "AgentPluginCatalog.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/agent/models/"
    "AgentResponseResolution.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/agent/models/"
    "BuiltInToolAvailability.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/appserver/client/"
    "AppServerConnection.kt",
    "codex-agent-core/src/commonMain/kotlin/io/github/codex_agent_labs/codexagent/appserver/protocol/serialization/"
    "AppServerProtocolHandling.kt",
    "codex-agent-core/src/jvmTest/kotlin/io/github/codex_agent_labs/codexagent/agent/CodexRuntimeFailureTest.kt",
    # S89: the macOS supervisor-compiler identity is the Xcode toolchain clang and the Darwin major, not the
    # /usr/bin/cc OS shim and the host Darwin point version (S88 lost macos-x64 to a macOS 26.6.1 -> 26.7.3 image
    # with the same Xcode); a refused verification names each differing tool. Linux and Windows are unchanged and
    # their profiles re-captured byte-identical.
    "ci/products/toolchain.py",
})
def _changed_paths(before, after):
    changed = set()
    for instance in before.keys() | after.keys():
        old = {record["relativePath"]: record for record in before.get(instance, [])}
        new = {record["relativePath"]: record for record in after.get(instance, [])}
        changed |= {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}
    return changed


def _without_reviewed(inventories):
    return {instance: [record for record in records if record["relativePath"] not in REVIEWED_RUNTIME_CHANGES]
            for instance, records in inventories.items()}


class RuntimeRecoveryAcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from products.inventory import regular_file_inventory
        cls.fixture = cls(methodName="runTest")
        cls.addClassCleanup(cls.fixture.doCleanups)
        cls.fixture._create_fixture()
        before = regular_file_inventory(cls.fixture.root, allow_empty=True)
        cls.addClassCleanup(lambda: cls.fixture.assertEqual(
            before, regular_file_inventory(cls.fixture.root, allow_empty=True)))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="runtime-recovery-acceptance-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Copy bytes, including Git objects: fault-injection tests must never
        # share writable files or metadata with the class fixture or each other.
        shutil.copytree(self.fixture.root, self.root, dirs_exist_ok=True)
        self.trusted, self.candidate = self.root / "trusted", self.root / "candidate"
        self.event_path = self.root / "event.json"
        for name in ("ci", "base", "correction", "product_correction", "reuse_correction",
                     "reviewed", "cache_correction", "activation", "merge"):
            setattr(self, name, getattr(self.fixture, name))
        values = copy.deepcopy({name: getattr(self.fixture, name) for name in
                                ("producer", "event", "environment", "run", "job", "tested", "pull")})
        for name, value in values.items():
            setattr(self, name, value)
        self.environment["GITHUB_EVENT_PATH"] = str(self.event_path)
        self.git(self.candidate, "remote", "set-url", "origin", str(self.trusted))
        self._patch_reviewed()

    def test_exact_cold_successor(self):
        root = HELPER.parents[3]
        self.assertEqual(('da26150aa62f02766f576f1869ebe45f5990ae2f', 'da26150aa62f02766f576f1869ebe45f5990ae2f'),
                         (recovery.SDK_FROZEN_REVISION, recovery.SDK_SELECTION_REVISION))
        self.git(root, "merge-base", "--is-ancestor", 'da26150aa62f02766f576f1869ebe45f5990ae2f', "HEAD")
        recovery._reviewed_scope(root, root, self.git(root, "rev-parse", "HEAD").strip())

    def test_sdk_selector_pin_matches_reviewed_historical_control_bytes(self):
        self.enterContext(mock.patch.multiple(recovery, SDK_FROZEN_REVISION='748466a65d5aa538a634f7c57242a8f1210d0c6a', SDK_SELECTION_REVISION='cd63929460f6ea5fdcaef76a54d5e11955cd4386'))
        root = HELPER.parents[3]
        self.assertEqual("cd63929460f6ea5fdcaef76a54d5e11955cd4386", recovery.SDK_SELECTION_REVISION)
        self.git(root, "merge-base", "--is-ancestor", HISTORICAL_CALLER, "HEAD")
        self.git(root, "merge-base", "--is-ancestor", recovery.SDK_SELECTION_REVISION, HISTORICAL_CALLER)
        self.assertEqual(recovery._blob(root, recovery.SDK_SELECTION_REVISION, recovery.SDK_SELECTOR),
                         recovery._blob(root, HISTORICAL_CALLER, recovery.SDK_SELECTOR))

    def test_runtime_posix_pin_matches_the_four_historical_binary_inputs(self):
        root = HELPER.parents[3]
        instances = tuple(recovery.PhaseInstanceId("runtime", target, "binary", target)
                          for target in ("linux-arm64", "linux-x64", "macos-arm64", "macos-x64"))
        self.assertEqual("43860b0b3acdb51d23c69b1a01df8716bd2257d1", recovery.RUNTIME_POSIX_CORRECTION)
        corrected = recovery._phase_git_inventories(root, recovery.RUNTIME_POSIX_CORRECTION, instances)
        current = recovery._phase_git_inventories(root, HISTORICAL_CALLER, instances)
        self.assertLessEqual(_changed_paths(corrected, current), REVIEWED_RUNTIME_CHANGES)
        self.assertEqual(_without_reviewed(corrected), _without_reviewed(current))

    def test_runtime_recovery_stops_before_phase10_sdk_and_legacy_builds(self):
        source = expand((HELPER.parents[3] / '.github/workflows/product-validation.yml').read_text())
        for name in ('contract-phase10-pgp-authority', 'contract-phase10-maven',
                     'contract-phase10-output-record', 'runtime-phase10-maven',
                     'android', 'apple', 'sdk-native-wrappers', 'sdk-inputs',  # 9.5.1 retired 'product'
                     'sdk-ios-binary-plan', 'sdk-plan', 'sdk-parity'):
            with self.subTest(job=name):
                job = workflow_job(source, name)
                condition = re.search(r'^    if: (.*?)(?=^    [a-z][a-z-]*:)',
                                      job, re.MULTILINE | re.DOTALL).group(1)
                condition = ' '.join(condition.removeprefix('>-').split())
                if name == 'sdk-parity':
                    selected = 'fromJSON(inputs.fullReuseAcceptanceOnly && toJSON(needs.sdk-completion-full-reuse) || toJSON(needs.sdk-completion))'
                    self.assertIn(selected, condition)
                    condition = condition.replace(selected, 'needs.sdk-completion')
                    prefix = ("(!inputs.fullReuseAcceptanceOnly || (needs.plan.result == 'success' && "
                              "inputs.reuseCompletedParity && needs.sdk-completion.result == 'success' && "
                              "needs.sdk-completion.outputs.complete == 'true' && "
                              "needs.sdk-completion.outputs.phase_count == '62' && "
                              "needs.sdk-completion.outputs.full_reuse == 'true')) && ")
                    self.assertTrue(condition.startswith(prefix), condition)
                    condition = condition.removeprefix(prefix)
                else:
                    wrapper = re.fullmatch(re.escape(EXPANDED) + r" && \(\s*(.*?)\s*\)", condition)
                    self.assertIsNotNone(wrapper, condition)
                    condition = wrapper[1]
                if name == 'sdk-ios-binary-plan':
                    prefix = ("!(inputs.sdkRecoveryOnly && "
                              "needs.plan.outputs.native_resume_ready == 'true' && "
                              "needs.plan.outputs.native_resume_full_reuse == 'true') && ")
                    condition = ' '.join(condition.removeprefix('>-').split())
                    self.assertTrue(condition.startswith(prefix), condition)
                    condition = condition.removeprefix(prefix)
                self.assertRegex(condition, r"^(?:>-\s*|')?!inputs\.runtimeRecoveryOnly &&")
        for wave in range(1, 5):
            worker = workflow_job(source, f'runtime-workers-{wave}')
            self.assertNotIn('!inputs.runtimeRecoveryOnly', worker)
            self.assertIn("runtime_workers_required == 'true'", worker)
            self.assertIn('build-key: ${{ matrix.buildKey }}', worker)

    def test_historical_sdk_caller_reuses_its_signed_runtime_without_requalification(self):
        self.enterContext(mock.patch.multiple(recovery, SDK_FROZEN_REVISION='748466a65d5aa538a634f7c57242a8f1210d0c6a', SDK_SELECTION_REVISION='cd63929460f6ea5fdcaef76a54d5e11955cd4386'))
        root = HELPER.parents[3]
        caller = recovery._blob(root, HISTORICAL_CALLER, recovery.CI).decode()
        self.assertIn('runtimeRecoveryOnly: false\n' + recovery.SDK_RECOVERY_CALLER.decode(), caller)
        self.assertIn('      fullReuseAcceptanceOnly: false\n', caller)
        self.assertIn('runtimeAggregateRequalification: false', caller)
        self.assertNotIn('runtimeNativeHandoffRecovery:', caller)
        locator, = re.findall(r"^      runtimeAggregateHandoffRecovery: '(.*)'$", caller, re.MULTILINE)
        locator = json.loads(locator)
        self.assertEqual(16853500809, locator['artifactId'])
        self.assertEqual('sha256:ce7e6ff30dadd2f984f1721c4e31a6ce177825217a224a4b7baf259dfa683011',
                         locator['artifactSha256'])
        self.assertEqual('7d380a87d16f84c738110b61d720e1ee929ee14e', locator['trustedWorkflowSha'])
        self.assertEqual('748466a65d5aa538a634f7c57242a8f1210d0c6a', recovery.SDK_FROZEN_REVISION)
        self.assertEqual('80e6ddd8c4167e11cdd5314e56c6473c5a6618cb', locator['originalProducer']['commit'])
        self.git(root, 'merge-base', '--is-ancestor', recovery.SDK_FROZEN_REVISION, HISTORICAL_CALLER)
        # The signed Runtime was built by the tested merge of this ancestor, with the same tree.
        signed_head = '748466a65d5aa538a634f7c57242a8f1210d0c6a'
        self.git(root, 'merge-base', '--is-ancestor', signed_head, HISTORICAL_CALLER)
        self.assertEqual(locator['originalProducer']['tree'],
                         self.git(root, 'rev-parse', signed_head + '^{tree}').strip())
        instances = tuple(p for p in recovery.PHASE_INSTANCE_IDS if p.product != 'sdk')
        frozen = recovery._phase_git_inventories(root, recovery.SDK_FROZEN_REVISION, instances)
        self.assertEqual(50, len(instances))
        current = recovery._phase_git_inventories(root, HISTORICAL_CALLER, instances)
        self.assertEqual(recovery._phase_git_inventories(root, signed_head, instances), current)
        self.assertEqual(signed_head, recovery.SDK_FROZEN_REVISION)
        self.assertEqual(frozen, current)

    def test_cold_product_tree_cannot_replay_the_s95_handoff(self):
        self.enterContext(mock.patch.multiple(recovery, SDK_FROZEN_REVISION='748466a65d5aa538a634f7c57242a8f1210d0c6a', SDK_SELECTION_REVISION='cd63929460f6ea5fdcaef76a54d5e11955cd4386'))
        root = HELPER.parents[3]
        # Include the staged candidate in pre-commit rehearsals. Hosted CI sees the committed tree.
        shadow = self.root / "cold"
        self.git(self.root, "clone", "--quiet", "--shared", "--no-checkout", str(root), str(shadow))
        snapshot = 'da26150aa62f02766f576f1869ebe45f5990ae2f'
        self.git(shadow, "read-tree", snapshot)
        caller = recovery._blob(shadow, snapshot, recovery.CI).decode()
        empty = "      runtimeAggregateHandoffRecovery: ''"
        prefix = "      runtimeAggregateHandoffRecovery:"
        self.assertEqual([empty], [line for line in caller.splitlines() if line.startswith(prefix)])
        self.assertIn(recovery.SDK_RECOVERY_CALLER.decode(), caller.splitlines())
        old, = [line for line in recovery._blob(root, HISTORICAL_CALLER, recovery.CI).decode().splitlines()
                if line.startswith(prefix)]
        self.assertIn('"artifactId":16853500809', old)

        # Try to authorize the actual product tree with the old locator.
        self.write(shadow, recovery.CI, caller.replace(empty, old))
        self.git(shadow, "add", "--", recovery.CI)
        replay = self.git(shadow, "write-tree").strip()
        with self.assertRaisesRegex(ValueError, "modes, symlinks or deletions"):
            recovery._reviewed_scope(shadow, root, replay)

        # The root verification file moved. Reinstate its old location in the
        # private index to exercise the two independent checks behind that guard.
        self.git(shadow, "restore", "--source=" + HISTORICAL_CALLER, "--staged", "--",
                 ".github/actions/run-ci-lane/root-configuration-verification-metadata.xml")
        replay = self.git(shadow, "write-tree").strip()
        with self.assertRaisesRegex(ValueError, "selector differs from independently reviewed authority"):
            recovery._reviewed_scope(shadow, root, replay)

        # Even reinstating the reviewed selector cannot cover new product bytes.
        self.git(shadow, "restore", "--source=" + HISTORICAL_CALLER, "--staged", "--", recovery.SDK_SELECTOR)
        replay = self.git(shadow, "write-tree").strip()
        with self.assertRaisesRegex(ValueError, "SDK recovery changes frozen product inputs"):
            recovery._reviewed_scope(shadow, root, replay)

    def test_runtime_recovery_skips_all_sdk_jobs_even_with_successful_runtime(self):
        source = (HELPER.parents[3] / '.github/workflows/product-validation.yml').read_text()
        jobs = re.findall(r'^  (sdk-[a-z0-9-]+):\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)',
                          source, re.MULTILINE | re.DOTALL)
        # Native validation election now runs in sdk-ios-packages.
        # D70 added 3 workers x 2 repeats x (selector, worker).
        family_checks = {"sdk-family-" + part for part in ("decision", "javascript", "native", "ios", "core", "join")}
        family_checks.update({"sdk-ios-package-early", "sdk-csharp-binary-early"})
        self.assertTrue(family_checks <= {name for name, _ in jobs})
        self.assertEqual(81 + len(family_checks), len(jobs))
        self.assertTrue({"sdk-checkpoint-4", "sdk-checkpoint-6", "sdk-checkpoint-7",
                         "sdk-checkpoint-8", "sdk-checkpoint-9", "sdk-checkpoint-10"}
                        <= {name for name, _ in jobs})
        for name, job in jobs:
            with self.subTest(job=name):
                condition = re.search(r'^    if: (.*?)(?=^    [a-z][a-z-]*:)',
                                      job, re.MULTILINE | re.DOTALL).group(1)
                expression = ' '.join(condition.removeprefix('>-').split())
                expression = expression.replace('inputs.fullReuseAcceptanceOnly', 'False')
                expression = expression.replace('inputs.runtimeRecoveryOnly', 'True')
                expression = expression.replace('inputs.sdkCheckpoints', 'True')
                expression = expression.replace('inputs.sdkRecoveryOnly', 'False')
                expression = expression.replace('inputs.runtimeAggregateRequalification', 'False')
                expression = expression.replace('needs.*.result', "['success', 'skipped']")
                expression = re.sub(r'needs\.([a-z0-9-]+)\.(result|outputs\.[a-z0-9_]+)',
                    lambda m: repr(('skipped' if m[2] == 'result' else '') if m[1].startswith('sdk-')
                                   else ('success' if m[2] == 'result' else 'true')), expression)
                expression = expression.replace('github.event_name', "'pull_request'")
                expression = re.sub(r'!(?!=)', 'not ', expression).replace('&&', 'and').replace('||', 'or')
                self.assertFalse(eval(expression, {'__builtins__': {},
                    'always': lambda: True, 'cancelled': lambda: False,
                    'contains': lambda values, value: value in values}))

    def test_current_full_caller_preserves_historical_transport_assertions(self):
        root = Path(__file__).resolve().parents[2]
        caller = (root / '.github/workflows/ci.yml').read_bytes()
        self.assertIn(b'trustedWorkflowSha: ${{ inputs.trustedWorkflowSha }}', caller)
        self.assertEqual(caller, recovery._activated_ci(caller, "b" * 40))
        for name in (b'trustedWorkflowSha', b'trustedSourceSha'):
            anchor = b'      runtimeRecoveryOnly: false\n'
            self.assertEqual(1, caller.count(anchor))
            invalid = caller.replace(anchor, anchor + b'      ' + name + b': ' + b'a' * 40 + b'\n')
            self.assertNotEqual(caller, invalid)
            with self.subTest(name=name), self.assertRaises(ValueError):
                recovery._activated_ci(invalid, "b" * 40)

    def test_protected_caller_is_hash_free_and_cannot_choose_source(self):
        source = (b"    uses: codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@"
                  + b"a" * 40 + b"\n      trustedWorkflowSha: " + b"a" * 40 + b"\n")
        expected = b"    uses: codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority\n"
        self.assertEqual(expected, recovery._activated_ci(source, "b" * 40))
        self.assertEqual(expected, recovery._activated_ci(expected, "c" * 40))
        for invalid in (source + source, expected + b"      trustedWorkflowSha: " + b"a" * 40 + b"\n",
                        expected + b"      trustedWorkflowSha: ${{ inputs.sha }}\n",
                        expected + b"      trustedSourceSha: " + b"a" * 40 + b"\n",
                        expected.replace(b"reuse-authority", b"main"),
                        expected.replace(b"reuse-authority", b"${{ inputs.sha }}")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                recovery._activated_ci(invalid, "b" * 40)

    def test_scoped_recovery_cannot_pass_the_final_merge_gate(self):
        for repository in (self.trusted, self.candidate):
            self.assertEqual("false", self.git(repository, "config", "--get", "maintenance.auto").strip())
            self.assertEqual("0", self.git(repository, "config", "--get", "gc.auto").strip())
        root = Path(__file__).resolve().parents[2]
        workflow = (root / '.github/workflows/product-validation.yml').read_text()
        self.assertIn("!inputs.runtimeRecoveryOnly", workflow_job(workflow, "consumers"))
        gate = workflow_job(workflow, 'merge-gate')
        step = re.split(r'(?=^      - )', gate, flags=re.MULTILINE)[1]
        result = subprocess.run(['bash', '-c', shell(step)],
            env={**os.environ, 'RECOVERY_ONLY': 'true'}, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn('does not satisfy full-current-head acceptance', result.stderr)
        caller = (root / '.github/workflows/ci.yml').read_text()
        self.assertIn('test "$FULL_ACCEPTANCE_CURRENT" = true', caller)

    def _create_fixture(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="runtime-recovery-acceptance-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.trusted = self.root / "trusted"
        self.trusted.mkdir()
        self.git(self.trusted, "init", "--quiet")
        self.git(self.trusted, "config", "core.autocrlf", "false")
        self.git(self.trusted, "config", "gc.auto", "0")
        self.ci = (
            "permissions: read\n    uses: codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@"
            + recovery.BASELINE_WORKFLOW + "\n      trustedWorkflowSha: " + recovery.BASELINE_WORKFLOW + "\n"
        )
        files = {
            recovery.CI: self.ci, ".github/workflows/product-validation.yml": "name: original\n",
            SELECTOR: '[\n    "ci/runtime_candidate_transport.py",\n]\n',
            ".github/actions/prepare-runtime-signing/action.yml": "original action\n",
            "ci/tests/test_prepare_runtime_signing_action.py": "original test\n",
            "ci/runtime_preparation_capture.py": "original inline capture\n",
            "ci/tests/test_runtime_preparation_capture.py": "original capture test\n",
            "ci/runtime_prepared_release.py": "original redundant forwarding\n",
            "ci/tests/test_runtime_prepared_release.py": "original forwarding test\n",
            "ci/runtime_original_ci.py": "original raw provenance capture\n",
            "ci/tests/test_runtime_aggregate_original_ci.py": "original provenance tests\n",
            "ci/runtime_aggregate_release.py": "original aggregate signer\n",
            "ci/tests/test_runtime_aggregate_release.py": "original aggregate signer tests\n",
            "ci/products/runtime_aggregate_handoff.py": "original raw provenance reader\n",
            "ci/tests/test_runtime_aggregate_handoff.py": "original aggregate reader tests\n",
            "ci/tests/test_runtime_native_attestation_workflow.py": "original native signer pin\n",
            "ci/tests/test_runtime_aggregate_attestation_workflow.py": "original aggregate signer pin\n",
            "runtime/product.txt": "unchanged product\n",
        }
        for name, contents in files.items():
            self.write(self.trusted, name, contents)
        for name in recovery.PRODUCT_CORRECTION_FILES:
            self.write(self.trusted, name, "original metadata verifier\n")
        for name in recovery.REUSE_FIXED_FILES - recovery.REUSE_NEW_FILES:
            if name != SELECTOR:
                self.write(self.trusted, name, "original reuse control\n")
        for name in recovery.CACHE_FIXED_FILES - recovery.CACHE_NEW_FILES:
            if not (self.trusted / name).exists():
                self.write(self.trusted, name, "original cache control\n")
        self.base = self.commit(self.trusted, "baseline")
        self.producer = dict(recovery.BASELINE_PRODUCER,
            tree=self.git(self.trusted, "rev-parse", "HEAD^{tree}").strip())
        self.write(self.trusted, ".github/actions/prepare-runtime-signing/action.yml", "reviewed correction\n")
        self.write(self.trusted, "ci/tests/test_prepare_runtime_signing_action.py", "reviewed composition test\n")
        self.correction = self.commit(self.trusted, "fixed action")
        for name in recovery.PRODUCT_CORRECTION_FILES:
            self.write(self.trusted, name, "fixed reviewed metadata verifier\n")
        self.product_correction = self.commit(self.trusted, "fixed metadata verifier")
        for name in recovery.REUSE_FIXED_FILES | (recovery.REFERENCE_TRANSPORT_FILES & recovery.REUSE_NEW_FILES):
            self.write(self.trusted, name, "fixed reviewed reuse control\n")
        self.reuse_correction = self.commit(self.trusted, "fixed reuse controls")
        for name in recovery.NEW_FILES - recovery.REUSE_NEW_FILES:
            self.write(self.trusted, name, "reviewed control\n")
        self.write(self.trusted, ".github/workflows/product-validation.yml", "name: reviewed recovery\n")
        for name in ("ci/runtime_preparation_capture.py", "ci/tests/test_runtime_preparation_capture.py",
                     "ci/runtime_prepared_release.py", "ci/tests/test_runtime_prepared_release.py",
                     "ci/runtime_original_ci.py", "ci/tests/test_runtime_aggregate_original_ci.py",
                     "ci/runtime_aggregate_release.py", "ci/tests/test_runtime_aggregate_release.py",
                     "ci/products/runtime_aggregate_handoff.py", "ci/tests/test_runtime_aggregate_handoff.py",
                     "ci/tests/test_runtime_native_attestation_workflow.py",
                     "ci/tests/test_runtime_aggregate_attestation_workflow.py"):
            self.write(self.trusted, name, "reviewed streaming control\n")
        self.reviewed = self.commit(self.trusted, "reviewed recovery")
        for name in recovery.CACHE_FIXED_FILES:
            self.write(self.trusted, name, "fixed independently reviewed cache control\n")
        self.cache_correction = self.commit(self.trusted, "fixed cache controls")
        self.reviewed = self.cache_correction
        self.candidate = self.root / "candidate"
        self.git(self.root, "clone", "--quiet", "--local", str(self.trusted), str(self.candidate))
        self.write(self.candidate, recovery.CI,
            recovery._activated_ci(self.ci.encode(), self.reviewed).decode())
        self.activation = self.commit(self.candidate, "literal caller activation")
        self.make_merge()
        self.event_path = self.root / "event.json"
        repository = {"full_name": self.producer["repository"], "fork": False}
        self.event = {"action": "labeled", "number": 31, "label": {"name": "ci:remote-final"},
            "repository": repository, "pull_request": {"number": 31, "draft": False,
                "labels": [{"name": "merge-ready"}, {"name": "ci:remote-final"}],
                "base": {"sha": self.base, "repo": repository},
                "head": {"sha": self.activation, "repo": repository}}}
        self.environment = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": repository["full_name"],
            "GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": self.merge,
            "GITHUB_REF": "refs/pull/31/merge", "GITHUB_EVENT_PATH": str(self.event_path)}
        self.run = {"id": self.producer["runId"], "run_attempt": self.producer["runAttempt"],
            "path": self.producer["workflowPath"], "head_branch": "merged-anchor",
            "event": "pull_request", "repository": repository, "head_repository": repository,
            "head_sha": "d" * 40, "status": "completed", "conclusion": "failure",
            # GitHub drops the live association once the anchor's PR is merged.
            "pull_requests": [],
            "referenced_workflows": [{"path": repository["full_name"]
                + "/.github/workflows/product-validation.yml@" + recovery.BASELINE_WORKFLOW,
                "sha": recovery.BASELINE_WORKFLOW}]}
        self.job = {"id": recovery.BASELINE_JOB, "name": recovery.JOB_NAME,
            "run_id": self.producer["runId"], "head_sha": self.run["head_sha"],
            "status": "completed", "conclusion": "success"}
        self.tested = {"sha": self.producer["commit"], "tree": {"sha": self.producer["tree"]},
            "parents": [{"sha": "b" * 40}, {"sha": "d" * 40}]}
        self.pull = {"number": self.producer["pullRequest"], "state": "closed", "merged": True,
            "merge_commit_sha": "e" * 40,
            "head": {"sha": "d" * 40, "ref": "merged-anchor", "repo": repository},
            "base": {"ref": "main", "repo": repository}}

    def _patch_reviewed(self):
        for attribute, value in (("BASELINE_PRODUCER", self.producer), ("BASELINE_TREE", self.producer["tree"]),
                                 ("CORRECTION_REVISION", self.correction),
                                 ("PRODUCT_CORRECTION_REVISION", self.product_correction),
                                 ("REUSE_CONTROL_REVISION", self.reuse_correction),
                                 ("REFERENCE_TRANSPORT_REVISION", self.reviewed),
                                 ("CACHE_CONTROL_REVISION", self.cache_correction),
                                 ("__file__", str(self.trusted / recovery.HELPER))):
            patcher = mock.patch.object(recovery, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, root, *arguments):
        # Keep fixture writes synchronous, including the separately cloned repo.
        result = subprocess.run(["git", "-c", "maintenance.auto=false", "-c", "gc.auto=0", *arguments], cwd=root, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return result.stdout.decode()

    def write(self, root, name, contents):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def commit(self, root, message):
        self.git(root, "add", ".")
        self.git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--quiet", "-m", message)
        return self.git(root, "rev-parse", "HEAD").strip()

    def make_merge(self):
        tree = self.git(self.candidate, "rev-parse", "HEAD^{tree}").strip()
        self.merge = self.git(self.candidate, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit-tree", tree, "-p", self.base, "-p", self.activation, "-m", "synthetic tested merge").strip()
        self.git(self.candidate, "checkout", "--quiet", "--detach", self.merge)

    def verify(self, *, event=None, environment=None, job=None, run=None,
               publisher=None, source=None, pull=None):
        self.event_path.write_text(json.dumps(self.event if event is None else event), encoding="utf-8")
        old_run = self.run if run is None else run
        old_pull = self.pull if pull is None else pull

        def pulls(url, token):
            self.assertEqual("synthetic-token", token)
            self.assertTrue(url.endswith("/commits/" + "d" * 40 + "/pulls"), url)
            return [copy.deepcopy(old_pull)]

        def api(url, token):
            self.assertEqual("synthetic-token", token)
            if url.endswith(f"/pulls/{self.producer['pullRequest']}"):
                return copy.deepcopy(old_pull)
            if "/compare/" in url:
                ancestor = {"sha": url.rpartition("/compare/")[2].partition("...")[0]}
                return {"base_commit": ancestor, "merge_base_commit": ancestor,
                        "behind_by": 0, "status": "ahead"}
            if url.endswith(f"/attempts/{self.producer['runAttempt']}"):
                return copy.deepcopy(old_run)
            self.assertTrue(url.endswith("/git/commits/" + self.producer["commit"]), url)
            return copy.deepcopy(self.tested)

        with mock.patch.object(recovery.products, "api_json", side_effect=api), \
                mock.patch.object(recovery.products, "_api_json_array", side_effect=pulls), \
                mock.patch.object(recovery.products, "paginated_items",
                    return_value=[self.job if job is None else job]):
            return recovery.verify_recovery_acceptance(self.candidate, publisher or self.reviewed,
                token="synthetic-token", environ=self.environment if environment is None else environment,
                trusted_source_sha=source)

    def test_native_publisher_is_not_substituted_for_approved_source(self):
        result = self.verify(publisher="e" * 40, source=self.reviewed)
        self.assertEqual("e" * 40, result["executing_workflow_sha"])
        self.assertEqual(self.reviewed, result["reviewed_source_sha"])
        self.assertFalse(result["full_acceptance_current"])
        with self.assertRaisesRegex(ValueError, "clean pinned source"):
            self.verify(publisher="e" * 40, source=self.base)

    def change_candidate(self, path, contents):
        self.git(self.candidate, "checkout", "--quiet", "--detach", self.activation)
        self.write(self.candidate, path, contents)
        self.activation = self.commit(self.candidate, "unreviewed change")
        self.make_merge()
        self.event["pull_request"]["head"]["sha"] = self.activation
        self.environment["GITHUB_SHA"] = self.merge

    def sdk_mode(self, *, product_change=False, sdk_change=False, executable_mode=None,
                 aggregate_correction=None, runtime_recovery=False, posix_correction=None):
        # Real Git trees exercise the shared inventory policy; API identities
        # remain explicit fixtures, never genuine hosted acceptance evidence.
        self.git(self.trusted, "checkout", "--quiet", "--detach", self.reviewed)
        self.write(self.trusted, recovery.SDK_REGISTRY,
            (HELPER.parents[3] / recovery.SDK_REGISTRY).read_text())
        if executable_mode is not None:
            self.write(self.trusted, "ci/run-lane.sh", "#!/bin/sh\n# original tooling producer\n")
            (self.trusted / "ci/run-lane.sh").chmod(0o755)
        if aggregate_correction is not None:
            self.write(self.trusted, "ci/products/sdk_maven.py", "original Maven writer\n")
        posix = "codex-agent-runtime-desktop/native/include/codex_desktop_posix.h"
        if posix_correction is not None:
            self.write(self.trusted, posix, "original POSIX permission helper\n")
        frozen = self.commit(self.trusted, "frozen SDK registry and product inputs")
        if posix_correction is not None:
            self.write(self.trusted, posix, "reviewed idempotent permission helper\n")
            correction = self.commit(self.trusted, "independently reviewed POSIX correction")
            patcher = mock.patch.object(recovery, "RUNTIME_POSIX_CORRECTION", correction, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
            if posix_correction == "unreviewed":
                self.write(self.trusted, posix, "different unreviewed permission helper\n")
        if aggregate_correction is not None:
            self.write(self.trusted, "ci/products/sdk_maven.py", "reviewed canonical Maven writer\n")
            correction = self.commit(self.trusted, "independently reviewed aggregate correction")
            patcher = mock.patch.object(recovery, "SDK_AGGREGATE_CORRECTION", correction)
            patcher.start()
            self.addCleanup(patcher.stop)
            if aggregate_correction == "unreviewed":
                self.write(self.trusted, "ci/products/sdk_maven.py", "another unreviewed writer\n")
        if executable_mode is not None:
            self.write(self.trusted, "ci/run-lane.sh", "#!/bin/sh\n# reviewed tooling producer\n")
            (self.trusted / "ci/run-lane.sh").chmod(executable_mode)
        self.write(self.trusted, recovery.CI, self.ci + (
            "      runtimeRecoveryOnly: true\n      sdkRecoveryOnly: false\n" if runtime_recovery else
            "      runtimeRecoveryOnly: false\n      sdkRecoveryOnly: true\n"))
        self.write(self.trusted, ".github/actions/run-ci-lane/sdk-current-control.py", "reviewed control-only continuation\n")
        if product_change:
            self.write(self.trusted, "runtime/product.txt", "changed product\n")
        if sdk_change:
            self.write(self.trusted, "ci/products/sdk_archive.py", "# reviewed SDK-only archive validation\n")
        self.reviewed = self.commit(self.trusted, "reviewed SDK continuation")
        for name, value in (("SDK_FROZEN_REVISION", frozen), ("SDK_SELECTION_REVISION", frozen)):
            patcher = mock.patch.object(recovery, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.git(self.candidate, "fetch", "--quiet", str(self.trusted), self.reviewed)
        self.git(self.candidate, "checkout", "--quiet", "--detach", self.reviewed)
        caller = self.git(self.trusted, "show", f"{self.reviewed}:{recovery.CI}")
        self.write(self.candidate, recovery.CI, recovery._activated_ci(caller.encode(), self.reviewed).decode())
        self.activation = self.commit(self.candidate, "activate exact reviewed SDK source")
        self.make_merge()
        self.event["pull_request"]["head"]["sha"] = self.activation
        self.environment["GITHUB_SHA"] = self.merge

    def test_sdk_continuation_admits_only_exact_frozen_inputs_and_never_full_acceptance(self):
        self.sdk_mode()
        with mock.patch.object(recovery, "_phase_git_inventories", wraps=recovery._phase_git_inventories) as inventory:
            result = self.verify()
        instances = tuple(instance for instance in recovery.PHASE_INSTANCE_IDS if instance.product != "sdk")
        self.assertEqual(50, len(instances))
        self.assertEqual(2, inventory.call_count)
        inventory.assert_has_calls([
            mock.call(self.trusted, recovery.SDK_FROZEN_REVISION, instances),
            mock.call(self.trusted, self.reviewed, instances),
        ])
        self.assertTrue(result["recovery_control_admitted"])
        self.assertFalse(result["full_acceptance_current"])
        self.assertEqual(self.producer, result["historical_acceptance_producer"])

    def test_sdk_reviewed_product_input_change_is_rejected(self):
        self.sdk_mode(product_change=True)
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_runtime_posix_mode_admits_exact_correction_without_claiming_acceptance(self):
        self.sdk_mode(runtime_recovery=True, posix_correction="reviewed")
        result = self.verify()
        self.assertTrue(result["recovery_control_admitted"])
        self.assertFalse(result["full_acceptance_current"])
        self.assertEqual(self.producer, result["historical_acceptance_producer"])

    def test_runtime_posix_mode_rejects_other_runtime_inputs(self):
        self.sdk_mode(runtime_recovery=True, posix_correction="reviewed", product_change=True)
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_runtime_posix_mode_rejects_unreviewed_header(self):
        self.sdk_mode(runtime_recovery=True, posix_correction="unreviewed")
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_sdk_mode_still_rejects_even_reviewed_posix_correction(self):
        self.sdk_mode(posix_correction="reviewed")
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_reviewed_aggregate_correction_preserves_historical_only_acceptance(self):
        self.sdk_mode(aggregate_correction="reviewed")
        result = self.verify()
        self.assertTrue(result["recovery_control_admitted"])
        self.assertFalse(result["full_acceptance_current"])
        self.assertEqual(self.producer, result["historical_acceptance_producer"])

    def test_aggregate_exception_rejects_unreviewed_writer(self):
        self.sdk_mode(aggregate_correction="unreviewed")
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_aggregate_exception_does_not_admit_other_product_changes(self):
        self.sdk_mode(aggregate_correction="reviewed", product_change=True)
        with self.assertRaisesRegex(ValueError, "changes frozen product inputs"):
            self.verify()

    def test_sdk_tooling_producer_preserves_existing_executable_mode(self):
        self.sdk_mode(executable_mode=0o755)
        self.assertTrue(self.verify()["recovery_control_admitted"])

    def test_sdk_tooling_producer_mode_change_is_rejected(self):
        self.sdk_mode(executable_mode=0o644)
        with self.assertRaisesRegex(ValueError, "modes, symlinks or deletions"):
            self.verify()

    def test_reviewed_sdk_input_change_does_not_claim_current_sdk_acceptance(self):
        self.sdk_mode(sdk_change=True)
        result = self.verify()
        self.assertTrue(result["recovery_control_admitted"])
        self.assertFalse(result["full_acceptance_current"])
        self.assertEqual(self.producer, result["historical_acceptance_producer"])

    def test_only_reviewed_owner_pull_requests_may_continue(self):
        self.sdk_mode()
        for number, accepted in ((40, True), (41, False), (True, False), (None, False)):
            event = copy.deepcopy(self.event)
            event["number"] = event["pull_request"]["number"] = number
            environment = dict(self.environment, GITHUB_REF=f"refs/pull/{number}/merge")
            if accepted:
                self.assertTrue(self.verify(event=event, environment=environment)["recovery_control_admitted"])
            else:
                with self.subTest(number=number), self.assertRaisesRegex(ValueError, "not a reviewed owner"):
                    self.verify(event=event, environment=environment)

    def test_sdk_control_tree_mismatch_and_unauthorized_event_are_rejected(self):
        self.sdk_mode()
        with self.assertRaisesRegex(ValueError, "same-repository PR"):
            self.verify(environment=dict(self.environment, GITHUB_EVENT_NAME="workflow_dispatch"))
        unauthorized = copy.deepcopy(self.event)
        unauthorized["action"] = "synchronize"
        unauthorized.pop("label")
        unauthorized["pull_request"]["labels"] = []
        with self.assertRaisesRegex(ValueError, "not authorized"):
            self.verify(event=unauthorized)
        self.change_candidate(".github/actions/run-ci-lane/sdk-current-control.py", "candidate self-authorized change\n")
        with self.assertRaisesRegex(ValueError, "independently reviewed control tree"):
            self.verify()

    def test_prior_green_job_admits_only_reviewed_recovery_and_preserves_historical_identity(self):
        result = self.verify()
        self.assertTrue(result["recovery_control_admitted"])
        self.assertFalse(result["full_acceptance_current"])
        self.assertEqual(self.producer, result["historical_acceptance_producer"])
        self.assertEqual(recovery.BASELINE_JOB, result["historical_acceptance_job_id"])
        self.assertEqual(recovery.BASELINE_WORKFLOW, result["historical_acceptance_workflow_sha"])

    def test_unreviewed_product_action_selector_and_caller_changes_are_rejected(self):
        for path in ("runtime/product.txt", ".github/actions/prepare-runtime-signing/action.yml",
                     "ci/products/aggregate.py", SELECTOR, recovery.CI,
                     ".github/actions/hydrated-evidence-cache/cache.mjs", "ci/hydrated_evidence.py"):
            with self.subTest(path=path):
                original = (self.candidate / path).read_text()
                self.change_candidate(path, original + "unreviewed\n")
                with self.assertRaises(ValueError):
                    self.verify()
                self.change_candidate(path, original)

    def test_reviewed_revision_still_rejects_changed_product_correction_selector_and_mode(self):
        for path in ("runtime/product.txt", ".github/actions/prepare-runtime-signing/action.yml",
                     "ci/products/aggregate.py", "ci/products/verified_evidence.py",
                     "ci/runtime_reference_archive.py", "ci/tests/test_reference_archive_download.py",
                     SELECTOR, recovery.HELPER):
            with self.subTest(path=path):
                original = self.reviewed
                self.git(self.trusted, "checkout", "--quiet", "--detach", original)
                if path == recovery.HELPER:
                    (self.trusted / path).chmod(0o755)
                else:
                    self.write(self.trusted, path, (self.trusted / path).read_text() + "not admissible\n")
                self.reviewed = self.commit(self.trusted, "inadmissible reviewed delta")
                with self.assertRaises(ValueError):
                    self.verify()
                self.git(self.trusted, "checkout", "--quiet", "--detach", original)
                self.reviewed = original

    def test_wrong_failed_job_workflow_and_dispatch_are_rejected(self):
        for job in (dict(self.job, id=1), dict(self.job, conclusion="failure"), dict(self.job, status="in_progress")):
            with self.subTest(job=job):
                with self.assertRaises(ValueError):
                    self.verify(job=job)
        run = copy.deepcopy(self.run)
        run["referenced_workflows"][0]["sha"] = "a" * 40
        with self.assertRaises(ValueError):
            self.verify(run=run)
        for changed in (dict(self.pull, merged=False), dict(self.pull, number=31),
                        dict(self.pull, head=dict(self.pull["head"], ref="another-branch"))):
            with self.subTest(pull=changed):
                with self.assertRaises(ValueError):
                    self.verify(pull=changed)
        with self.assertRaises(ValueError):
            self.verify(environment=dict(self.environment, GITHUB_EVENT_NAME="workflow_dispatch"))


if __name__ == "__main__":
    unittest.main()
