"""Protected submission byte binding; receipt semantics are independently tested."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from ci.products import sdk_android_observation as observation
from ci.products.inventory import canonical_json_bytes, regular_file_inventory
from ci.tests import test_sdk_apple_package_source as fixtures


class AndroidObservationTest(unittest.TestCase):
    def setUp(self):
        self.f = self.enterContext(fixtures.RepositoryFixture())
        commit = self.f.commit()
        self.lane = self.f.root / "lane"
        self.plan = self.f.root / "plan.json"
        self.plan.write_bytes(b"original plan\n")
        for name, relative in observation.SUBMISSION_FILES.items():
            path = self.lane / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((name + " original\n").encode())
        self.expected_receipt = {"validationCommit": "a" * 40, "validationTree": "b" * 40}
        self.checked = self.enterContext(patch.object(observation, "validate_receipt", return_value=self.expected_receipt))
        self.arguments = dict(repository=self.f.repository, lane=self.lane, plan=self.plan,
                              observation=self.f.output, candidate_commit="a" * 40, candidate_tree="b" * 40,
                              trusted_source_commit=commit,
                              trusted_source_tree=self.f.git("rev-parse", "HEAD^{tree}"))

    def call(self, create=False, **changes):
        observation.bind_submission(**{**self.arguments, **changes}, create=create)

    def test_create_and_verify_preserve_exact_receipt_and_canonical_binding(self):
        before = regular_file_inventory(self.lane)
        self.call(create=True)
        self.call()
        raw = (self.f.output / "input-binding.json").read_bytes()
        value = json.loads(raw)
        self.assertEqual(raw, canonical_json_bytes(value))
        self.assertEqual(sorted(observation.SUBMISSION_FILES), [row["relativePath"] for row in value["files"]])
        self.assertTrue(all(row["sha256"].startswith("sha256:") for row in value["files"]))
        self.assertEqual((self.lane / "lane-receipt.json").read_bytes(), (self.f.output / "lane-receipt.json").read_bytes())
        self.assertEqual(before, regular_file_inventory(self.lane))
        self.checked.assert_called_with(self.lane / "lane-receipt.json", self.plan, self.lane, "android")
        with self.assertRaises(ValueError):
            self.call(create=True)
        self.assertEqual(raw, (self.f.output / "input-binding.json").read_bytes())

    def test_every_submitted_file_and_policy_identity_is_bound(self):
        self.call(create=True)
        for relative in observation.SUBMISSION_FILES.values():
            path = self.lane / relative
            original = path.read_bytes()
            path.write_bytes(original + b"mutated")
            with self.subTest(path=relative), self.assertRaises(ValueError):
                self.call()
            path.write_bytes(original)
        for field in ("candidate_commit", "candidate_tree", "trusted_source_commit", "trusted_source_tree"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.call(**{field: "f" * 40})

    def test_dirty_source_bad_receipt_and_unsafe_inputs_reject(self):
        self.f.write("LICENSE", "dirty\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call(create=True)
        self.assertFalse(self.f.output.exists())
        self.f.write("LICENSE", "license\n")
        self.checked.side_effect = ValueError("real lane check rejected")
        with self.assertRaisesRegex(ValueError, "real lane"):
            self.call(create=True)
        self.checked.side_effect = None
        path = self.lane / observation.SUBMISSION_FILES["application.apk"]
        saved = self.f.root / "saved.apk"
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises(ValueError):
            self.call(create=True)
        self.assertFalse(self.f.output.exists())

    def test_observation_and_late_input_mutations_reject(self):
        self.call(create=True)
        binding = self.f.output / "input-binding.json"
        binding.write_bytes(binding.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.call()
        self.arguments["observation"] = self.f.root / "second"
        original = observation.publish_regular_tree
        def mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            self.plan.write_bytes(b"late plan change\n")
            return result
        with patch.object(observation, "publish_regular_tree", side_effect=mutate), self.assertRaises(ValueError):
            self.call(create=True)

    def test_only_the_same_firebase_matrix_read_retries_after_network_loss(self):
        import importlib.util
        import socket
        from http.client import IncompleteRead
        from unittest.mock import Mock
        path = Path(__file__).resolve().parents[2] / ".github/actions/run-ci-lane/firebase_reconcile.py"
        spec = importlib.util.spec_from_file_location("firebase", path)
        firebase = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(firebase)
        self.enterContext(patch("subprocess.check_output", return_value="fixture"))
        def read():
            return firebase.request(firebase.TESTING, "/v1/projects/project/testMatrices/matrix-1")
        raw = canonical_json_bytes(dict(testMatrixId="matrix-1", projectId="project",
            resultStorage=dict(googleCloudStorage=dict(gcsPath="gs://bucket/one"))))
        for failure in (socket.gaierror(), IncompleteRead(b"partial"), 503, 403):
            first, second = Mock(), Mock()
            second.getresponse.return_value = Mock(status=200, read=Mock(return_value=raw))
            if isinstance(failure, int):
                first.getresponse.return_value = Mock(status=failure, read=Mock(return_value=b"denied"))
            else:
                first.getresponse.side_effect = failure
            with self.subTest(failure=failure), patch("time.sleep") as wait, \
                    patch.object(firebase, "HTTPSConnection", side_effect=[first, second]) as connect:
                if failure == 403:
                    with self.assertRaisesRegex(ValueError, "HTTP 403"):
                        read()
                    self.assertEqual(1, connect.call_count)
                    wait.assert_not_called()
                else:
                    self.assertEqual(raw, read())
                    wait.assert_called_once_with(5)
                    self.assertEqual(first.request.call_args, second.request.call_args)
                    self.assertEqual(("GET", "/v1/projects/project/testMatrices/matrix-1"), second.request.call_args.args)
                    self.assertEqual({"Authorization": "Bearer fixture"}, second.request.call_args.kwargs["headers"])
                first.close.assert_called_once()
        with patch("time.sleep") as wait, patch.object(firebase, "HTTPSConnection") as connect, \
                self.assertRaises(TimeoutError):
            connect.return_value.request.side_effect = TimeoutError()
            read()
        self.assertEqual(3, connect.call_count)
        self.assertEqual([5, 30], [call.args[0] for call in wait.call_args_list])
        for failure in (socket.gaierror(), IncompleteRead(b"partial"), 429, 503):
            with self.subTest(post=failure), patch("time.sleep") as wait, \
                    patch.object(firebase, "HTTPSConnection") as connect, self.assertRaises((OSError, IncompleteRead)):
                if isinstance(failure, int):
                    connect.return_value.getresponse.return_value.status = failure
                else:
                    connect.return_value.getresponse.side_effect = failure
                try:
                    firebase.request(firebase.TESTING, "/testMatrices", b"{}")
                finally:
                    self.assertEqual(1, connect.call_count)
                    wait.assert_not_called()

    def test_workflow_runs_the_approved_publication_source_and_checks_before_and_after_submission(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/android-runtime-evidence.yml").read_text()
        reads = [line for line in workflow.splitlines() if "curl --fail" in line]
        self.assertEqual(3, len(reads))
        for line in reads:
            # A retry truncates curl's own file, but can append to captured stdout.
            self.assertIn('--output "$response"', line)
            self.assertIn('--max-time 60', line)
            self.assertIn('--retry-max-time 600', line)
        self.assertNotIn("/git/ref/heads/main", workflow)
        self.assertNotIn("ref: main", workflow)
        publication = workflow[workflow.index("      - id: publication\n"):workflow.index("      - name: Resolve approved source")]
        self.assertNotIn("if:", publication)
        resolve = workflow[workflow.index("      - name: Resolve approved source"):workflow.index("      - id: authority\n")]
        self.assertNotIn("APK_CONSUMER", resolve)
        self.assertIn('test "$PUBLISHER_SHA" = "$NATIVE_SHA"', resolve)
        self.assertIn('commit="$PUBLISHED_SOURCE"', resolve)
        self.assertLess(workflow.index("id: trusted-source"), workflow.index("google-github-actions/auth@"))
        self.assertIn("ref: ${{ steps.trusted-source.outputs.commit }}", workflow)
        self.assertIn("ref: ${{ needs.firebase-arm64-runtime.outputs.trusted_source_commit }}", workflow)
        self.assertNotIn("gcloud firebase test android run", workflow)
        self.assertLess(workflow.index("bind_inputs create"), workflow.index("reconcile.py claim-or-recover"))
        self.assertLess(workflow.index("reconcile.py claim-or-recover"), workflow.index("bind_inputs verify"))
        self.assertLess(workflow.index("reconcile.py poll"), workflow.rindex("bind_inputs verify"))
        self.assertLess(workflow.index("Require the exact protected submission"), workflow.index("Record evidence against"))
        self.assertNotIn("name: ${{ !inputs.", workflow)
        self.assertEqual(2, workflow.count("artifact-ids: ${{ inputs.planArtifactId }}"))
        self.assertNotIn("artifact-ids: ${{ inputs.artifactId }}", workflow)
        self.assertEqual(1, workflow.count("artifact-ids: ${{ steps.android-input.outputs.artifact-id }}"))
        self.assertLess(workflow.index("Verify exact trusted checkout"), workflow.index("id: android-input"))
        self.assertEqual(2, workflow.count("overwrite: ${{ github.run_attempt != '1' }}\n"
                                           "          name: codex-agent-ci-android-firebase-"))
        self.assertIn("artifact-ids: ${{ needs.firebase-arm64-runtime.outputs.preserved_input_id }}", workflow)
        self.assertIn("artifact-ids: ${{ needs.firebase-arm64-runtime.outputs.raw_artifact_id }}", workflow)

    def test_repeat_selects_the_preserved_lane_only_after_attach_replaced_it(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/android-runtime-evidence.yml").read_text()
        step = workflow[workflow.index("        id: android-input\n"):]
        script = step[step.index("<<'PY'\n") + len("<<'PY'\n"):]
        script = textwrap.dedent(script[:script.index("\n          PY\n") + 1])
        commit, base = "c" * 40, "repos/o/r/actions/"
        name = "codex-agent-preserved-android-" + commit + "-attempt-"
        job = {"name": "product-validation / android-runtime-evidence / firebase-arm64-runtime", "conclusion": "success",
               "started_at": "2026-12-24T04:50:00Z", "completed_at": "2026-12-24T04:57:00Z"}

        def upload(attempt, ident, **changes):
            return {"id": ident, "name": name + str(attempt), "expired": False, "size_in_bytes": 5,
                    "workflow_run": {"id": 7}, "created_at": "2026-12-24T04:54:16Z", **changes}

        built = {"name": "product-validation / android", "conclusion": "success", "completed_at": "2026-12-24T02:09:10Z"}

        def select(attempt, uploads=(), jobs=None, reported=False, apk="false", android=(built,)):
            replies = {base + "artifacts/11": {"id": 11}} if reported else {}
            replies[base + f"runs/7/attempts/{attempt}/jobs?per_page=40&page=1"] = {
                "total_count": len(android), "jobs": list(android)}
            for n in range(1, attempt):
                rows = [row for row in uploads if row["name"] == name + str(n)]
                replies[base + f"runs/7/artifacts?per_page=100&name={name}{n}"] = {"artifacts": rows}
                listed = [dict(job, run_attempt=n, **(jobs or {}).get(n, {}))]
                replies[base + f"runs/7/attempts/{n}/jobs?per_page=40&page=1"] = {"total_count": 1, "jobs": listed}
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "replies.json").write_text(json.dumps(replies))
                (root / "gh").write_text("#!" + sys.executable + "\nimport json, sys\n"
                    f"rows = json.load(open({str(root / 'replies.json')!r}))\n"
                    "if sys.argv[2] not in rows:\n    sys.exit('gh: Not Found (HTTP 404)')\n"
                    "print(json.dumps(rows[sys.argv[2]]))\n")
                (root / "gh").chmod(0o700)
                done = subprocess.run([sys.executable, "-I", "-B", "-c", script], capture_output=True, text=True, env={
                    "PATH": str(root), "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "7", "CI_RUN_ID": "7",
                    "GITHUB_RUN_ATTEMPT": str(attempt), "ARTIFACT_ID": "11", "APK_CONSUMER": apk,
                    "CANDIDATE_COMMIT": commit, "GITHUB_OUTPUT": str(root / "out")})
                return (root / "out").read_text().strip() if done.returncode == 0 else done.stderr.splitlines()[-1]

        self.assertEqual("artifact-id=11", select(1))
        self.assertEqual("artifact-id=11", select(2, apk="true"))
        self.assertEqual("artifact-id=11", select(2, [upload(1, 21)], reported=True))
        self.assertEqual("artifact-id=21", select(2, [upload(1, 21)]))
        self.assertEqual("artifact-id=21", select(4, [upload(1, 21), upload(3, 23)]))
        self.assertEqual("artifact-id=22", select(3, [upload(1, 21), upload(2, 22)], {1: {"conclusion": "failure"}}))
        # android was rebuilt in attempt 2, so the copy attempt 1 preserved holds another build.
        second = {2: {"started_at": "2026-12-24T07:00:00Z", "completed_at": "2026-12-24T07:06:00Z"}}
        rebuilt = [dict(built, completed_at="2026-12-24T06:30:00Z")]
        copies = [upload(1, 21), upload(2, 9, created_at="2026-12-24T07:03:00Z")]
        self.assertEqual("artifact-id=9", select(3, copies, second, android=rebuilt))
        self.assertIn("no attempt preserved it", select(2, [upload(1, 21)], android=rebuilt))
        for android in ((), (built, built), (dict(built, conclusion="failure"),)):
            self.assertIn("producer is ambiguous", select(2, [upload(1, 21)], android=android))
        self.assertIn("no attempt preserved it", select(2))
        self.assertIn("no attempt preserved it", select(2, [upload(1, 21)], {1: {"conclusion": "failure"}}))
        self.assertIn("ambiguous", select(2, [upload(1, 21), upload(1, 22)]))
        self.assertIn("ambiguous", select(2, [upload(1, 21, expired=True)]))
        self.assertIn("ambiguous", select(2, [upload(1, 21, workflow_run={"id": 8})]))
        self.assertIn("outside its protected job", select(2, [upload(1, 21, created_at="2026-12-24T05:10:00Z")]))


if __name__ == "__main__":
    unittest.main()
