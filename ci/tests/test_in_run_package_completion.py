"""In-run iOS package completion (9.5.7): real readers and digests over a synthetic GitHub run."""

from contextlib import ExitStack, nullcontext
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile

from ci import sdk_ios_original_package as reader  # puts ci/ on sys.path first
import in_run_package_completion as in_run
import product_reuse as products
import reuse_qualification as native
import runtime_reference_archive
from ci.tests import test_sdk_ios_completed_inputs as completed_inputs
from ci.tests.range_archive_support import BytesRangeArchive
from products.inventory import canonical_json_bytes, sha256_bytes
from products.registry import PHASE_INSTANCE_IDS
from products.restore import object_relative_path
from products.signing_isolation import SIGNING_SECRET


WORKFLOW, HEAD, BASE = "c" * 40, "d" * 40, "e" * 40
RUN, ATTEMPT = 8, 2
RESUME, COLLECT = "product-validation / product-resume", "product-validation / sdk-collect-5"
WORKERS = {"package": "product-validation / sdk-sdk-ios-package-ios",
           "binary": "product-validation / sdk-sdk-ios-binary-ios"}
CLOSURE_PATH = "product-resume-inputs/plan/product-reuse/retained-contract/capture/originals/contract-input/"


def stored(members):
    """One Actions-style upload: stored members, caller order."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    return output.getvalue()


class Source:
    """One artifact's bytes behind the official ranged reader."""
    range_etag = '"fixture-etag"'

    def __init__(self, raw):
        self.raw, self.range_readers, self.range_bytes = raw, 0, 0

    def range_body(self, begin, size):
        return self.raw[begin:begin + size]


