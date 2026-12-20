"""Synthetic signed-tooling discovery checks; never hosted execution acceptance."""

import io
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock

from ci import tooling_discovery
from ci.products.inventory import load_canonical_json_bytes, sha256_bytes
from ci.tests import association_fixture
from ci.tests import test_tooling_capture as capture_fixture


TOKEN = "not-a-real-token"
WORKFLOW_PIN = "c" * 40


class ToolingMetadataRotationTest(unittest.TestCase):
    def test_protected_parent_rotation_preserves_tooling_and_rejects_other_authority(self):
        with tempfile.TemporaryDirectory(prefix='tooling-publisher-rotation-') as temporary:
            repository = Path(temporary)

            def git(*arguments):
                return subprocess.run(['git', *arguments], cwd=repository, check=True,
                                      capture_output=True, text=True).stdout.strip()

            def commit(path, contents):
                target = repository / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(contents)
                git('add', path)
                git('commit', '-qm', 'synthetic publisher fixture')
                return git('rev-parse', 'HEAD')

            git('init', '-q')
            git('config', 'user.name', 'Tooling fixture')
            git('config', 'user.email', 'tooling-fixture@example.invalid')
            commit('.github/workflows/product-validation.yml', 'name: unchanged executable fixture\n')
            original = commit('.github/workflows/contract-validation.yml', 'name: unchanged child fixture\n')
            producer = {'repository': 'codex-agent-labs/codex-agent', 'workflowPath': '.github/workflows/ci.yml',
                        'commit': original, 'tree': git('rev-parse', 'HEAD^{tree}'), 'event': 'pull_request',
                        'runId': 7, 'runAttempt': 1, 'pullRequest': 31}
            commit('.reuse/approvals.json', '{"syntheticApproval":true}\n')
            commit('.reuse/workflow-publication.json', '{"syntheticPublication":true}\n')
            current = commit('.reuse/completed-reuse.json', '{"syntheticConsumerPolicy":true}\n')
            changed_parent = commit('.github/workflows/product-validation.yml', 'name: changed orchestration fixture\n')
            changed_sdk = commit('.github/workflows/sdk-validation.yml', 'name: changed downstream SDK fixture\n')
            changed_parity = commit('.github/workflows/sdk-binding-parity.yml', 'name: changed downstream parity fixture\n')
            changed_pins = commit('.reuse/pinned-reads/manifest.json', '{"syntheticPinnedReads":true}\n')
            changed_runtime_review = commit('.reuse/reviewed-runtime-source-checks.json', '{"syntheticReview":true}\n')
            changed_other_review = commit('.reuse/reviewed-apple-checks.json', '{"syntheticAppleReview":true}\n')
            changed_loader = commit('.reuse/consumer.py', '# changed consumer loader\n')
            changed_child = commit('.github/workflows/contract-validation.yml', 'name: changed tooling attestation fixture\n')
            changed_code = commit('gradle/build-logic/src/main/kotlin/Tooling.kt', '// changed compiler input\n')

            def observed(pin):
                return {'referenced_workflows': [
                    {'path': 'codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority',
                     'ref': 'refs/heads/reuse-authority', 'sha': pin},
                    {'path': f'codex-agent-labs/codex-agent/.github/workflows/contract-validation.yml@{pin}',
                     'ref': 'refs/heads/reuse-authority', 'sha': pin}]}

            run = observed(original)
            with mock.patch.object(tooling_discovery, 'api_json', return_value=run):
                policy = tooling_discovery._original_tooling_workflow(producer, current, TOKEN,
                                                                      repository_root=repository)
                self.assertEqual(original, policy['trusted_workflow_sha'])
                self.assertEqual('.github/workflows/contract-validation.yml', policy['trusted_workflow_path'])
                run['referenced_workflows'][0]['path'] = (
                    f'codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@{original}')
                self.assertEqual(policy, tooling_discovery._original_tooling_workflow(
                    producer, current, TOKEN, repository_root=repository))
                self.assertEqual(policy, tooling_discovery._original_tooling_workflow(
                    producer, changed_parent, TOKEN, repository_root=repository))
                self.assertEqual(policy, tooling_discovery._original_tooling_workflow(
                    producer, changed_sdk, TOKEN, repository_root=repository))
                self.assertEqual(policy, tooling_discovery._original_tooling_workflow(
                    producer, changed_parity, TOKEN, repository_root=repository))
                # D48: refreshed authority-pinned GitHub reads are protected data, not tooling.
                self.assertEqual(policy, tooling_discovery._original_tooling_workflow(
                    producer, changed_pins, TOKEN, repository_root=repository))
            rejected = [('code-change', observed(original), changed_code),
                        ('reviewed-runtime-control', observed(original), changed_runtime_review),
                        ('other-reviewed-control', observed(original), changed_other_review),
                        ('unreviewed-loader-change', observed(original), changed_loader),
                        ('tooling-child-change', observed(original), changed_child),
                        ('non-ancestor', observed(current), original)]
            child_sha = observed(original)
            child_sha['referenced_workflows'][1]['sha'] = current
            rejected.append(('mismatched-child-sha', child_sha, current))
            child_ref = observed(original)
            child_ref['referenced_workflows'][1]['ref'] = 'refs/heads/unprotected'
            rejected.append(('unprotected-child-ref', child_ref, current))
            parent_ref = observed(original)
            parent_ref['referenced_workflows'][0]['ref'] = 'refs/heads/unprotected'
            rejected.append(('unprotected-parent-ref', parent_ref, current))
            for label, run, pin in rejected:
                with self.subTest(label=label), mock.patch.object(tooling_discovery, 'api_json', return_value=run):
                    with self.assertRaises(ValueError):
                        tooling_discovery._original_tooling_workflow(producer, pin, TOKEN,
                                                                    repository_root=repository)


