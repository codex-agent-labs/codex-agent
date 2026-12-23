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
        bucket = ["storage.objects.list", "storage.objects.create"]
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

    def test_unreadable_staged_object_stops_before_claim_and_submission(self):
        # The bucket cannot report object reads. The first read after staging has to find a denial.
        self.assertTrue(self.api.readback(self.env))
        self.assertNotIn("storage.objects.get", self.remote.bucket)
        self.remote.missing = "storage.objects.get"
        for policy in (dict(FIREBASE_SUBMISSION_ENABLED="true"),
                       dict(FIREBASE_SUBMISSION_ENABLED="canary", FIREBASE_CANARY_PROOF="ordinary")):
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "storage.objects.get"):
                self.session(**policy).claim_or_recover()
            self.assertEqual(["application.apk"], [key.rsplit("/", 1)[1] for key in self.remote.objects])
            self.assertEqual(0, self.remote.posts)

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

    LATER = dict(GITHUB_RUN_ID="202", PUBLISHER_SHA="d" * 40, PLAN_ARTIFACT_ID="301", ARTIFACT_ID="501",
                 plan=b"another plan", FIREBASE_SUBMISSION_ENABLED="true")

    def finished(self, proof="false", **changes):
        self.remote.reset()
        self.receipts.clear()
        first = self.session(APK_CONSUMER=proof, **changes)
        record = first.claim_or_recover()
        first.observed()
        self.receipts.append(record)
        return first, record

    def test_a_later_run_of_the_same_pr_reads_the_passed_original_and_sends_nothing(self):
        for proof in ("false", "true"):
            with self.subTest(proof=proof):
                first, record = self.finished(proof)
                before = dict(self.remote.objects)
                self.binding, saved = self.binding.replace(b"{", b'{"candidateCommit":"other",', 1), self.binding
                later = self.session(APK_CONSUMER=proof, **self.LATER)
                self.binding = saved
                self.assertNotEqual(first.intent["bindingSha256"], later.intent["bindingSha256"])
                target = self.root / ("later-" + proof)
                with patch.object(self.api, "prior_receipts",
                                  side_effect=lambda run, *a: [record] if run == "101" else []) as receipts:
                    self.assertEqual(record, later.claim_or_recover())
                self.assertEqual(["202", "101"], [call.args[0] for call in receipts.call_args_list])
                self.assertEqual(later.results, later.poll(record, target))
                self.assertEqual(self.remote.matrix, json.loads(target.read_bytes()))
                self.assertEqual((before, 1), (self.remote.objects, self.remote.posts))

    def test_a_later_run_is_refused_unless_the_same_test_passed(self):
        differs, unproven = r"do not issue a replacement$", r"no recorded verdict"
        for change, reason in dict.fromkeys(("earlier-run", "generation", "history", "unknown-field", "missing-field",
                                             "format"), differs).items() | {
                "failed": "did not pass", "inconclusive": "did not pass", "other-id": "did not pass",
                "no-verdict": unproven, "no-id": unproven, "apk": "changed submitted APK",
                "no-receipt": "no matching GitHub receipt", "other-receipt": "no matching GitHub receipt"}.items():
            with self.subTest(change=change):
                first, record = self.finished()
                objects, claim = self.remote.objects, first.prefix + "claim.json"
                terminal, saved = first.prefix + "terminal.json", first.prefix + "matrix-id.json"
                later, extra = dict(self.LATER), []

                def rewrite(key, **values):
                    raw, generation = objects[key]
                    objects[key] = (self.api.encode(dict(json.loads(raw), **values)), generation)
                if change in ("failed", "inconclusive"):
                    rewrite(terminal, outcomeSummary="FAILURE" if change == "failed" else "INCONCLUSIVE")
                if change == "no-verdict":
                    del objects[terminal]
                if change == "no-id":
                    del objects[saved]
                if change == "other-id":
                    rewrite(saved, testMatrixId="matrix-other")
                if change == "earlier-run":
                    later["GITHUB_RUN_ID"] = "100"
                if change == "apk":
                    objects[first.prefix + "test.apk"] = (b"different", objects[first.prefix + "test.apk"][1])
                if change == "generation":
                    objects[first.prefix + "test.apk"] = (b"test", "999")
                if change == "history":
                    later["FIREBASE_PROOFS"] = self.env["FIREBASE_PROOFS"].replace("h1", "h3")
                if change == "unknown-field":
                    rewrite(claim, extra=1)
                if change == "missing-field":
                    raw, generation = objects[claim]
                    value = json.loads(raw)
                    del value["proof"]
                    objects[claim] = (self.api.encode(value), generation)
                if change == "format":
                    raw, generation = objects[claim]
                    objects[claim] = (raw + b"\n", generation)
                if change == "other-receipt":
                    extra = [record + b" "]
                receipts = [] if change == "no-receipt" else [record] + extra
                before = dict(objects)
                with patch.object(self.api, "prior_receipts",
                                  side_effect=lambda run, *a: receipts if run == "101" else []):
                    with self.assertRaisesRegex(ValueError, reason):
                        self.session(**later).claim_or_recover()
                self.assertEqual((before, 1), (objects, self.remote.posts))
                if change not in ("no-receipt", "other-receipt"):
                    target = self.root / ("refused-" + change)
                    with self.assertRaisesRegex(ValueError, reason):
                        self.session(**later).poll(record, target)
                    self.assertFalse(target.exists())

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

    SERVICE_HISTORIES = ("bh.c97939fe183d2f53", "bh.0123456789abcdef")

    def service_scope(self):
        """History IDs in the form the service assigns them."""
        ordinary, sdk = self.SERVICE_HISTORIES
        scope = json.loads(self.env["FIREBASE_PROOFS"])
        self.env["FIREBASE_PROOFS"] = json.dumps(dict(scope, ordinary=ordinary, sdk=sdk))

    def service_shape(self):
        """Rewrite the stored matrix into the form the live service returned for a real run."""
        matrix = self.remote.matrix
        derived = dict(appPackageId="io.github.example.evidence", testPackageId="io.github.example.evidence.test",
                       testRunnerClass="androidx.test.runner.AndroidJUnitRunner")
        spec = json.loads(json.dumps(matrix["testSpecification"]))
        spec["androidInstrumentationTest"].update(derived)
        matrix["testSpecification"] = spec
        matrix.pop("flakyTestAttempts")
        matrix.update(timestamp="2026-12-18T13:37:05.715710Z", clientInfo=dict(name="controller"))
        storage = matrix["resultStorage"]
        storage["googleCloudStorage"]["gcsPath"] += "/"
        storage["resultsUrl"] = "https://console.firebase.google.com/project/my-project/testlab/histories/x"
        execution = matrix["testExecutions"][0]
        execution.update(id="matrix-exact_execution-1", timestamp=matrix["timestamp"], shard={},
                         testDetails=dict(progressMessages=["Done."]),
                         testSpecification=json.loads(json.dumps(spec)))
        execution["toolResultsStep"]["stepId"] = "bs.dabdc86a6fcf39ad"
        return matrix

    def test_service_assigned_history_ids_and_derived_fields_are_accepted(self):
        self.service_scope()
        self.assertTrue(self.api.readback(self.env))
        history = [call.args[1] for call in self.api.request.call_args_list if call.args[0] == self.api.HISTORY]
        self.assertEqual(["/toolresults/v1beta3/projects/my-project/histories/%s/executions?pageSize=1" % h
                          for h in self.SERVICE_HISTORIES], history[1:])
        for proof, expected in (("false", self.SERVICE_HISTORIES[0]), ("true", self.SERVICE_HISTORIES[1])):
            with self.subTest(proof=proof):
                self.remote.reset()
                session = self.session(APK_CONSUMER=proof)
                record = session.claim_or_recover()
                self.assertEqual(expected, json.loads(record)["historyId"])
                matrix = self.service_shape()
                target = self.root / ("service-" + proof)
                self.assertEqual(session.results, session.poll(record, target))
                self.assertEqual(matrix, json.loads(target.read_bytes()))
                self.assertFalse(session.results.endswith("/"))
                repeat = self.session(APK_CONSUMER=proof, GITHUB_RUN_ATTEMPT="2")
                self.assertEqual(record, repeat.claim_or_recover())
                self.assertEqual(1, self.remote.posts)

    def test_lost_reply_recovers_a_service_shaped_matrix(self):
        self.service_scope()
        with self.assertRaisesRegex(SystemExit, "FIREBASE_CANARY_LOST_REPLY"):
            self.session(FIREBASE_SUBMISSION_ENABLED="canary", FIREBASE_CANARY_PROOF="ordinary").claim_or_recover()
        self.service_shape()
        repeat = self.session(GITHUB_RUN_ATTEMPT="2", FIREBASE_SUBMISSION_ENABLED="false")
        record = repeat.claim_or_recover()
        self.assertEqual(repeat.results, repeat.poll(record, self.root / "recovered"))
        self.assertEqual(1, self.remote.posts)

    def test_unsafe_history_ids_are_refused_before_any_request(self):
        self.api.request.reset_mock()
        scope = json.loads(self.env["FIREBASE_PROOFS"])
        for bad in ("", ".", "..", ".bh", "bh.", "bh..c9", "bh/c9", "bh.c9/executions", "bh c9", "bh.c9?x=1",
                    "bh%2Ec9", 7, None, ["bh.c9"]):
            for key in ("ordinary", "sdk"):
                with self.subTest(bad=bad, key=key), self.assertRaises((ValueError, TypeError)):
                    self.api.readback({**self.env, "FIREBASE_PROOFS": json.dumps(dict(scope, **{key: bad}))})
        with self.assertRaises(ValueError):
            self.api.readback({**self.env, "FIREBASE_PROOFS": json.dumps(dict(scope, ordinary="bh.c9", sdk="bh.c9"))})
        self.api.request.assert_not_called()
        self.assertEqual(({}, 0), (self.remote.objects, self.remote.posts))

    def test_only_the_three_derived_fields_may_differ_from_the_request(self):
        for change in ("unknown-field", "empty-derived", "typed-derived", "execution-unknown", "execution-apk",
                       "outer-field", "double-slash", "other-directory", "history"):
            with self.subTest(change=change):
                self.remote.reset()
                session = self.session()
                record = session.claim_or_recover()
                matrix = self.service_shape()
                test = matrix["testSpecification"]["androidInstrumentationTest"]
                inner = matrix["testExecutions"][0]["testSpecification"]["androidInstrumentationTest"]
                storage = matrix["resultStorage"]
                if change == "unknown-field":
                    test["orchestratorOption"] = "USE_ORCHESTRATOR"
                if change == "empty-derived":
                    test["testRunnerClass"] = ""
                if change == "typed-derived":
                    test["appPackageId"] = ["io.github.example.evidence"]
                if change == "execution-unknown":
                    inner["testTargets"] = ["class other.Test"]
                if change == "execution-apk":
                    inner["testApk"]["gcsPath"] += "-foreign"
                if change == "outer-field":
                    matrix["testSpecification"]["testSetup"] = {"networkProfile": "LTE"}
                if change == "double-slash":
                    storage["googleCloudStorage"]["gcsPath"] += "/"
                if change == "other-directory":
                    storage["googleCloudStorage"]["gcsPath"] += "other/"
                if change == "history":
                    storage["toolResultsHistory"]["historyId"] = "h3"
                with self.assertRaises(ValueError):
                    session.poll(record, self.root / ("derived-" + change))
                self.assertFalse((self.root / ("derived-" + change)).exists())
                self.assertEqual(1, self.remote.posts)

    def unlink(self, state):
        """The service accepted the request but has not created the history execution yet."""
        self.linked = (self.remote.rows, json.loads(json.dumps(self.remote.matrix)))
        matrix = self.remote.matrix
        self.remote.rows = []
        matrix["state"] = state
        matrix.pop("testExecutions")
        matrix.pop("outcomeSummary")
        matrix["resultStorage"].pop("toolResultsExecution")

    def test_known_matrix_waits_for_its_history_execution_without_a_second_send(self):
        session = self.session()
        record = session.claim_or_recover()
        self.service_shape()
        self.unlink("VALIDATING")
        waits = []

        def advance(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                self.remote.matrix["state"] = "PENDING"
            if len(waits) == 4:
                self.remote.rows, linked = self.linked
                self.remote.matrix.clear()
                self.remote.matrix.update(linked)
        with patch.object(self.api.time, "sleep", side_effect=advance):
            self.assertEqual(session.results, session.poll(record, self.root / "waited"))
        self.assertEqual([20, 20, 20, 20], waits)
        self.assertEqual(1, self.remote.posts)
        self.assertEqual(self.remote.matrix, json.loads((self.root / "waited").read_bytes()))

    def test_unlinked_matrix_is_never_a_verdict_and_a_rejection_stays_rejected(self):
        for state in ("RUNNING", "FINISHED"):
            with self.subTest(state=state):
                self.remote.reset()
                session = self.session()
                record = session.claim_or_recover()
                self.unlink(state)
                if state == "FINISHED":
                    self.remote.matrix["outcomeSummary"] = "SUCCESS"
                with self.assertRaisesRegex(ValueError, "execution not visible"):
                    session.poll(record, self.root / ("unlinked-" + state))
                self.assertNotIn(session.prefix + "terminal.json", self.remote.objects)
        for change in ("apk", "history", "project", "other-matrix"):
            with self.subTest(change=change):
                self.remote.reset()
                session = self.session()
                record = session.claim_or_recover()
                self.unlink("PENDING")
                matrix = self.remote.matrix
                if change == "apk":
                    matrix["testSpecification"]["androidInstrumentationTest"]["appApk"]["gcsPath"] += "-foreign"
                if change == "history":
                    matrix["resultStorage"]["toolResultsHistory"]["historyId"] = "h3"
                if change == "project":
                    matrix["projectId"] = "other"
                if change == "other-matrix":
                    matrix["testMatrixId"] = "matrix-other"
                with self.assertRaises(ValueError):
                    session.poll(record, self.root / ("pending-" + change))
        self.remote.reset()
        session = self.session()
        record = session.claim_or_recover()
        self.unlink("INVALID")
        with self.assertRaisesRegex(ValueError, "ended INVALID"):
            session.poll(record, self.root / "invalid")
        self.assertIn(session.prefix + "terminal.json", self.remote.objects)
        self.remote.rows, linked = self.linked
        self.remote.matrix.clear()
        self.remote.matrix.update(linked)
        with self.assertRaisesRegex(ValueError, "terminal.json"):
            self.session(GITHUB_RUN_ATTEMPT="2").poll(record, self.root / "invalid")
        self.assertFalse((self.root / "invalid").exists())
        self.assertEqual(1, self.remote.posts)
        # Without a recorded ID an unlinked matrix cannot be found, and nothing is sent again.
        self.remote.reset()
        with self.assertRaisesRegex(SystemExit, "FIREBASE_CANARY_LOST_REPLY"):
            self.session(FIREBASE_SUBMISSION_ENABLED="canary", FIREBASE_CANARY_PROOF="ordinary").claim_or_recover()
        self.unlink("PENDING")
        with self.assertRaisesRegex(ValueError, "execution not visible"):
            self.session(GITHUB_RUN_ATTEMPT="2").claim_or_recover()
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
            # Object ACLs grant reads in the real bucket, which never lists this permission.
            return self.api.encode({"permissions": [s for s in self.bucket
                                                    if s not in (self.missing, "storage.objects.get")]})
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
            if self.missing == "storage.objects.get":
                raise ValueError(f"{host} HTTP 403, check storage.objects.get")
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