class InRunPackageCompletionTest(unittest.TestCase):
    def setUp(self):
        # Six real receipts and canonical objects of P's exact predecessor closure.
        completed_inputs.CompletedAppleInputsTest.setUp(self)
        self.raw = self.selected.read_bytes()
        self.consumer = {**self.producer, "runId": RUN, "runAttempt": ATTEMPT}
        self.requests, self.resolved_by = [], RESUME
        self.uploads, self.jobs = {}, {}
        self.build()

    # --- synthetic GitHub ---------------------------------------------------------------------------------

    def result(self, resolved, rows=None):
        phases = []
        for identity in PHASE_INSTANCE_IDS:
            row = {**{key: getattr(identity, key) for key in products._IDENTITY_KEYS}, "buildKey": None,
                   "state": "waiting", "source": None, "transportSource": None, "receiptSha256": None,
                   "objectSha256": None, "misses": []}
            if identity in self.records and (resolved or identity != self.package):
                row.update(self.records[identity], state="retained")
            elif identity == self.package:
                row.update(state="build", buildKey=self.records[identity]["buildKey"])
            phases.append(row)
        return canonical_json_bytes({"schemaVersion": 1, "result": "build-required", "fullReuse": False,
            "phases": phases if rows is None else rows(phases), "continuationRequirements": [],
            "matrices": {"contract": [], "runtime": [], "sdk": []}})

    def build(self, **changes):
        contract = self.records[self.contract]
        receipts = {phase: canonical_json_bytes(self.receipts[in_run._CONTRACTS[phase]])
                    for phase in ("binary", "package", "validation", "metadata")}
        resume = {"product-resume-state/reuse-wave-result.json": self.result(self.resolved_by == RESUME),
            # A second capture may hold an older closure: only the admitted digest selects a receipt.
            "product-resume-inputs/older/execution-closure/receipts/package.json": b'{"older":1}\n',
            **{CLOSURE_PATH + f"execution-closure/receipts/{phase}.json": raw for phase, raw in receipts.items()},
            "product-resume-inputs/plan/product-reuse/carrier/" + object_relative_path(
                contract["buildKey"], contract["receiptSha256"]): self.objects[self.contract].read_bytes()}
        package = self.records[self.package]
        self.member = "shard/" + object_relative_path(package["buildKey"], package["receiptSha256"])
        worker = {"shard/phase-receipt.json": self.raw, self.member: self.objects[self.package].read_bytes(),
            "inputs/sdk-sdk-ios-binary-ios/phase-receipt.json": canonical_json_bytes(self.receipts[in_run.BINARY])}
        tree = self.producer["tree"]
        self.add(500, RUN, RESUME, f"codex-agent-product-resume-{tree}", {**resume, **changes.get("resume", {})})
        self.add(501, RUN, COLLECT, f"codex-agent-sdk-wave-5-state-{tree}-attempt-{ATTEMPT}",
                 {"runtime-state/reuse-wave-result.json": self.result(True), **changes.get("collect", {})})
        if self.resolved_by == RESUME:
            self.jobs.pop((RUN, COLLECT))
            self.uploads.pop(501)
        for identifier, phase, members in ((71, "package", {**worker, **changes.get("package", {})}),
                                           (70, "binary", {"shard/phase-receipt.json": b"{}\n"})):
            key = self.records[in_run.PACKAGE if phase == "package" else in_run.BINARY]["buildKey"]
            self.add(identifier, self.producer["runId"], WORKERS[phase],
                     f"codex-agent-sdk-worker-sdk-ios-{phase}-ios-{key.removeprefix('sha256:')}-{tree}-attempt-"
                     f"{self.producer['runAttempt']}", members)

    def add(self, identifier, run, job, name, members):
        raw = stored({path: value for path, value in members.items() if value is not None})
        attempt = ATTEMPT if run == RUN else self.producer["runAttempt"]
        self.jobs[run, job] = {"id": 9000 + identifier, "name": job, "run_id": run, "run_attempt": attempt,
            "head_sha": HEAD, "status": "completed", "conclusion": "success",
            "started_at": "2026-12-15T10:00:00Z", "completed_at": "2026-12-15T11:00:00Z"}
        url = f"https://api.github.com/repos/{native.REPOSITORY}/actions/artifacts/{identifier}"
        self.uploads[identifier] = ({"id": identifier, "name": name, "digest": sha256_bytes(raw), "expired": False,
            "size_in_bytes": len(raw), "created_at": "2026-12-15T10:30:00Z", "archive_download_url": url + "/zip",
            "workflow_run": {"id": run, "head_sha": HEAD}}, Source(raw))

    def run_record(self, run):
        return {"id": run, "run_attempt": ATTEMPT if run == RUN else self.producer["runAttempt"],
            "run_started_at": ("2026-12-15T11:30:00Z" if run == RUN and hasattr(self, "previous")
                               else "2026-12-15T09:00:00Z"),
            "path": ".github/workflows/ci.yml", "event": "pull_request", "head_sha": HEAD,
            "status": "in_progress" if run == RUN else "completed", "conclusion": None if run == RUN else "failure",
            "pull_requests": [{"number": 31, "head": {"sha": HEAD}, "base": {"sha": BASE, "ref": "main"}}],
            **{name: {"full_name": native.REPOSITORY, "fork": False} for name in ("repository", "head_repository")},
            "referenced_workflows": [{"path": f"{native.REPOSITORY}/.github/workflows/product-validation.yml@{WORKFLOW}",
                                      "sha": WORKFLOW}]}

    def api(self, url, _token):
        self.requests.append(url)
        path = url.removeprefix(f"https://api.github.com/repos/{native.REPOSITORY}/")
        if path.startswith("git/commits/"):
            return {"sha": self.producer["commit"], "tree": {"sha": self.producer["tree"]},
                    "parents": [{"sha": BASE}, {"sha": HEAD}]}
        if path.startswith("actions/artifacts/"):
            return json.loads(json.dumps(self.uploads[int(path.rpartition("/")[2])][0]))
        if path == f"actions/runs/{RUN}/attempts/1":
            return self.previous
        return self.run_record(int(path.split("/")[2]))

    def pages(self, url, key, _token):
        self.requests.append(url)
        run = int(url.split("/actions/runs/")[1].split("/")[0])
        if key == "jobs" and url.endswith(f"/actions/runs/{RUN}/attempts/1/jobs"):
            return list(self.prior_jobs.values())
        if key == "jobs":
            return [dict(job) for (owner, _), job in self.jobs.items() if owner == run]
        return [dict(value) for value, _ in self.uploads.values() if value["workflow_run"]["id"] == run]

    def environment(self, **changes):
        values = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_TOKEN": "synthetic",
                  "GITHUB_REPOSITORY": native.REPOSITORY, "GITHUB_RUN_ID": str(RUN),
                  "GITHUB_RUN_ATTEMPT": str(ATTEMPT), **changes}
        # No job-local evidence cache: every consumed byte must come through the observed upload.
        return patch.dict(os.environ, {name: value for name, value in values.items() if value is not None}, clear=True)

    def live(self, environment=None, **values):
        """Enter one invocation of one job of the live attempt."""
        stack = ExitStack()
        stack.enter_context(self.environment(**(environment or {})))
        stack.enter_context(patch.object(products, "api_json", self.api))
        stack.enter_context(patch.object(products, "paginated_items", self.pages))
        stack.enter_context(patch.object(runtime_reference_archive, "_Archive",
            side_effect=lambda artifact, token, **options: BytesRangeArchive(
                self.uploads[artifact["id"]][1], artifact, token, **options)))
        stack.enter_context(patch.object(products, "_validate_plan", return_value={
            "repository": native.REPOSITORY, "validationCommit": self.producer["commit"],
            "validationTree": self.producer["tree"], "event": "pull_request", "pullRequest": 31,
            "remoteBuildAuthorized": True}))
        stack.enter_context(in_run.in_run_package_scope({"repository_root": self.root, "plan": self.plan,
                                                         "trusted_workflow_sha": WORKFLOW, **values}))
        return stack

    def envelope(self):
        record = self.records[self.package]
        return {"receipt": self.receipts[self.package], "receiptBytes": self.raw,
                **{key: record[key] for key in ("receiptSha256", "objectSha256")}}

    def inputs(self, authority, **options):
        return reader.verified_completed_ios_package(self.plan, self.selected, completed_frozen=authority,
            repository_root=self.root, environ=os.environ, token="synthetic", trusted_workflow_sha=WORKFLOW, **options)

    # --- the admitted package -------------------------------------------------------------------------------

    def test_the_real_reader_consumes_a_package_either_first_job_admitted(self):
        for job in (RESUME, COLLECT):
            with self.subTest(job=job):
                self.resolved_by, self.uploads, self.jobs = job, {}, {}
                self.build()
                with self.live():
                    authority = in_run.in_run_package_completion(self.raw)
                    self.assertIs(type(authority), in_run.InRunPackageCompletion)
                    with self.inputs(authority) as selected:
                        self.assertEqual(self.raw, selected["receiptBytes"])
                        self.assertEqual(b"consumed exact product bytes",
                                         (selected["stage"] / "outputs/payload").read_bytes())
                        controls = (selected["completedCapture"] / "completed-package.json").read_bytes()
                # Byte-identical to what the pinned completion writes for the same originals, so a validation
                # produced here stays readable once that completion is rotated to these products.
                pinned = dict(artifactId=71, artifactSha256=self.uploads[71][0]["digest"], workflowSha=WORKFLOW)
                cap = native.CompletedFrozenReuse({"expectedResult": {"phases": list(self.records.values())}},
                    list(self.receipts.values()), native._COMPLETED_FROZEN, revision=self.producer["commit"], sdk={
                        "original": {"artifactId": 70, "artifactSha256": self.uploads[70][0]["digest"]},
                        "extension": {"spec": {"originals": [{**self.records[self.package], **pinned}]}}})
                self.cap = cap
                with completed_inputs.CompletedAppleInputsTest.seams(self), self.environment(), \
                        self.inputs(cap) as selected:
                    self.assertEqual((selected["completedCapture"] / "completed-package.json").read_bytes(), controls)

    def carried(self, gate=COLLECT):
        self.resolved_by, self.uploads, self.jobs, self.requests = gate, {}, {}, []
        self.build()
        if gate == COLLECT:
            upload = self.uploads[501][0]
            upload["name"] = upload["name"].replace("-attempt-2", "-attempt-1")
        self.previous = dict(self.run_record(RUN), run_attempt=1, run_started_at="2026-12-15T09:00:00Z",
                             status="completed", conclusion="failure")
        # GitHub changes the id and run_attempt, but preserves execution windows.
        self.prior_jobs = {job: dict(value, run_attempt=1, id=value["id"] - 200)
                           for (run, job), value in self.jobs.items() if run == RUN}

    def test_carried_admission_and_resumed_contract_keep_current_consumer(self):
        for gate in (COLLECT, RESUME):
            with self.subTest(gate=gate):
                self.carried(gate)
                with self.live():
                    authority = in_run.package_authority(None, self.raw)
                    self.assertIsInstance(authority, in_run.InRunPackageCompletion)
                    self.assertEqual(self.consumer, in_run.in_run_package_identity()["producer"])
                    with self.inputs(authority) as selected:
                        self.assertEqual(b"consumed exact product bytes", (selected["stage"] / "outputs/payload").read_bytes())
                    with self.assertRaisesRegex(ValueError, "another run attempt"):
                        authority.check_consumer({"kind": "ci", "producer": dict(self.consumer, runAttempt=1)})
                self.assertIn(f"/runs/{RUN}/attempts/1/jobs", " ".join(self.requests))

    def test_repeated_collector_reads_contract_from_carried_resume(self):
        self.carried()
        self.jobs[RUN, COLLECT].update(started_at="2026-12-15T12:00:00Z", completed_at="2026-12-15T13:00:00Z")
        self.prior_jobs[COLLECT].update(conclusion="failure")
        old, body = self.uploads[501]
        self.uploads[502] = (dict(old, id=502, created_at="2026-12-15T12:30:00Z",
            name=old["name"].replace("-attempt-1", "-attempt-2"),
            archive_download_url=old["archive_download_url"].replace("/501/", "/502/")), body)
        with self.live(), self.inputs(in_run.package_authority(None, self.raw)) as selected:
            self.assertEqual(self.raw, selected["receiptBytes"])
        self.assertIn("actions/artifacts/502", " ".join(self.requests))
        self.assertIn("actions/artifacts/500", " ".join(self.requests))
        self.assertNotIn("actions/artifacts/501", " ".join(self.requests))

    def test_rerun_resume_uses_only_the_actual_window_for_the_unsuffixed_name(self):
        self.carried(RESUME)
        old, body = self.uploads[500]
        self.jobs[RUN, RESUME].update(started_at="2026-12-15T12:00:00Z", completed_at="2026-12-15T13:00:00Z")
        self.uploads[502] = (dict(old, id=502, created_at="2026-12-15T12:30:00Z",
            archive_download_url=old["archive_download_url"].replace("/500/", "/502/")), body)
        with self.live():
            self.assertTrue(in_run.in_run_package_admitted(self.envelope()))
        self.assertIn("actions/artifacts/502", " ".join(self.requests))
        self.assertNotIn("actions/artifacts/500", " ".join(self.requests))
        self.uploads.pop(502)
        with self.live(), self.assertRaisesRegex(ValueError, "window"):
            in_run.in_run_package_admitted(self.envelope())

    def test_carried_admission_refuses_changed_origin_and_ambiguous_uploads(self):
        for case in ("workflow", "window", "projection", "head", "run", "failure", "boundary", "duplicate", "contract"):
            with self.subTest(case=case):
                self.carried()
                if case == "workflow":
                    self.previous["referenced_workflows"] = []
                elif case == "window":
                    self.uploads[501][0].update(created_at="2026-12-15T12:30:00Z")
                elif case == "projection":
                    self.prior_jobs[COLLECT].update(started_at="2026-12-15T10:01:00Z")
                elif case == "head":
                    self.prior_jobs[COLLECT].update(head_sha=BASE)
                elif case == "run":
                    self.previous.update(id=RUN + 1)
                elif case == "failure":
                    self.prior_jobs[COLLECT].update(conclusion="failure")
                elif case == "boundary":
                    self.previous.pop("run_started_at")
                else:
                    value, source = self.uploads[501 if case == "duplicate" else 500]
                    self.uploads[599] = (dict(value, id=599), source)
                with self.live(), self.assertRaises(ValueError):
                    in_run.in_run_package_completion(self.raw)

    def test_later_collector_execution_never_uses_earlier_state(self):
        for verdict in ("success", "failure"):
            with self.subTest(verdict=verdict):
                self.carried()
                self.jobs[RUN, COLLECT].update(started_at="2026-12-15T12:00:00Z",
                    completed_at="2026-12-15T13:00:00Z", conclusion=verdict)
                with self.live():
                    self.assertIsNone(in_run.in_run_package_completion(self.raw))
                self.assertNotIn("actions/artifacts/501", " ".join(self.requests))

    def test_one_invocation_observes_once_and_reads_only_what_it_consumes(self):
        with self.live():
            self.assertEqual([], self.requests)  # Entering the scope contacts nobody.
            self.assertTrue(in_run.in_run_package_admitted(self.envelope()))
            first = len(self.requests)
            self.assertEqual(0, self.uploads[71][1].range_bytes)  # An admission reads no package byte.
            self.assertTrue(in_run.in_run_package_admitted(self.envelope()))
            self.assertEqual(first, len(self.requests))
            authority = in_run.in_run_package_completion(self.raw)
            self.assertIs(authority, in_run.in_run_package_completion(self.raw))
            self.assertEqual(in_run.in_run_package_identity()["job"], RESUME)

    def test_no_observed_first_gate_means_the_complete_gate_runs(self):
        def job(**changes):
            return lambda: self.jobs[RUN, RESUME].update(changes)
        def rows(state):
            def change(phases):
                for row in phases:
                    if products._identity(row) == self.contract:
                        row.update(state=state, receiptSha256=None, objectSha256=None)
                return phases
            return lambda: self.build(resume={
                "product-resume-state/reuse-wave-result.json": self.result(True, change)})
        cases = {
            "job absent": lambda: self.jobs.pop((RUN, RESUME)),
            "job running": job(status="in_progress", conclusion=None),
            "job failed": job(conclusion="failure"), "job cancelled": job(conclusion="cancelled"),
            "job of an earlier attempt": job(run_attempt=ATTEMPT - 1),
            "no state published": lambda: self.uploads.pop(500),
            "state expired": lambda: self.uploads[500][0].update(expired=True),
            "predecessor unresolved": rows("build"),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.uploads, self.jobs = {}, {}
                self.build()
                change()
                with self.live():
                    self.assertFalse(in_run.in_run_package_admitted(self.envelope()))
                    self.assertIsNone(in_run.in_run_package_completion(self.raw))
                    self.assertIsNone(in_run.in_run_package_identity())

    def test_package_still_building_is_not_admitted_by_the_resume(self):
        self.resolved_by, self.uploads, self.jobs = COLLECT, {}, {}
        self.build()
        self.jobs[RUN, COLLECT].update(status="in_progress", conclusion=None)  # collect-5 asking about itself.
        with self.live():
            self.assertFalse(in_run.in_run_package_admitted(self.envelope()))

    def test_a_later_collector_never_passes_the_verdict_on(self):
        self.jobs.pop((RUN, RESUME))
        self.uploads.pop(500)
        for wave, identifier in ((6, 600), (9, 601), (10, 602)):
            self.add(identifier, RUN, f"product-validation / sdk-collect-{wave}",
                     f"codex-agent-sdk-wave-{wave}-state-{self.producer['tree']}-attempt-{ATTEMPT}",
                     {"runtime-state/reuse-wave-result.json": self.result(True)})
        with self.live():
            self.assertFalse(in_run.in_run_package_admitted(self.envelope()))

    def test_only_a_live_pull_request_attempt_is_asked(self):
        for name, environment, values in (
                ("local", {"GITHUB_ACTIONS": None}, {}), ("merge queue", {"GITHUB_EVENT_NAME": "merge_group"}, {}),
                ("dispatch", {"GITHUB_EVENT_NAME": "workflow_dispatch"}, {}), ("no token", {"GITHUB_TOKEN": None}, {}),
                ("other repository", {"GITHUB_REPOSITORY": "owner/fork"}, {}),
                ("no plan", {}, {"plan": None}), ("no pinned workflow", {}, {"trusted_workflow_sha": None})):
            with self.subTest(case=name), self.live(environment, **values):
                self.assertFalse(in_run.in_run_package_admitted(self.envelope()))
                self.assertEqual([], self.requests)
        self.assertIsNone(in_run.in_run_package_completion(self.raw))  # Outside any invocation.
        self.assertIsNone(in_run.completed_package_gates())

    def test_other_package_bytes_need_their_own_complete_gate(self):
        other = canonical_json_bytes({"another": "package"})
        with self.live():
            self.assertIsNone(in_run.in_run_package_completion(other))
            self.assertIsNone(in_run.in_run_package_completion(self.raw, sha256_bytes(b"other object")))
            self.assertFalse(in_run.in_run_package_admitted({**self.envelope(), "objectSha256": sha256_bytes(b"x")}))
            self.assertTrue(in_run.in_run_package_admitted(self.envelope()))

    # --- refusals -------------------------------------------------------------------------------------------

    def test_disagreeing_transport_fails_the_job_instead_of_falling_back(self):
        def republished():
            value, source = self.uploads[500]
            self.uploads[599] = ({**value, "id": 599}, source)
        def tampered():
            source = self.uploads[500][1]
            source.raw = source.raw[:200] + bytes([source.raw[200] ^ 1]) + source.raw[201:]
        cases = {
            "ambiguous": (republished, "ambiguous"),
            "tampered upload": (tampered, "full transport digest"),
            "uploaded outside its job": (lambda: self.uploads[500][0].update(created_at="2026-12-15T11:00:01Z"),
                                         "job-attempt window"),
            "uploaded by another head": (lambda: self.uploads[500][0].update(workflow_run={"id": RUN, "head_sha": BASE}),
                                         "transport identity"),
            "two jobs of that name": (lambda: self.jobs.update({(RUN, "again"): dict(self.jobs[RUN, RESUME])}), None),
            "no phase result": (lambda: self.build(resume={"product-resume-state/reuse-wave-result.json": None}),
                                "lacks its phase result"),
            "repeated phase": (lambda: self.build(resume={"product-resume-state/reuse-wave-result.json":
                self.result(True, lambda rows: [*rows, rows[0]])}), "repeats a phase"),
        }
        for name, (change, message) in cases.items():
            with self.subTest(case=name):
                self.uploads, self.jobs = {}, {}
                self.build()
                change()
                with self.live():
                    if message is None:
                        self.assertFalse(in_run.in_run_package_admitted(self.envelope()))
                        continue
                    with self.assertRaisesRegex(ValueError, message):
                        in_run.in_run_package_admitted(self.envelope())
        with self.live(trusted_workflow_sha="f" * 40), self.assertRaisesRegex(ValueError, "caller-pinned workflow"):
            in_run.in_run_package_admitted(self.envelope())

    def test_tampered_or_missing_originals_are_refused(self):
        contract = self.records[self.contract]
        body = "product-resume-inputs/plan/product-reuse/carrier/" + object_relative_path(
            contract["buildKey"], contract["receiptSha256"])
        receipt = CLOSURE_PATH + "execution-closure/receipts/validation.json"
        binary = "inputs/sdk-sdk-ios-binary-ios/phase-receipt.json"
        for name, changes, message in (
                ("contract receipt", {"resume": {receipt: b"{}\n"}}, "lacks its original Contract validation receipt"),
                ("contract receipt missing", {"resume": {receipt: None}}, "Contract validation receipt"),
                ("contract object", {"resume": {body: b"x" * 10}}, "immutable digest"),
                ("contract object missing", {"resume": {body: None}}, "lacks its original Contract object"),
                ("binary receipt", {"package": {binary: canonical_json_bytes(self.receipts[self.contract])}},
                 "binary receipt differs"),
                ("package object", {"package": {self.member: b"y" * self.objects[self.package].stat().st_size}},
                 "immutable digest")):
            with self.subTest(case=name):
                self.uploads, self.jobs = {}, {}
                self.build(**changes)
                with self.live(), self.assertRaisesRegex(ValueError, message):
                    with self.inputs(in_run.in_run_package_completion(self.raw)):
                        self.fail("tampered originals were consumed")

    def test_the_completion_answers_only_for_its_own_closure_attempt_and_invocation(self):
        with self.live():
            authority = in_run.in_run_package_completion(self.raw)
            _, rows = authority._values()
            self.assertEqual(set(in_run.CLOSURE), set(rows))
            other = next(identity for identity in PHASE_INSTANCE_IDS if identity not in rows)
            self.assertIsNone(authority.envelope({key: getattr(other, key) for key in products._IDENTITY_KEYS}))
            with self.assertRaisesRegex(ValueError, "admitted identity"):
                authority.envelope({**rows[self.package], "objectSha256": sha256_bytes(b"changed")})
            for producer in ({**self.consumer, "runAttempt": ATTEMPT + 1}, {**self.consumer, "runId": RUN + 1}):
                with self.assertRaisesRegex(ValueError, "another run attempt"):
                    authority.check_consumer({"kind": "ci", "producer": producer})
            with self.assertRaisesRegex(ValueError, "does not carry"):
                authority.capture_object(rows[in_run.BINARY], self.root / "never.zip", plan={},
                    producer=self.consumer, trusted_workflow_sha=WORKFLOW, token="synthetic")
            with patch.dict(os.environ, {SIGNING_SECRET: "synthetic"}):
                for question in (lambda: in_run.in_run_package_completion(self.raw), authority._values,
                                 lambda: in_run.in_run_package_admitted(self.envelope()),
                                 in_run.in_run_package_identity):
                    with self.assertRaisesRegex(ValueError, "signing-secret context"):
                        question()
        with self.assertRaisesRegex(ValueError, "outlived"):
            authority._values()
        with self.assertRaisesRegex(TypeError, "observed admitting job"):
            in_run.InRunPackageCompletion(None, rows, {}, {}, {}, object())

    def test_the_pinned_completion_wins_whenever_it_covers_the_package(self):
        with self.live():
            self.assertIs(self.cap, in_run.package_authority(self.cap, self.raw))
            self.assertEqual([], self.requests)
            contracts = list(in_run._CONTRACTS.values())
            uncovered = native.CompletedFrozenReuse(
                {"expectedResult": {"phases": [self.records[identity] for identity in contracts]}},
                [self.receipts[identity] for identity in contracts], native._COMPLETED_FROZEN,
                revision=self.producer["commit"])
            self.assertIs(type(in_run.package_authority(uncovered, self.raw)), in_run.InRunPackageCompletion)
            self.assertIs(type(in_run.package_authority(None, self.raw)), in_run.InRunPackageCompletion)

    def test_a_pinned_contract_is_read_from_its_pinned_original(self):
        # S98 (run 49711424296): the pins already retained the Contract, so the resume upload held its receipts only.
        contracts = list(in_run._CONTRACTS.values())
        body = "product-resume-inputs/plan/product-reuse/carrier/" + object_relative_path(
            *(self.records[self.contract][key] for key in ("buildKey", "receiptSha256")))
        def pins(identities):
            return native.CompletedFrozenReuse(
                {"expectedResult": {"phases": [self.records[identity] for identity in identities]}},
                [self.receipts[identity] for identity in identities], native._COMPLETED_FROZEN,
                revision=self.producer["commit"])
        read = []
        def capture(cap, record, destination, **values):
            read.append((products._identity(record), values["trusted_workflow_sha"]))
            Path(destination).write_bytes(self.objects[self.contract].read_bytes())
        self.uploads, self.jobs = {}, {}
        self.build(resume={body: None})
        with patch.object(native.CompletedFrozenReuse, "capture_object", capture):
            with self.live():
                in_run.attach_pinned_completion(pins(contracts))
                with self.inputs(in_run.in_run_package_completion(self.raw)) as selected:
                    self.assertEqual(self.raw, selected["receiptBytes"])
            self.assertEqual([(self.contract, WORKFLOW)], read)
            # Pins that do not cover the Contract change nothing: the upload stays the only source.
            with self.live(), self.assertRaisesRegex(ValueError, "lacks its original Contract object"):
                in_run.attach_pinned_completion(pins([in_run.BINARY]))
                with self.inputs(in_run.in_run_package_completion(self.raw)):
                    self.fail("an absent Contract object was consumed")
            self.assertEqual(1, len(read))
            # Pins for another Contract never stand in for the admitted one.
            changed = {**self.records[self.contract], "objectSha256": sha256_bytes(b"another object")}
            with self.live(), patch.dict(self.records, {self.contract: changed}):
                other = pins(contracts)
            with self.live(), self.assertRaisesRegex(ValueError, "exact proved identity"):
                in_run.attach_pinned_completion(other)
                with self.inputs(in_run.in_run_package_completion(self.raw)):
                    self.fail("another pinned Contract was consumed")
            self.assertEqual(1, len(read))
        # A stand-in is never asked for the Contract; an invocation that reads none is not disturbed by it.
        with self.live():
            in_run.attach_pinned_completion(object())
            with self.assertRaisesRegex(TypeError, "concrete pinned completion"):
                with self.inputs(in_run.in_run_package_completion(self.raw)):
                    self.fail("a stand-in completion supplied the Contract")
        in_run.attach_pinned_completion(pins(contracts))  # Outside an invocation there is nothing to attach to.

    def test_the_invocation_hands_its_pinned_completion_to_the_scope(self):
        arguments = {"repository_root": self.root, "plan": self.plan, "sdk_original_workflow_sha": WORKFLOW}
        for options, expected in (({"completed_frozen": self.cap}, self.cap), ({}, None),
                                  ({"completed_frozen_future": object()}, None)):
            with self.subTest(options=sorted(options)), self.environment(), patch.object(
                    native, "_completed_frozen_options", return_value=nullcontext(options)), \
                    native.completed_frozen_options(arguments) as given:
                self.assertIs(options, given)
                self.assertIs(expected, in_run._SCOPE.get().pinned)

    # --- wiring ---------------------------------------------------------------------------------------------

    def test_every_invocation_with_a_pinned_completion_slot_enters_the_scope(self):
        arguments = {"repository_root": self.root, "plan": self.plan, "sdk_original_workflow_sha": WORKFLOW}
        self.assertIsNone(in_run._SCOPE.get())
        with self.environment(), native.completed_frozen_options(arguments) as options:
            self.assertEqual({}, options)
            scope = in_run._SCOPE.get()
            self.assertEqual((self.plan, WORKFLOW), (scope._plan, scope._workflow))
            with native.completed_frozen_options(dict(arguments)):
                self.assertIsNot(scope, in_run._SCOPE.get())
            self.assertIs(scope, in_run._SCOPE.get())
        self.assertIsNone(in_run._SCOPE.get())

    def test_the_two_first_jobs_and_their_uploads_exist_in_the_workflow(self):
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/product-validation.yml").read_text()
        for job in (in_run._RESUME, in_run._COLLECT):
            self.assertIn(f"\n  {job.removeprefix('product-validation / ')}:\n", workflow)
        self.assertIn("name: codex-agent-product-resume-${{ needs.plan.outputs.validation_tree }}", workflow)
        collect = workflow.split("\n  sdk-collect-5:\n")[1].split("\n  sdk-ios-packages:\n")[0]
        self.assertIn("sdk-family: ios-package", collect)
        self.assertIn("wave: '5'", collect)


if __name__ == "__main__":
    unittest.main()
