"""Recover one protected Android test per PR and proof. Only the claim winner can submit."""

from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPSConnection, IncompleteRead
import io
import json
import os
from pathlib import Path
import re
import signal
from socket import gaierror
import subprocess
import sys
import time
from urllib.parse import quote, urlencode
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZipFile

TESTING = "testing.googleapis.com"
HISTORY = "toolresults.googleapis.com"
STORAGE = "storage.googleapis.com"
MANAGER = "cloudresourcemanager.googleapis.com"
CREATE = "cloudtestservice.matrices.create"
DEVICE = dict(androidModelId="SmallPhone.arm", androidVersionId="35", locale="en", orientation="portrait")
# The service assigns history IDs such as bh.0123456789abcdef. No empty, leading, trailing or doubled dot.
HISTORY_ID = r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*"
# The service derives these from the two submitted APKs and adds them to its copy of the request.
DERIVED = ("appPackageId", "testPackageId", "testRunnerClass")
WAITING = ("VALIDATING", "PENDING", "RUNNING")
REPOSITORY = "codex-agent-labs/codex-agent"
ID = "firebase-matrix-id.json"
# A later run of the same PR has other values here even when it submits the same test.
PER_RUN = {"runId", "publisher", "planArtifactId", "artifactId", "bindingSha256", "planSha256"}


def require(condition, reason):
    if not condition:
        raise ValueError(f"Firebase HOLD: {reason}")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return sha256(raw).hexdigest()


