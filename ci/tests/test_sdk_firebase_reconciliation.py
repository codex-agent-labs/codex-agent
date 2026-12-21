"""Use the production controller for both approved Firebase proofs, with local provider responses."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
import zipfile


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / ".github/actions/run-ci-lane/firebase_reconcile.py"


class FirebaseReconciliationTest(unittest.TestCase):
    def test_both_callers_have_one_reviewed_submission_route(self):
        workflow = (ROOT / ".github/workflows/android-runtime-evidence.yml").read_text()
        self.assertNotIn("gcloud firebase test android run", workflow)
        self.assertIn("claim-or-recover", workflow)
        self.assertIn("matrix_id: ${{ steps.claim.outputs.matrix-id }}", workflow)
        self.assertLess(workflow.index("claim-or-recover"), workflow.index("name: codex-agent-firebase-id-"))
        self.assertLess(workflow.index("name: codex-agent-firebase-id-"), workflow.index("reconcile.py poll"))
        self.assertIn("artifact-ids: ${{ needs.firebase-arm64-runtime.outputs.preserved_input_id }}", workflow)
        self.assertIn("FIREBASE_SUBMISSION_ENABLED: ${{ vars.FIREBASE_SUBMISSION_ENABLED }}", workflow)
        self.assertTrue(HELPER.is_file())


    def test_readback_first_after_authentication_before_any_claim(self):
        workflow = (ROOT / ".github/workflows/android-runtime-evidence.yml").read_text()
        block = workflow.split("google-github-actions/setup-gcloud@", 1)[1].split("# The ordinary attach", 1)[0]
        self.assertIn("id: firebase-access", block)
        self.assertIn("firebase_reconcile.py readback", block)
        self.assertNotIn("if:", block)
        self.assertNotIn("continue-on-error", block)
        self.assertIn("FIREBASE_CAN_CREATE: ${{ steps.firebase-access.outputs.create }}", workflow)
        self.assertLess(workflow.index("firebase_reconcile.py readback"), workflow.index("claim-or-recover"))

    def test_readback_stops_before_writing_for_each_missing_grant(self):
        import os
        from contextlib import redirect_stdout
        project = ["cloudtoolresults.executions.list", "cloudtoolresults.settings.get",
                   "cloudtestservice.matrices.get", "cloudtestservice.matrices.create"]
        bucket = ["storage.objects.get", "storage.objects.list", "storage.objects.create"]
        for proof in ("true", "false"):
            for name in project + bucket + [None]:
                with self.subTest(proof=proof, missing=name), patch.dict(os.environ, self.env, APK_CONSUMER=proof):
                    self.remote.missing = name
                    with redirect_stdout(io.StringIO()) as out:
                        if name:
                            with self.assertRaisesRegex(ValueError, name):
                                self.api.main("readback")
                            self.assertEqual("", out.getvalue())
                        else:
                            self.api.main("readback")
                            self.assertEqual("true\n", out.getvalue())
                    self.assertEqual(({}, 0), (self.remote.objects, self.remote.posts))
        self.assertEqual(project, self.remote.project)
        self.assertEqual(bucket, self.remote.bucket)
        for flag in ("", "false", "True"):
            with self.assertRaisesRegex(ValueError, "cloudtestservice.matrices.create"):
                self.session(FIREBASE_CAN_CREATE=flag).claim_or_recover()
            self.assertEqual(({}, 0), (self.remote.objects, self.remote.posts))

    def test_both_histories_and_settings_are_read_without_any_claim(self):
        self.api.readback(self.env)
        history = [call.args[1] for call in self.api.request.call_args_list if call.args[0] == self.api.HISTORY]
        base = "/toolresults/v1beta3/projects/my-project"
        self.assertEqual([base + suffix for suffix in (
            "/settings", "/histories/h1/executions?pageSize=1", "/histories/h2/executions?pageSize=1")], history)
        with self.assertRaisesRegex(ValueError, "bucket drift"):
            self.api.readback({**self.env, "FIREBASE_PROOFS":
                self.env["FIREBASE_PROOFS"].replace("test-results", "another-bucket")})
        self.assertEqual(({}, 0), (self.remote.objects, self.remote.posts))

    def test_permission_test_transport_and_denials(self):
        from unittest.mock import Mock
        api = self.api
        with patch.object(api.subprocess, "check_output", return_value="token") as auth, \
                patch.object(api, "HTTPSConnection") as connect:
            response = connect.return_value.getresponse
            response.return_value = Mock(status=200, read=Mock(return_value=b'{}'))
            path = "/v1/projects/my-project:testIamPermissions"
            self.transport(api.MANAGER, path, b'{}')
            wire = connect.return_value.request.call_args
            self.assertEqual(("POST", path), wire.args)
            self.assertEqual("application/json", wire.kwargs["headers"]["Content-Type"])
            for host, url, grant in ((api.HISTORY, "/settings", "cloudtoolresults.settings.get"),
                                     (api.HISTORY, "/executions", "cloudtoolresults.executions.list"),
                                     (api.TESTING, "/testMatrices", "cloudtestservice.matrices.get"),
                                     (api.STORAGE, "/b/B/o/claim", "storage.objects.get")):
                response.return_value = Mock(status=403, read=Mock(return_value=b'private'))
                with self.assertRaisesRegex(ValueError, grant) as error:
                    self.transport(host, url)
                self.assertNotIn("private", str(error.exception))
                self.assertNotIn("token", str(error.exception))
            self.assertEqual(auth.call_count, 5)

    def test_reconcile_without_matrix_creation_grant(self):
        record = self.session().claim_or_recover()
        self.remote.missing = "cloudtestservice.matrices.create"
        self.assertFalse(self.api.readback(self.env))
        repeat = self.session(GITHUB_RUN_ATTEMPT="2", FIREBASE_CAN_CREATE="false")
        self.assertEqual(record, repeat.claim_or_recover())
        self.assertEqual(1, self.remote.posts)

    def test_firebase_identity_and_read_access_fail_closed(self):
        self.api.request.reset_mock()
        for changes in ({"GOOGLE_SERVICE_ACCOUNT": "another"}, {"PULL_REQUEST": "45"},
                        {"WORKLOAD_IDENTITY_PROVIDER": "different"}, {"GOOGLE_CLOUD_PROJECT": "other"}):
            with self.assertRaises(ValueError):
                self.api.readback({**self.env, **changes})
        self.api.request.assert_not_called()
        for bad in (b"{}", b'{"permissions":null}', b'{"permissions":"*"}', b'{"permissions":[],"permissions":[]}'):
            with patch.object(self.api, "request", return_value=bad), self.assertRaises(ValueError):
                self.api.readback(self.env)
        self.assertEqual(({}, 0), (self.remote.objects, self.remote.posts))

    def setUp(self):
        spec = importlib.util.spec_from_file_location("firebase", HELPER)
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.transport = self.api.request
        self.remote = Provider(self.api)
        self.enterContext(patch.object(self.api, "request", side_effect=self.remote.request))
        self.enterContext(patch.object(self.api.time, "sleep"))
        self.env = {
            "FIREBASE_PROOFS": json.dumps({"pullRequest": 46, "projectId": "my-project", "provider": "provider",
                "bucket": "test-results", "serviceAccount": "account", "sdk": "h2", "ordinary": "h1"}),
            "PULL_REQUEST": "46", "GITHUB_REPOSITORY": self.api.REPOSITORY, "GITHUB_RUN_ID": "101",
            "GITHUB_RUN_ATTEMPT": "1", "PLAN_ARTIFACT_ID": "300", "ARTIFACT_ID": "500",
            "PUBLISHER_SHA": "c" * 40, "WORKLOAD_IDENTITY_PROVIDER": "provider",
            "GOOGLE_CLOUD_PROJECT": "my-project", "GOOGLE_SERVICE_ACCOUNT": "account",
            "FIREBASE_CAN_CREATE": "true", "GITHUB_EVENT_NAME": "pull_request", "APK_CONSUMER": "false", "FIREBASE_SUBMISSION_ENABLED": "true",
        }
        self.apks = {"application.apk": b"app", "test.apk": b"test"}
        self.binding = self.api.encode({"files": [{"relativePath": k, "bytes": len(v),
            "sha256": "sha256:" + self.api.digest(v)} for k, v in self.apks.items()]})
        self.receipts = []
        self.enterContext(patch.object(self.api, "prior_receipts", side_effect=lambda *a: self.receipts.copy()))

    def session(self, plan=b"plan", **changes):
        return self.api.Session({**self.env, **changes}, self.binding, plan, *self.apks.values())

    def test_interruption_matrix_never_dispatches_again(self):
        for proof in ("true", "false"):
            for cut in ("before-claim", "after-claim", "lost-create-response", "lost-id-response",
                        "after-id", "after-upload", "after-verdict"):
                for verdict in ("SUCCESS", "FAILURE"):
                    with self.subTest(proof=proof, cut=cut, verdict=verdict):
                        self.remote.reset()
                        self.receipts.clear()
                        self.remote.cut, self.remote.verdict = cut, verdict
                        current = self.session(APK_CONSUMER=proof)
                        target = self.root / str((proof, cut, verdict))
                        with self.assertRaises(InterruptedError):
                            record = current.claim_or_recover()
                            self.remote.stop("after-id")
                            self.receipts.append(record)
                            self.remote.stop("after-upload")
                            current.poll(record, target)
                        self.assertFalse(target.exists())
                        repeat = self.session(APK_CONSUMER=proof, GITHUB_RUN_ATTEMPT="2")
                        if cut == "after-claim":
                            with self.assertRaisesRegex(ValueError, "execution not visible"):
                                repeat.claim_or_recover()
                            self.assertEqual(0, self.remote.posts)
                            continue
                        record = repeat.claim_or_recover()
                        if verdict == "FAILURE":
                            with self.assertRaisesRegex(ValueError, "FAILURE"):
                                repeat.poll(record, target)
                            self.remote.matrix["outcomeSummary"] = "SUCCESS"
                            with self.assertRaisesRegex(ValueError, "terminal.json"):
                                repeat.poll(record, target)
                        else:
                            self.assertEqual(repeat.results, repeat.poll(record, target))
                            self.assertEqual(self.remote.matrix, json.loads(target.read_bytes()))
                        self.assertEqual(1, self.remote.posts)

    def test_off_switch_lost_claim_and_previous_failure_do_not_permit_a_send(self):
        self.env.pop("FIREBASE_SUBMISSION_ENABLED")
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.session().claim_or_recover()
        self.assertFalse(self.remote.objects)
        self.remote.lose_race = True
        with self.assertRaisesRegex(ValueError, "claim race"):
            self.session(FIREBASE_SUBMISSION_ENABLED="true").claim_or_recover()
        self.assertEqual(0, self.remote.posts)
        self.remote.reset()
        for other in ("", "sdk"):
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.session(FIREBASE_SUBMISSION_ENABLED="canary", FIREBASE_CANARY_PROOF=other).claim_or_recover()
        with self.assertRaisesRegex(SystemExit, "FIREBASE_CANARY_LOST_REPLY"):
            self.session(FIREBASE_SUBMISSION_ENABLED="canary", FIREBASE_CANARY_PROOF="ordinary").claim_or_recover()
        # Even with dispatch disabled, recovery must read only that matrix.
        session = self.session(GITHUB_RUN_ATTEMPT="2")
        record = session.claim_or_recover()
        self.assertEqual("matrix-exact", json.loads(record)["testMatrixId"])
        self.assertEqual(1, self.remote.posts)
        self.receipts.append(record + b" ")
        with self.assertRaisesRegex(ValueError, "prior GitHub/GCS"):
            session.claim_or_recover()
        self.receipts.clear()
        del self.remote.objects[session.prefix + "claim.json"]
        with self.assertRaisesRegex(ValueError, "lost claim"):
            self.session(FIREBASE_SUBMISSION_ENABLED="true").claim_or_recover()
        self.assertEqual(1, self.remote.posts)

    def test_terminal_failure_seen_before_the_id_was_persisted_stays_failed(self):
        self.remote.verdict = "FAILURE"
        self.remote.cut = "lost-create-response"
        with self.assertRaises(InterruptedError):
            self.session().claim_or_recover()
        self.remote.cut = "after-verdict"
        with self.assertRaises(InterruptedError):
            self.session(GITHUB_RUN_ATTEMPT="2").claim_or_recover()
        self.remote.matrix["outcomeSummary"] = "SUCCESS"
        with self.assertRaisesRegex(ValueError, "terminal.json"):
            self.session(GITHUB_RUN_ATTEMPT="3").claim_or_recover()
        self.assertEqual(1, self.remote.posts)

    def test_wrong_approval_slot_or_changed_attempt_inputs_never_rebind(self):
        session = self.session()
        session.claim_or_recover()
        for change in ({"plan": b"changed"}, {"ARTIFACT_ID": "1"}, {"PLAN_ARTIFACT_ID": "301"},
                       {"PUBLISHER_SHA": "d" * 40}, {"GITHUB_RUN_ID": "202"}, {"PULL_REQUEST": "47"},
                       {"WORKLOAD_IDENTITY_PROVIDER": "foreign"}, {"GOOGLE_SERVICE_ACCOUNT": "foreign"},
                       {"FIREBASE_PROOFS": self.env["FIREBASE_PROOFS"].replace("h1", "h3")}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.session(**change).claim_or_recover()
        key = session.prefix + "application.apk"
        original, _ = self.remote.objects[key]
        for data in ((original, "222"), (b"different", "1")):
            self.remote.objects[key] = data
            with self.assertRaises(ValueError):
                self.session().claim_or_recover()
        self.assertEqual(1, self.remote.posts)

    def test_wrong_matrix_settings_or_history_never_become_results(self):
        for change in ("device", "execution", "project", "apk", "timeout", "account",
                       "flaky", "shards", "result-uri", "missing", "ambiguous", "conflict", "cycle"):
            with self.subTest(change=change):
                self.remote.reset()
                session = self.session()
                record = session.claim_or_recover()
                matrix = self.remote.matrix
                spec = matrix["testSpecification"]
                storage = matrix["resultStorage"]
                if change == "device":
                    matrix["environmentMatrix"]["androidDeviceList"]["androidDevices"][0]["locale"] = "fr"
                if change == "execution":
                    storage["toolResultsExecution"]["executionId"] = "E2"
                if change == "project":
                    matrix["projectId"] = "other"
                if change == "apk":
                    spec["androidInstrumentationTest"]["appApk"]["gcsPath"] += "-foreign"
                if change == "timeout":
                    spec["testTimeout"] = "600s"
                if change == "account":
                    spec["testSetup"] = {"account": {"googleAuto": {}}}
                if change == "flaky":
                    matrix["flakyTestAttempts"] = 1
                if change == "shards":
                    matrix["testExecutions"] *= 2
                if change == "result-uri":
                    storage["googleCloudStorage"]["gcsPath"] += "-foreign"
                if change == "missing":
                    self.remote.rows = []
                if change == "ambiguous":
                    self.remote.rows *= 2
                if change == "conflict":
                    self.remote.rows[0]["testExecutionMatrixId"] = "matrix-other"
                if change == "cycle":
                    self.remote.cycle = True
                with self.assertRaises(ValueError):
                    session.poll(record, self.root / "matrix.json")
                self.assertEqual(1, self.remote.posts)

    def test_github_prior_receipts_require_complete_listing_and_zip_digest(self):
        # A previous failed attempt cannot supply an affirmative verdict.
        self.api = importlib.util.module_from_spec(self.api.__spec__)
        self.api.__spec__.loader.exec_module(self.api)
        target = io.BytesIO()
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr(self.api.ID, b"record")
        data = target.getvalue()
        row = dict(id=600, workflow_run=dict(id=101), name="codex-agent-firebase-id-sdk-attempt-1",
                   digest="sha256:" + self.api.digest(data), expired=False)

        def observed(n, rows):
            responses = [self.api.encode([dict(total_count=n, artifacts=rows)]), data]
            with patch("subprocess.check_output", side_effect=responses), patch("subprocess.run"):
                return list(self.api.prior_receipts("101", "sdk", 2))
        self.assertEqual([b"record"], observed(1, [row]))
        for n, rows in ((2, [row]), (1, [dict(row, expired=True)]), (1, [dict(row, digest="wrong")]),
                        (1, [dict(row, workflow_run=dict(id=102))]), (2, [row, dict(row, id=601)])):
            with self.assertRaises(ValueError):
                observed(n, rows)

    def test_both_real_bindings_and_cli_recover_original_after_canary(self):
        from contextlib import chdir
        import os
        import shutil
        from ci.products import sdk_android_observation as obs
        from ci.tests.test_sdk_android_apk import AndroidApkTest
        for sdk in (False, True):
            with self.subTest(sdk=sdk):
                fixture = AndroidApkTest(methodName="runTest")
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                if not sdk:
                    fixture.receipt(actions="build,metadata,test")
                root = fixture.f.root.resolve()
                target = root / "build/ci/firebase"
                plan = root / "build/ci/plan/impact-plan.json"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_bytes(fixture.plan.read_bytes())
                shutil.copytree(fixture.plan.parent / "inventories", plan.parent / "inventories")
                values = dict(repository=root, lane=fixture.lane, plan=plan, observation=target,
                              candidate_commit=fixture.value["validationCommit"],
                              candidate_tree=fixture.value["validationTree"],
                              trusted_source_commit=fixture.value["validationCommit"],
                              trusted_source_tree=fixture.value["validationTree"], apk_consumer=sdk)
                obs.bind_submission(**values, create=True)
                argv = [fixture.lane / obs.SUBMISSION_FILES[k] for k in self.apks]
                self.remote.reset()
                with chdir(root), patch.dict(os.environ, self.env, RUNNER_TEMP=str(self.root),
                        GITHUB_OUTPUT=str(self.root / "output"), FIREBASE_SUBMISSION_ENABLED="canary",
                        FIREBASE_CANARY_PROOF="sdk" if sdk else "ordinary", APK_CONSUMER="true" if sdk else "false"):
                    with self.assertRaisesRegex(SystemExit, "FIREBASE_CANARY_LOST_REPLY"):
                        self.api.main("claim-or-recover", *argv)
                    os.environ["GITHUB_RUN_ATTEMPT"] = "2"
                    self.api.main("claim-or-recover", *argv)
                    receipt = (self.root / self.api.ID).read_bytes()
                    self.assertEqual("h2" if sdk else "h1", json.loads(receipt)["historyId"])
                    self.assertIn("matrix-id=matrix-exact\n", (self.root / "output").read_text())
                    os.environ["MATRIX_ID"] = "matrix-exact"
                    self.api.main("poll", *argv)
                    self.assertEqual(self.remote.matrix, json.loads((self.root / "firebase-test-matrix.json").read_bytes()))
                    self.assertEqual(1, self.remote.posts)
                    obs.bind_submission(**values, create=False)


class Provider:
    def __init__(self, api):
        self.api = api
        self.reset()

    def reset(self):
        self.objects, self.rows = {}, []
        self.missing = None
        self.posts = 0
        self.cut, self.verdict, self.matrix = None, "SUCCESS", None
        self.lose_race = self.cycle = False

    def stop(self, stage):
        if self.cut == stage:
            self.cut = None
            raise InterruptedError(stage)

    def request(self, host, path, body=None, *, missing=None):
        token = urlsplit(path)
        q = parse_qs(token.query)
        if host == "cloudresourcemanager.googleapis.com":
            assert path == "/v1/projects/my-project:testIamPermissions"
            self.project = json.loads(body)["permissions"]
            return self.api.encode({"permissions": [s for s in self.project if s != self.missing]})
        if host == self.api.STORAGE and token.path.endswith("/iam/testPermissions"):
            assert body is None and set(q) == {"permissions"}
            assert token.path in ("/storage/v1/b/test-results/iam/testPermissions",
                                  "/storage/v1/b/another-bucket/iam/testPermissions")
            self.bucket = q["permissions"]
            return self.api.encode({"permissions": [s for s in self.bucket if s != self.missing]})
        if host == self.api.STORAGE:
            if body is not None:
                assert q["ifGenerationMatch"] == ["0"] and missing == 412
                key = q["name"][0]
                if key in self.objects:
                    return None
                if key.endswith("claim.json"):
                    self.stop("before-claim")
                self.objects[key] = (body, str(len(self.objects) + 1))
                if key.endswith("claim.json"):
                    if self.lose_race:
                        return None
                    self.stop("after-claim")
                if key.endswith("matrix-id.json"):
                    self.stop("lost-id-response")
                if key.endswith("terminal.json"):
                    self.stop("after-verdict")
                return b"{}"
            key = unquote(token.path.split("/o/")[1])
            if key not in self.objects:
                assert missing == 404
                return None
            raw, generation = self.objects[key]
            if q:
                assert q == {"ifGenerationMatch": [generation], "alt": ["media"]}
                return raw
            return self.api.encode(dict(bucket="test-results", name=key, generation=generation, size=str(len(raw))))
        if host == self.api.HISTORY:
            if path.endswith("/settings"):
                return self.api.encode(dict(defaultBucket="test-results"))
            assert token.path.endswith("/executions")
            if self.rows and ("pageToken" not in q or self.cycle):
                return self.api.encode(dict(nextPageToken="more"))
            return self.api.encode(dict(executions=self.rows))
        assert host == self.api.TESTING
        if body is None:
            assert path.endswith("/matrix-exact")
            return self.api.encode(self.matrix)
        self.posts += 1
        self.matrix = m = json.loads(body)
        storage, spec = m["resultStorage"], m["testSpecification"]
        h = storage["toolResultsHistory"]
        mid = "matrix-exact"
        self.rows = [dict(executionId="E", testExecutionMatrixId=mid)]
        assert m["flakyTestAttempts"] == 0
        assert spec == dict(testTimeout="900s", testSetup={}, disableVideoRecording=True,
                            disablePerformanceMetrics=True,
                            androidInstrumentationTest=spec["androidInstrumentationTest"])
        assert set(spec["androidInstrumentationTest"]) == {"appApk", "testApk"}
        assert m["environmentMatrix"] == {"androidDeviceList": {"androidDevices": [
            dict(androidModelId="SmallPhone.arm", androidVersionId="35", locale="en", orientation="portrait")]}}
        ref = storage["toolResultsExecution"] = dict(h, executionId="E")
        execution = dict(state="FINISHED", toolResultsStep=dict(ref, stepId="S"), matrixId=mid,
                         projectId=h["projectId"], testSpecification=spec, environment={"androidDevice": self.api.DEVICE})
        m.update(state="FINISHED", testExecutions=[execution], testMatrixId=mid, outcomeSummary=self.verdict)
        self.stop("lost-create-response")
        return self.api.encode(m)