@unittest.skipUnless(shutil.which("ssh-keygen"), "OpenSSH signing tool unavailable")
class ToolingDiscoveryTest(unittest.TestCase):
    def test_shared_capture_action_passes_original_authority_and_current_policy(self):
        prior = '084542245fba5fca34be4ad52e8113ac3f701f16'
        run = copy.deepcopy(self.fixture.run)
        run['referenced_workflows'] = [
            {'path': f'codex-agent-labs/codex-agent/.github/workflows/{name}@{prior}', 'sha': prior}
            for name in ('product-validation.yml', 'contract-validation.yml')]
        action = (Path(__file__).resolve().parents[2] /
                  '.github/actions/capture-sdk-tooling/action.yml').read_text()
        capture_step = action.split('    - id: capture\n', 1)[1]
        code = textwrap.dedent(capture_step.split("python3 -B - <<'PY'\n", 1)[1].split('\n        PY', 1)[0])
        java_home = self.root / 'java-home'
        (java_home / 'bin').mkdir(parents=True)
        (java_home / 'bin/java').write_bytes(self.fixture.java.read_bytes())
        scratch = self.root / 'scratch'
        scratch.mkdir()
        env = {'GITHUB_WORKSPACE': str(self.fixture.source.repository), 'JAVA_HOME': str(java_home),
               'RUNNER_TEMP': str(scratch), 'TRANSPORT_PRODUCER': json.dumps(self.fixture.producer),
               'TRUSTED_WORKFLOW_SHA': WORKFLOW_PIN,
               'TRUSTED_WORKFLOW_PATH': '.github/workflows/contract-validation.yml',
               'TRUSTED_JOB_NAME': 'product-validation / contract-validation / tooling-attestation',
               'POLICY_REVISION': self.fixture.source.source_sha, 'ARTIFACT_ID': '901',
               'ARTIFACT_SHA256': sha256_bytes(self.fixture.raw), 'GITHUB_TOKEN': TOKEN,
               'GITHUB_OUTPUT': str(self.root / 'action-output'), 'PLAN_ID': ''}

        def capture(argv, **kwargs):
            self.assertEqual(prior, argv[argv.index('--trusted-workflow-sha') + 1])
            self.assertEqual(env['POLICY_REVISION'], argv[argv.index('--policy-revision') + 1])
            self.assertEqual(env['TRUSTED_JOB_NAME'], argv[argv.index('--trusted-job-name') + 1])
            destination = Path(argv[argv.index('--destination') + 1])
            destination.mkdir()
            (destination / 'tooling-policy.json').write_bytes(b'composition fixture; not authenticated evidence\n')

        with mock.patch.dict(os.environ, env), \
                mock.patch.object(tooling_discovery, 'api_json', return_value=run), \
                mock.patch('subprocess.run', side_effect=capture) as invoked:
            exec(compile(code, 'capture-sdk-tooling/action.yml', 'exec'), {})
            invoked.assert_called_once()
            run['referenced_workflows'][1]['sha'] = WORKFLOW_PIN
            with self.assertRaises(ValueError):
                exec(compile(code, 'capture-sdk-tooling/action.yml', 'exec'), {})
            invoked.assert_called_once()

    def test_current_release_tooling_original_survives_an_executable_publisher_rotation(self):
        # Shape of run 45201645704: parent via @reuse-authority, child pinned, both at 10822b99.
        prior = '10822b990e847b58f4338efea8902939f508b1cc'
        run = copy.deepcopy(self.fixture.run)
        run['referenced_workflows'] = [
            {'path': 'codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@reuse-authority',
             'ref': 'refs/heads/reuse-authority', 'sha': prior},
            {'path': f'codex-agent-labs/codex-agent/.github/workflows/contract-validation.yml@{prior}',
             'ref': 'refs/heads/reuse-authority', 'sha': prior}]
        with mock.patch.object(tooling_discovery, 'api_json', return_value=run):
            policy = tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)
        self.assertEqual({'trusted_workflow_sha': prior,
                          'trusted_workflow_path': '.github/workflows/contract-validation.yml',
                          'trusted_job_name': 'product-validation / contract-validation / tooling-attestation'}, policy)
        for index, field, value in ((0, 'ref', 'refs/heads/unprotected'), (1, 'sha', WORKFLOW_PIN)):
            changed = copy.deepcopy(run)
            changed['referenced_workflows'][index][field] = value
            with self.subTest(field=field), mock.patch.object(tooling_discovery, 'api_json', return_value=changed), \
                    self.assertRaises(ValueError):
                tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)

    def test_original_nested_workflow_survives_pin_rotation_and_rejects_mismatch(self):
        for prior in ('084542245fba5fca34be4ad52e8113ac3f701f16',
                      '822578a948aa83e972b572121958343eefe5c1d0',
                      'd7b4f066d75b00b29dfdc10c768641e3e6d9c93b',
                      '91b7a372429014f791c731aabb2adcb017a41f16',
                      '00feb2e6ffc0e633042ac4cebfb6495718fb82f7',
                      'cc4f623bf4d1e244a8469eea92c4baf9c00a5434',
                      '07712206009da19a5de9c4d237cb241cda81be84',
                      '894ecc38ae7463c98ee2742fca69c0f08dca56d2',
                      'b4fbebd49866c0607bceee8fa9882f041ef0f2b0',
                      'f339db79f75765d8dca66b4acee1cd7e88163cea',
                      '6077e16066e7ee8cfd6c59088c4859dba2ebb146',
                      '4552e2da1684d5af0b86386bf94e5113326761c5',
                      '39a98de51cdc803d958187dc69e7940529b6d8e1',
                      '8e3c5272c0ae38b225b772f264105908a0344dbb',
                      'e8276706ada7114429b43228988b02fe57932b79',
                      '54151c488002cd24ca2a191ee7324720192eebc1',
                      '10822b990e847b58f4338efea8902939f508b1cc'):
            with self.subTest(prior=prior):
                run = copy.deepcopy(self.fixture.run)
                run['referenced_workflows'] = [
                    {'path': f'codex-agent-labs/codex-agent/.github/workflows/{name}@{prior}', 'sha': prior}
                    for name in ('product-validation.yml', 'contract-validation.yml')]
                with mock.patch.object(tooling_discovery, 'api_json', return_value=run):
                    policy = tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)
                    self.assertEqual(prior, policy['trusted_workflow_sha'])
                    self.assertEqual('.github/workflows/contract-validation.yml', policy['trusted_workflow_path'])
                    run['referenced_workflows'][1]['sha'] = WORKFLOW_PIN
                    with self.assertRaises(ValueError):
                        tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)
                    run['referenced_workflows'][0]['sha'] = WORKFLOW_PIN
                    with self.assertRaises(ValueError):
                        tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)
        unknown = 'e' * 40
        run = copy.deepcopy(self.fixture.run)
        run['referenced_workflows'] = [
            {'path': f'codex-agent-labs/codex-agent/.github/workflows/{name}@{unknown}', 'sha': unknown}
            for name in ('product-validation.yml', 'contract-validation.yml')]
        with mock.patch.object(tooling_discovery, 'api_json', return_value=run), \
                self.assertRaisesRegex(ValueError, 'lacks a reviewed publisher'):
            tooling_discovery._original_tooling_workflow(self.fixture.producer, WORKFLOW_PIN, TOKEN)

    def setUp(self):
        fixture = capture_fixture.ToolingCaptureTest(methodName="runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        self.fixture = fixture
        temporary = tempfile.TemporaryDirectory(prefix="tooling-discovery-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / "discovery"
        self.listed_runs = []

    def artifact(self, identifier: int, raw: bytes, *, name=None, run_id=None, expired=False):
        producer = self.fixture.producer
        run_id = producer["runId"] if run_id is None else run_id
        url = (f"https://api.github.com/repos/{capture_fixture.release_fixture.REPOSITORY}"
               f"/actions/artifacts/{identifier}")
        return {
            "id": identifier,
            "name": name or self.fixture.name,
            "size_in_bytes": len(raw),
            "digest": sha256_bytes(raw),
            "expired": expired,
            "created_at": "2026-09-13T09:15:00Z",
            "archive_download_url": f"{url}/zip",
            "workflow_run": {"id": run_id, "head_sha": self.fixture.run["head_sha"]},
        }

    def api(self, listings, payloads):
        fixture = self.fixture
        association = association_fixture.live(fixture.run, fixture.source.commit)

        def request(url, token):
            self.assertEqual(TOKEN, token)
            prefix = (f"https://api.github.com/repos/{capture_fixture.release_fixture.REPOSITORY}"
                      "/actions")
            if url.startswith(f"{prefix}/runs/") and "/artifacts?" in url:
                run_id = int(url.removeprefix(f"{prefix}/runs/").split("/", 1)[0])
                self.listed_runs.append(run_id)
                return json.dumps({"artifacts": listings.get(run_id, [])}).encode()
            run_root = f"{prefix}/runs/{fixture.producer['runId']}"
            if url == f"{run_root}/attempts/{fixture.producer['runAttempt']}":
                return json.dumps(fixture.run).encode()
            if url == (f"https://api.github.com/repos/{capture_fixture.release_fixture.REPOSITORY}"
                       f"/git/commits/{fixture.producer['commit']}"):
                return json.dumps(fixture.source.commit).encode()
            if url in association:
                return json.dumps(association[url]).encode()
            if url.startswith(f"{run_root}/attempts/{fixture.producer['runAttempt']}/jobs?"):
                return json.dumps({"jobs": fixture.jobs}).encode()
            for artifact, raw in payloads.values():
                detail = artifact["archive_download_url"].removesuffix("/zip")
                if url == detail:
                    return json.dumps(artifact).encode()
                if url == artifact["archive_download_url"]:
                    return raw
            raise AssertionError(f"Unexpected API request: {url}")

        return request

    def discover(self, run_ids, api):
        with mock.patch("reuse.api_request", side_effect=api):
            return tooling_discovery.discover_tooling_ci(
                self.destination, self.fixture.source.repository,
                candidate_run_ids=run_ids, trusted_workflow_sha=WORKFLOW_PIN,
                policy_revision=self.fixture.source.source_sha,
                java_executable=self.fixture.java, token=TOKEN,
            )

    def test_deduplicates_ordered_runs_skips_bad_then_selects_full_signed_candidate(self):
        malformed = b"not a ZIP"
        bad = self.artifact(910, malformed)
        tampered_upload = self.root / "tampered-upload"
        shutil.copytree(self.fixture.source.destination, tampered_upload)
        tampered_jar = tampered_upload / (
            "tooling-evidence/original/lane/payload/gradle/build-logic/build/libs/"
            "codex-agent-release-tooling.jar"
        )
        tampered_jar.write_bytes(tampered_jar.read_bytes() + b"tampered signed original\n")
        tampered_raw = capture_fixture.archive_tree(tampered_upload)
        tampered = self.artifact(911, tampered_raw)
        uploaded = self.fixture.uploaded_copy()
        (uploaded / "caller-policy/product-signing-keys.json").write_bytes(b"untrusted locator policy\n")
        for key in (uploaded / "caller-policy/keys").iterdir():
            key.write_bytes(b"untrusted locator key\n")
        valid_raw = capture_fixture.archive_tree(uploaded)
        valid = self.artifact(912, valid_raw)
        ignored = self.artifact(913, valid_raw, name="unrelated-artifact")
        expired = self.artifact(914, valid_raw, expired=True)
        listings = {404: [], self.fixture.producer["runId"]: [ignored, expired, bad, tampered, valid]}
        payloads = {910: (bad, malformed), 911: (tampered, tampered_raw), 912: (valid, valid_raw)}

        report = self.discover((404, 404, self.fixture.producer["runId"], 404,
                                self.fixture.producer["runId"]), self.api(listings, payloads))

        self.assertEqual([404, self.fixture.producer["runId"]], self.listed_runs)
        self.assertEqual(["miss", "miss", "selected"],
                         [item["result"] for item in report["attempts"]])
        self.assertTrue(report["attempts"][0]["reason"])
        self.assertIn("integrity-mismatched receipt file", report["attempts"][1]["reason"])
        self.assertEqual([910, 911, 912], [item["artifactId"] for item in report["attempts"]])
        self.assertEqual({
            "artifactId": 912,
            "artifactSha256": valid["digest"],
            "transportProducer": self.fixture.producer,
        }, report["selected"])
        self.assertEqual(report, load_canonical_json_bytes(
            (self.destination / "discovery.json").read_bytes()))
        policy = report["toolingPolicy"]
        self.assertEqual(str(self.destination / "capture/evidence"), policy["evidence"])
        self.assertEqual(self.fixture.source.keyring.read_bytes(),
                         (self.destination / "capture/policy/product-signing-keys.json").read_bytes())
        self.assertNotEqual(b"untrusted locator key\n", Path(policy["publicKey"]).read_bytes())
        self.assertEqual(valid_raw,
                         (self.destination / "capture/transport/original-upload.zip").read_bytes())

    def test_no_compatible_candidate_publishes_only_an_explicit_no_hit_report(self):
        unrelated = self.artifact(920, self.fixture.raw, name="unrelated")
        expired = self.artifact(921, self.fixture.raw, expired=True)
        api = self.api({505: [unrelated, expired]}, {})
        with mock.patch.object(tooling_discovery, "capture_tooling_ci",
                               side_effect=AssertionError("no-hit discovery attempted capture")) as capture:
            report = self.discover((505, 505), api)
        capture.assert_not_called()
        self.assertEqual([505], self.listed_runs)
        self.assertEqual({
            "schemaVersion": 1,
            "selected": None,
            "attempts": [],
            "toolingPolicy": None,
        }, report)
        self.assertEqual(report, load_canonical_json_bytes(
            (self.destination / "discovery.json").read_bytes()))
        self.assertEqual(["discovery.json"], sorted(
            path.relative_to(self.destination).as_posix()
            for path in self.destination.rglob("*") if path.is_file()))

    def test_incompatible_compiler_hint_skips_body_but_unknown_tree_uses_full_authentication(self):
        valid = self.artifact(930, self.fixture.raw)
        api = self.api({self.fixture.producer['runId']: [valid]}, {930: (valid, self.fixture.raw)})
        inventory = tooling_discovery.git_inventory
        for unknown in (False, True):
            def hinted(root, revision, paths):
                if revision == self.fixture.producer['tree']:
                    if unknown:
                        raise subprocess.CalledProcessError(128, ['git', 'ls-tree'])
                    return 'different compiler input inventory'
                return inventory(root, revision, paths)
            with self.subTest(unknown=unknown), mock.patch.object(tooling_discovery, 'git_inventory', side_effect=hinted), \
                    mock.patch.object(tooling_discovery, 'download_artifact', wraps=tooling_discovery.download_artifact) as download:
                self.destination = self.root / ('unknown-tree' if unknown else 'changed-compiler')
                report = self.discover((self.fixture.producer['runId'],), api)
                if unknown:
                    self.assertEqual(930, report['selected']['artifactId'])
                    download.assert_called_once()
                else:
                    self.assertIsNone(report['selected'])
                    self.assertIn('incompatible compiler inputs', report['attempts'][0]['reason'])
                    download.assert_not_called()


class ToolingDiscoveryCliTest(unittest.TestCase):
    def test_cli_forwards_ordered_candidates_and_rejects_artifact_or_key_authority(self):
        with tempfile.TemporaryDirectory(prefix="tooling-discovery-cli-") as temporary:
            root = Path(temporary).resolve()
            argv = [
                "--destination", str(root / "output"),
                "--repository-root", str(root / "repository"),
                "--java-executable", str(root / "java"),
                "--trusted-workflow-sha", "a" * 40,
                "--policy-revision", "b" * 40,
                "--candidate-run-id", "17",
                "--candidate-run-id", "19",
            ]
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN}, clear=True), \
                    mock.patch.object(tooling_discovery, "discover_tooling_ci") as discover:
                self.assertEqual(0, tooling_discovery.main(argv))
                discover.assert_called_once_with(
                    root / "output", root / "repository", candidate_run_ids=[17, 19],
                    trusted_workflow_sha="a" * 40, policy_revision="b" * 40,
                    java_executable=root / "java", token=TOKEN,
                )
                discover.reset_mock()
                for option in ("--artifact-id", "--artifact-sha256", "--private-key", "--keyring"):
                    with self.subTest(option=option), mock.patch("sys.stderr", new=io.StringIO()), \
                            self.assertRaises(SystemExit) as failure:
                        tooling_discovery.main([*argv, option, "untrusted"])
                    self.assertEqual(2, failure.exception.code)
                discover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