def decode(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate key")
        return obj
    return json.loads(raw, object_pairs_hook=unique)


def request(host, path, body=None, *, missing=None):
    """Retry reads, never POSTs, including when a response was truncated."""
    token = subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()
    require(token, "missing Google identity")
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json" if host in (TESTING, MANAGER) else "application/octet-stream"
    for delay in ((5, 30, None) if body is None else (None,)):
        connection = HTTPSConnection(host, timeout=30)
        try:
            connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status == 200:
                return response.read()
            if response.status == missing:
                return None
            if response.status == 403:
                # Name the required permission. A disabled API or a policy denial can also cause HTTP 403.
                permission = "access to testIamPermissions"
                if host == HISTORY:
                    permission = ("cloudtoolresults.settings.get" if path.endswith("/settings")
                                  else "cloudtoolresults.executions.list")
                elif host == TESTING:
                    permission = "cloudtestservice.matrices.get" if body is None else CREATE
                elif host == STORAGE and "/iam/testPermissions?" not in path:
                    permission = "storage.objects.get" if body is None else "storage.objects.create"
                raise ValueError(f"{host} HTTP 403, check {permission}")
            if response.status in (429, 500, 502, 503, 504):
                raise ConnectionError(f"{host} HTTP {response.status}")
            raise ValueError(f"{host} HTTP {response.status}")
        except (gaierror, ConnectionError, TimeoutError, IncompleteRead):
            if delay is None:
                raise
        finally:
            connection.close()
        time.sleep(delay)


@contextmanager
def deadline(seconds):
    def interrupted(*_):
        raise SystemExit("Firebase HOLD: interrupted write, reconcile the original slot")
    previous = signal.signal(signal.SIGALRM, interrupted)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def prior_receipts(run, proof, attempt):
    """GitHub receipts can veto a different ID but never grant permission to submit."""
    def api(path, *args):
        return subprocess.check_output(["gh", "api", *args, f"repos/{REPOSITORY}/actions/{path}"])
    pages = decode(api(f"runs/{run}/artifacts?per_page=100", "--paginate", "--slurp"))
    rows = [item for page in pages for item in page["artifacts"]]
    require(pages and all(p["total_count"] == len(rows) for p in pages)
            and len(rows) == len({row["id"] for row in rows}), "incomplete run artifacts")
    prefix = f"codex-agent-firebase-id-{proof}-attempt-"
    seen = set()
    for row in rows:
        if not row["name"].startswith(prefix):
            continue
        number = row["name"][len(prefix):]
        require(re.fullmatch("[1-9][0-9]*", number) and number not in seen and int(number) < attempt
                and row["workflow_run"]["id"] == int(run) and row["expired"] is False
                and type(row["id"]) is int and row["id"] > 0, "conflicting prior artifact")
        seen.add(number)
        supports_raw = subprocess.run(["gh", "api", "--allow-escape-sequences", "--help"],
                                      capture_output=True).returncode == 0
        data = api(f"artifacts/{row['id']}/zip", *(["--allow-escape-sequences"] if supports_raw else []))
        require("sha256:" + digest(data) == row["digest"], "prior artifact digest mismatch")
        with ZipFile(io.BytesIO(data)) as archive:
            require(archive.namelist() == [ID] and archive.getinfo(ID).file_size <= 4096,
                    "prior ID archive shape")
            yield archive.read(ID)


def approved(env):
    require(env.get("FIREBASE_PROOFS"), "missing protected proof configuration")
    authority = decode(env["FIREBASE_PROOFS"])
    number = authority["pullRequest"]
    require(type(number) is int and number > 0 and env["GITHUB_REPOSITORY"] == REPOSITORY,
            "invalid approved PR scope")
    if env["GITHUB_EVENT_NAME"] == "pull_request":
        require(env["PULL_REQUEST"] == str(number), "unapproved PR")
    elif env["GITHUB_EVENT_NAME"] == "merge_group":
        require(f"/pr-{number}-" in env["GITHUB_REF"], "unapproved merge group")
    else:
        require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch", "unapproved event")
    require(env["APK_CONSUMER"] in ("true", "false"), "ambiguous proof")
    proof = "sdk" if env["APK_CONSUMER"] == "true" else "ordinary"
    require(set(authority) == {"projectId", "serviceAccount", "provider", "bucket",
                                "pullRequest", "ordinary", "sdk"}
            and authority["ordinary"] != authority["sdk"]
            and all(type(authority[k]) is str and re.fullmatch(HISTORY_ID, authority[k])
                    for k in ("ordinary", "sdk")),
            "two distinct, dedicated histories required")
    project, bucket = authority["projectId"], authority["bucket"]
    require(project == env["GOOGLE_CLOUD_PROJECT"] and re.fullmatch("[a-z][a-z0-9-]+", project)
            and re.fullmatch("[a-z0-9][a-z0-9_.-]+[a-z0-9]", bucket)
            and authority["serviceAccount"] == env["GOOGLE_SERVICE_ACCOUNT"] != ""
            and authority["provider"] == env["WORKLOAD_IDENTITY_PROVIDER"] != "",
            "project or authentication mismatch")
    return authority, proof


def readback(env):
    """Test effective access on the approved project and bucket before staging any object."""
    authority, proof = approved(env)
    project, bucket = authority["projectId"], authority["bucket"]
    project_permissions = ["cloudtoolresults.executions.list", "cloudtoolresults.settings.get",
                     "cloudtestservice.matrices.get", CREATE]
    # The default Test Lab bucket is in a Google project and grants object reads through object ACLs only,
    # so the bucket never reports storage.objects.get. Claiming needs both staged APKs read back first.
    objects = ["storage.objects.list", "storage.objects.create"]

    def absent(host, path, required, body=None):
        grants = decode(request(host, path, body)).get("permissions", [])
        require(type(grants) is list and all(type(key) is str for key in grants), "invalid IAM response")
        return set(required) - set(grants)

    missing = absent(MANAGER, f"/v1/projects/{project}:testIamPermissions", project_permissions,
                     encode({"permissions": project_permissions}))
    permissions = urlencode({"permissions": objects}, doseq=True)
    missing |= absent(STORAGE, f"/storage/v1/b/{bucket}/iam/testPermissions?{permissions}", objects)
    can_create = CREATE not in missing
    if missing == {CREATE}:
        # Revoking creation does not strand an existing submission.
        key = quote(slot(authority["pullRequest"], proof) + "claim.json", safe="")
        if request(STORAGE, f"/storage/v1/b/{bucket}/o/{key}", missing=404) is not None:
            missing.clear()
    require(not missing, "missing or conditional permissions " + ", ".join(sorted(missing)))
    base = f"/toolresults/v1beta3/projects/{project}"
    require(decode(request(HISTORY, base + "/settings"))["defaultBucket"] == bucket, "bucket drift")
    for mode in ("ordinary", "sdk"):
        response = decode(request(HISTORY, f"{base}/histories/{authority[mode]}/executions?pageSize=1"))
        require(isinstance(response.get("executions", []), list), "invalid execution listing")
    return can_create


def slot(number, proof):
    return f"codex-agent/firebase/v1/{REPOSITORY}/pr-{number}/{proof}/"


class Session:
    def __init__(self, env, binding, plan, app, test):
        authority, self.proof = approved(env)
        number, project, bucket = authority["pullRequest"], authority["projectId"], authority["bucket"]
        self.can_create = env.get("FIREBASE_CAN_CREATE") == "true"
        require(all(re.fullmatch("[1-9][0-9]*", env[k]) for k in (
            "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "PLAN_ARTIFACT_ID", "ARTIFACT_ID"))
            and re.fullmatch("[a-f0-9]{40}", env["PUBLISHER_SHA"]), "invalid selectors")
        self.policy = env.get("FIREBASE_SUBMISSION_ENABLED", "")
        self.canary = self.policy == "canary" and env.get("FIREBASE_CANARY_PROOF") == self.proof
        self.run = env["GITHUB_RUN_ID"]
        self.attempt = int(env["GITHUB_RUN_ATTEMPT"])
        files = {f["relativePath"]: f for f in decode(binding)["files"]}
        self.apks = {"application.apk": app, "test.apk": test}
        for name, data in self.apks.items():
            require(files[name]["sha256"] == "sha256:" + digest(data) and files[name]["bytes"] == len(data),
                    "APK differs from input binding")
        self.api = f"/v1/projects/{project}/testMatrices"
        base = f"/toolresults/v1beta3/projects/{project}"
        require(decode(request(HISTORY, base + "/settings"))["defaultBucket"] == bucket, "bucket drift")
        self.history = dict(projectId=project, historyId=authority[self.proof])
        self.executions = f"{base}/histories/{self.history['historyId']}/executions"
        self.objects = f"/storage/v1/b/{bucket}/o"
        # Deliberately excludes mutable history, input, head, publisher, run and attempt IDs.
        self.prefix = slot(number, self.proof)
        root = f"gs://{bucket}/{self.prefix}"
        self.results = root + "results"
        self.body = {
            "projectId": project, "flakyTestAttempts": 0,
            "testSpecification": {
                "testTimeout": "900s", "disableVideoRecording": True, "disablePerformanceMetrics": True,
                "testSetup": {},  # No account means no automatic Google login.
                "androidInstrumentationTest": {"appApk": {"gcsPath": root + "application.apk"},
                                               "testApk": {"gcsPath": root + "test.apk"}}},
            "environmentMatrix": {"androidDeviceList": {"androidDevices": [DEVICE]}},
            "resultStorage": {"googleCloudStorage": {"gcsPath": self.results},
                              "toolResultsHistory": self.history}}
        self.intent = dict(authority=authority, repository=REPOSITORY, proof=self.proof, runId=self.run,
                           publisher=env["PUBLISHER_SHA"], planArtifactId=env["PLAN_ARTIFACT_ID"],
                           artifactId=env["ARTIFACT_ID"], bindingSha256=digest(binding),
                           planSha256=digest(plan), request=self.body)

    def read(self, name):
        key = quote(self.prefix + name, safe="")
        path = f"{self.objects}/{key}"
        meta = request(STORAGE, path, missing=404)
        if meta is None:
            return None, None
        obj = decode(meta)
        generation = obj["generation"]
        require(obj["bucket"] == self.intent["authority"]["bucket"] and obj["name"] == self.prefix + name
                and re.fullmatch("[1-9][0-9]*", generation), "object identity mismatch")
        data = request(STORAGE, path + "?alt=media&ifGenerationMatch=" + generation)
        require(len(data) == int(obj["size"]), "truncated object")
        return data, generation

    def insert(self, name, data):
        key = quote(self.prefix + name, safe="")
        return request(STORAGE, f"/upload{self.objects}?uploadType=media&name={key}&ifGenerationMatch=0",
                       data, missing=412) is not None

    def preserve(self, name, data):
        existing = self.read(name)[0]
        if existing is None:
            self.insert(name, data)
            existing = self.read(name)[0]
        require(existing == data, f"conflict in {name}")

    def seal(self, staging):
        generations = {}
        for name, data in self.apks.items():
            raw, generation = self.read(name)
            if raw is None and staging:
                self.insert(name, data)
                raw, generation = self.read(name)
            require(raw == data, "missing or changed submitted APK")
            generations[name] = generation
        return encode(dict(self.intent, generations=generations))

    def execution(self):
        rows, seen, token = [], set(), ""
        while True:
            require(token not in seen, "history pagination cycle")
            seen.add(token)
            path = self.executions + ("?pageToken=" + quote(token, safe="") if token else "")
            page = decode(request(HISTORY, path))
            rows.extend(page.get("executions", []))
            token = page.get("nextPageToken")
            if not token:
                break
        if not rows:
            return None
        require(len(rows) == 1, "more than one execution")
        row = rows[0]
        require(row.get("executionId") and re.fullmatch("matrix-[A-Za-z0-9_-]+", row.get("testExecutionMatrixId", "")),
                "incomplete history execution")
        return row["executionId"], row["testExecutionMatrixId"]


    def settings(self, raw, mid):
        """Identity, immutable request settings and result location of one matrix."""
        matrix = decode(raw)
        require(matrix["testMatrixId"] == mid and matrix["projectId"] == self.history["projectId"],
                "matrix identity mismatch")

        def check_spec(value):
            # An empty TestSetup can be omitted by protobuf JSON encoders.
            spec = dict(value)
            spec.setdefault("testSetup", {})
            test = spec.get("androidInstrumentationTest")
            if type(test) is dict:
                test = dict(test)
                for key in DERIVED:
                    derived = test.pop(key, "derived")
                    require(type(derived) is str and derived, "matrix test settings")
                spec["androidInstrumentationTest"] = test
            require(encode(spec) == encode(self.body["testSpecification"]), "matrix test settings")

        check_spec(matrix["testSpecification"])
        require(encode(matrix["environmentMatrix"]) == encode(self.body["environmentMatrix"])
                and encode(matrix.get("flakyTestAttempts", 0)) == b"0", "device or retry policy")
        results = matrix["resultStorage"]
        # The service can return the same directory with one trailing slash.
        require((results["googleCloudStorage"] == self.body["resultStorage"]["googleCloudStorage"]
                 or results["googleCloudStorage"] == {"gcsPath": self.results + "/"})
                and results["toolResultsHistory"] == self.history, "execution or results path mismatch")
        return matrix, results, check_spec

    def unlinked(self, mid):
        """A known matrix the service has not linked to a history execution yet. Never a verdict."""
        raw = request(TESTING, self.api + "/" + mid)
        matrix, results, _ = self.settings(raw, mid)
        if "toolResultsExecution" in results or matrix["state"] in ("RUNNING", "FINISHED"):
            return None
        if matrix["state"] in WAITING:
            require(self.read("terminal.json")[0] is None, "terminal matrix reverted to pending")
        else:
            # Rejected before any device ran. Seal it so a later read cannot observe another verdict.
            self.preserve("terminal.json", raw)
        return raw

    def observed(self, required_id=None):
        """One execution, both directions, for the immutable submitted inputs."""
        for pause in (5, 15, 30, None):
            observed = self.execution()
            if observed:
                break
            if required_id:
                raw = self.unlinked(required_id)
                if raw is not None:
                    return required_id, raw
            require(pause, "execution not visible, reconcile later without submitting")
            time.sleep(pause)
        eid, mid = observed
        require(required_id in (None, mid), "execution contradicts recorded matrix")
        raw = request(TESTING, self.api + "/" + mid)
        matrix, results, check_spec = self.settings(raw, mid)
        link = dict(self.history, executionId=eid)
        require(results["toolResultsExecution"] == link, "execution or results path mismatch")
        if matrix["state"] == "FINISHED":
            require(len(matrix["testExecutions"]) == 1, "wrong execution count")
            test = matrix["testExecutions"][0]
            step = test["toolResultsStep"]
            check_spec(test["testSpecification"])
            require(test["state"] == "FINISHED" and test["matrixId"] == mid
                    and test["projectId"] == self.history["projectId"]
                    and test["environment"] == {"androidDevice": DEVICE}
                    and step.get("stepId") and all(step.get(k) == v for k, v in link.items()),
                    "device execution mismatch")
        # Also seal a terminal result seen while recovering a lost ID, before any
        # subsequent attempt can observe a different verdict for that matrix.
        if matrix["state"] in WAITING:
            require(self.read("terminal.json")[0] is None, "terminal matrix reverted to pending")
        else:
            self.preserve("terminal.json", raw)
        return mid, raw

    def receipt(self, sealed, mid):
        require(re.fullmatch("matrix-[A-Za-z0-9_-]+", mid), "invalid matrix ID")
        return encode(dict(self.history, requestId=str(uuid5(NAMESPACE_URL, sealed.decode())),
                           testMatrixId=mid, claimSha256=digest(sealed)))

    def owner(self, claimed, sealed):
        """Return the claim that owns this slot. Reads only, so another run can never submit.

        An earlier run of this PR stays the owner. A later run may use its test only when the
        approval, request and staged APK generations are the same and the test already passed.
        """
        if claimed == sealed:
            return claimed
        reason = "original claim differs, do not issue a replacement"
        require(claimed is not None, "missing claim")
        original, current = decode(claimed), decode(sealed)
        require(encode(original) == claimed and set(original) == set(current)
                and all(encode(original[key]) == encode(current[key]) for key in set(current) - PER_RUN)
                and all(type(original[key]) is str for key in PER_RUN)
                and re.fullmatch("[1-9][0-9]*", original["runId"])
                and int(original["runId"]) < int(self.run), reason)
        record, terminal = self.read("matrix-id.json")[0], self.read("terminal.json")[0]
        require(record is not None and terminal is not None, reason + " (no recorded verdict)")
        verdict = decode(terminal)
        require(record == self.receipt(claimed, verdict["testMatrixId"])
                and (verdict["state"], verdict.get("outcomeSummary")) == ("FINISHED", "SUCCESS"),
                reason + " (it did not pass)")
        return claimed

    def claim_or_recover(self):
        claimed, _ = self.read("claim.json")
        record, _ = self.read("matrix-id.json")
        for prior in prior_receipts(self.run, self.proof, self.attempt):
            require(prior == record, "prior GitHub/GCS matrix ID conflict")
        if claimed is None:
            require(self.policy == "true" or self.canary, "submission disabled")
            require(self.can_create, "no verified permission " + CREATE)
            require(record is None and self.read("terminal.json")[0] is None
                    and self.execution() is None, "lost claim or previously used history")
            sealed = self.seal(staging=True)
            request_id = str(uuid5(NAMESPACE_URL, sealed.decode()))
            with deadline(5):
                # Even a 412 for byte-identical data does not grant ownership.
                require(self.insert("claim.json", sealed), "claim race, reconcile only")
            with deadline(30):
                response = request(TESTING, self.api + "?requestId=" + request_id, encode(self.body))
            if self.canary:
                raise SystemExit("FIREBASE_CANARY_LOST_REPLY: rerun this job, never replace the claim")
            created = decode(response)
            require(created["projectId"] == self.history["projectId"], "create returned another project")
            proposed = self.receipt(sealed, created["testMatrixId"])
        else:
            sealed = self.owner(claimed, self.seal(staging=False))
            run = decode(sealed)["runId"]
            if run != self.run:
                receipts = list(prior_receipts(run, self.proof, float("inf")))
                require(receipts and all(prior == record for prior in receipts),
                        "original run has no matching GitHub receipt")
            mid, _ = self.observed(decode(record)["testMatrixId"] if record else None)
            proposed = self.receipt(sealed, mid)
        if record is None:
            with deadline(10):
                self.preserve("matrix-id.json", proposed)
        else:
            require(proposed == record, "saved matrix ID conflict")
        return proposed

    def poll(self, record, matrix_file):
        mid = decode(record)["testMatrixId"]
        current = self.seal(staging=False)
        sealed = self.owner(self.read("claim.json")[0], current)
        require(self.receipt(sealed, mid) == record and
                self.read("matrix-id.json")[0] == record, "missing or changed ID or claim")
        while True:
            _, raw = self.observed(mid)
            matrix = decode(raw)
            if matrix["state"] not in WAITING:
                break
            time.sleep(20)
        require(matrix["state"] == "FINISHED" and matrix.get("outcomeSummary") == "SUCCESS",
                f"{mid} ended {matrix['state']} {matrix.get('outcomeSummary')}")
        require(self.seal(staging=False) == current and self.read("claim.json")[0] == sealed
                and self.read("matrix-id.json")[0] == record, "submission changed while waiting")
        matrix_file.write_bytes(raw)
        return self.results


def main(action, app=None, test=None):
    if action == "readback":
        print("true" if readback(os.environ) else "false")
        return
    workspace = Path("build/ci")
    session = Session(os.environ, (workspace / "firebase/input-binding.json").read_bytes(),
                      (workspace / "plan/impact-plan.json").read_bytes(), Path(app).read_bytes(),
                      Path(test).read_bytes())
    temp = Path(os.environ["RUNNER_TEMP"])
    if action == "claim-or-recover":
        raw = session.claim_or_recover()
        (temp / ID).write_bytes(raw)
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("matrix-id=" + decode(raw)["testMatrixId"], file=out)
    elif action == "poll":
        record = (temp / ID).read_bytes()
        require(decode(record)["testMatrixId"] == os.environ["MATRIX_ID"], "step output disagreement")
        print(session.poll(record, temp / "firebase-test-matrix.json"))
    else:
        raise ValueError("unexpected Firebase action")


if __name__ == "__main__":
    main(*sys.argv[1:])
