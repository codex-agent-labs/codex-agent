"""Carry one complete iOS package gate forward inside one CI run attempt (Phase 9.5.7).

The original iOS package P is the campaign's largest original: its complete gate reads about 20 GB, needs about
77 GB of scratch and runs for more than half an hour. Every collector after P holds P in its scope, so a fresh
campaign replayed that same gate in some fifteen jobs, several times in each, and a fresh iOS validation had to
carry P's whole history (33 GB per target against an 8 GiB upload bound).

The gate itself does not move or shrink. The first job whose state resolves P still runs it in full: that is
``product-resume`` for a P recovered from an earlier run, ``sdk-collect-5`` for a P built in this run. Only after
it passes does that job publish its state, whose result lists P's build key, receipt and object digests, and only
then does GitHub record the job's success and the upload's digest. A later job of the SAME run observes
exactly that (fixed job name, success, caller-pinned workflow, official upload digest, job window), reads the
rows from the digest-checked upload, and hashes every byte of P and of the Contract it consumes against them.
This is the authority the same jobs already give each other's uploads; P's history is just not replayed again.

Only a current successful job can point back to its exact earlier execution via GitHub's unchanged job window.
No file, argument or retained record selects this authority, and it never crosses a run. Outside a
live pull-request attempt, before an admitting job has succeeded, or for any other package bytes the answer is
``None`` and the caller runs the complete original gate.
"""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import sys
import tempfile
import threading
import zipfile

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from products.inventory import (
    canonical_json_bytes, load_canonical_json_bytes, read_regular_file_bytes, require_array, require_exact_keys,
    require_integer, require_sha256, sha256_bytes, verified_zip_contents,
)
from products.receipt import validate_phase_receipt
from products.registry import PhaseInstanceId
from products.restore import object_relative_path
from products.signing_isolation import require_no_signing_secret
from runtime_reference_transport import count


PACKAGE = PhaseInstanceId("sdk", "sdk-ios", "package", "ios")
BINARY = PhaseInstanceId("sdk", "sdk-ios", "binary", "ios")
CONTRACT = PhaseInstanceId("contract", "contract", "binary", "common")
_CONTRACTS = {phase: PhaseInstanceId("contract", "contract", phase, "common")
              for phase in ("binary", "package", "validation", "metadata")}
CLOSURE = (PACKAGE, BINARY, *_CONTRACTS.values())
_DIGESTS = ("buildKey", "receiptSha256", "objectSha256")
_RECEIPT_LIMIT = 16 * 1024 * 1024
# Only the two jobs that can be the first to resolve P. A later collector is deliberately absent: it would pass on
# a verdict it merely received, and this authority must always rest on a job that ran the complete gate itself.
_COLLECT = "product-validation / sdk-collect-5"
_RESUME = "product-validation / product-resume"
_SEAL = object()
_SCOPE = ContextVar("in_run_ios_package_scope", default=None)


def _upload_name(job, producer):
    return (f"codex-agent-sdk-wave-5-state-{producer['tree']}-attempt-{producer['runAttempt']}" if job == _COLLECT
            else f"codex-agent-product-resume-{producer['tree']}")


def _state_member(job):
    return ("runtime-state" if job == _COLLECT else "product-resume-state") + "/reuse-wave-result.json"


def _phase_rows(raw):
    """P's closure from one admitting job's result, or None while any of it is unresolved."""
    import product_reuse as products
    result = require_exact_keys(load_canonical_json_bytes(raw), products._REUSE_RESULT_KEYS, "Admitting job result")
    if require_integer(result["schemaVersion"], "Admitting job result schema", 1) != 1:
        raise ValueError("Unsupported admitting job result")
    rows = {}
    for value in require_array(result["phases"], "Admitting job phases"):
        row = require_exact_keys(value, products._REUSE_PHASE_KEYS, "Admitting job phase")
        identity = products._identity(row)
        if identity in rows:
            raise ValueError("Admitting job result repeats a phase")
        rows[identity] = row
    if any(identity not in rows or rows[identity]["state"] not in {"retained", "reused"} for identity in CLOSURE):
        return None
    return {identity: {**{key: rows[identity][key] for key in products._IDENTITY_KEYS},
                       **{key: require_sha256(rows[identity][key], "Admitted iOS package " + key) for key in _DIGESTS}}
            for identity in CLOSURE}


class InRunPackageCompletion:
    """The admitted closure of P for one live attempt; consumed bodies stay digest-checked.

    It answers the same questions as the pinned ``CompletedFrozenReuse`` for P's closure, and nothing else: no
    other phase is ever covered, and the type stays separate so no pinned-completion site accepts it by accident.
    """
    __slots__ = ("_scope", "_rows", "_receipts", "_locators", "_member")

    def __init__(self, scope, rows, receipts, locators, member, seal):
        if seal is not _SEAL:
            raise TypeError("In-run package completion requires its observed admitting job")
        self._scope, self._rows = scope, canonical_json_bytes([rows[identity] for identity in CLOSURE])
        self._receipts, self._locators = dict(receipts), canonical_json_bytes(locators)
        self._member = canonical_json_bytes(member)

    @property
    def _revision(self):
        return self._scope.producer["commit"]

    def _values(self):
        self._scope.require_live()
        return None, dict(zip(CLOSURE, load_canonical_json_bytes(self._rows)))

    def locators(self):
        """P's and B's original uploads, in the form the retained validation controls record."""
        return load_canonical_json_bytes(self._locators)

    def check_consumer(self, consumer):
        self._scope.require_live()
        if (type(consumer) is not dict or consumer.get("kind") != "ci"
                or canonical_json_bytes(consumer.get("producer")) != canonical_json_bytes(self._scope.producer)):
            raise ValueError("In-run package completion belongs to another run attempt")

    def envelope(self, record):
        import product_reuse as products
        identity = products._identity(record)
        _, rows = self._values()
        if identity not in rows:
            return None
        if any(record.get(key) != rows[identity][key] for key in _DIGESTS):
            raise ValueError("In-run package closure differs from its admitted identity")
        raw = self._receipts[identity]
        return {"receipt": validate_phase_receipt(load_canonical_json_bytes(raw)), "receiptBytes": raw,
                "receiptSha256": rows[identity]["receiptSha256"], "objectSha256": rows[identity]["objectSha256"]}

    def capture_object(self, record, destination, *, plan, producer, trusted_workflow_sha, token):
        """Fetch P's or the Contract's consumed object; the caller still verifies the object itself.

        Same call as ``CompletedFrozenReuse.capture_object``. The scope already fixed the plan and the workflow.
        """
        import hydrated_evidence
        import product_reuse as products
        from runtime_reference_archive import copy_reference_member, open_reference_archive
        self.check_consumer({"kind": "ci", "producer": producer})
        identity = products._identity(record)
        if identity not in (PACKAGE, CONTRACT) or self.envelope(record) is None:
            raise ValueError("In-run package completion does not carry this object")
        if identity == CONTRACT:
            row = self._values()[1][CONTRACT]
            pinned = self._scope.pinned_contract(row, self._receipts[CONTRACT])
            if pinned is None:
                self._scope.copy_contract_object(row, Path(destination))
            else:
                pinned.capture_object(row, destination, plan=plan, producer=producer,
                                      trusted_workflow_sha=trusted_workflow_sha, token=token)
            return
        member = load_canonical_json_bytes(self._member)
        if hydrated_evidence.copy(member, destination):
            count("sdkObjectCacheHitBytes", member["bytes"])
            return
        artifact = self._scope.artifact(self.locators()["packageArtifact"])
        with open_reference_archive(artifact, token, **products._worker_upload_reference_limits(PACKAGE)) as (
                archive, stream):
            copy_reference_member(archive, member["relativePath"], Path(destination), member)
            count("sdkObjectOriginalRangeBytes", stream.transferred)
        hydrated_evidence.retain(member, destination)


class _Scope:
    """One process's question to its own run attempt, asked only when P is actually consumed."""

    def __init__(self, scratch, *, repository_root, plan, trusted_workflow_sha):
        self._scratch, self._root, self._plan = scratch, repository_root, plan
        self._token, self._workflow = os.environ.get("GITHUB_TOKEN", ""), trusted_workflow_sha
        self._lock, self._open = threading.RLock(), True
        self._admitted, self._completions, self._resume = None, {}, None
        self.producer, self.gates, self.pinned = None, set(), None

    def close(self):
        self._open = False

    def require_live(self):
        require_no_signing_secret(os.environ)
        if not self._open:
            raise ValueError("In-run package completion outlived its consumer")

    def artifact(self, locator):
        import product_reuse as products
        artifact = products.api_json(f"https://api.github.com/repos/{self.producer['repository']}/actions/artifacts/"
                                     f"{locator['artifactId']}", self._token)
        if (type(artifact) is not dict or artifact.get("id") != locator["artifactId"]
                or artifact.get("digest") != locator["artifactSha256"] or artifact.get("expired") is not False):
            raise ValueError("Original iOS package upload changed after its observation")
        return artifact

    def _capture(self, job, jobs):
        """Download one admitting job's whole upload through the ordinary same-run upload gates."""
        import product_reuse as products
        from runtime_reference_archive import download_archive
        selected = [value for value in jobs if type(value) is dict and value.get("name") == job]
        if (len(selected) != 1 or selected[0].get("status") != "completed"
                or selected[0].get("conclusion") != "success"
                or selected[0].get("run_attempt") != self.producer["runAttempt"]):
            return None
        # Bind the carried execution without changing the live consumer or any receipt.
        origin, observation = products._contract_origin(self.producer, job,
            ".github/workflows/product-validation.yml", self._workflow, self._token)
        name = _upload_name(job, origin)
        listed = [value for value in products.paginated_items(
            f"https://api.github.com/repos/{self.producer['repository']}/actions/runs/{self.producer['runId']}/artifacts",
            "artifacts", self._token) if type(value) is dict and value.get("name") == name
            and value.get("expired") is False]
        if not listed:
            return None  # This route publishes no state here, so there is no verdict to carry.
        # A suffix identifies only one attempt. The unsuffixed resume name can recur
        # on a rerun, but exactly one upload must fall inside the successful execution.
        if len(listed) == 1:
            products._require_artifact_job_window(observation, job, listed[0])
        elif job == _COLLECT or self.producer["runAttempt"] == 1:
            raise ValueError("Admitting job upload is ambiguous")
        artifact = products._contract_listed_upload(origin, observation, job, name, self._token, listed=listed)
        archive = self._scratch / ("resume.zip" if job == _RESUME else "collect-5.zip")
        download_archive(artifact, self._token, archive, max_bytes=products._CATALOG_LIMIT)
        return archive

    def _observe(self):
        """Return (job, rows) from the one observed job that ran P's complete gate, or ()."""
        import product_reuse as products
        if (self._plan is None or self._workflow is None or not self._token
                or os.environ.get("GITHUB_ACTIONS") != "true"
                or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"):
            return ()
        plan = products._validate_plan(self._plan, self._root)
        producer = products._consumer(plan, os.environ)["producer"]
        if (plan["remoteBuildAuthorized"] is not True or producer["event"] != "pull_request"
                or os.environ.get("GITHUB_REPOSITORY") != producer["repository"]):
            return ()
        self.producer = producer
        jobs = products.paginated_items(f"https://api.github.com/repos/{producer['repository']}/actions/runs/"
            f"{producer['runId']}/attempts/{producer['runAttempt']}/jobs", "jobs", self._token)
        for job in (_COLLECT, _RESUME):
            archive = self._capture(job, jobs)
            if job == _RESUME:
                self._resume = archive
            if archive is None:
                continue
            member = _state_member(job)
            _, contents, _ = verified_zip_contents(archive, retained_paths=(member,), allow_empty_members=True,
                                                   **products._CATALOG_ZIP_LIMITS)
            if member not in contents:
                raise ValueError("Admitting job upload lacks its phase result")
            rows = _phase_rows(contents[member])
            if rows is not None:
                print(f"[route:in-run-ios-package:admitted] {job} ran the complete gate for "
                      f"{rows[PACKAGE]['receiptSha256']}", file=sys.stderr, flush=True)
                count("inRunPackageAdmissions")
                return job, rows
        return ()

    def _resume_archive(self):
        import product_reuse as products
        if self._resume is None:
            jobs = products.paginated_items(
                f"https://api.github.com/repos/{self.producer['repository']}/actions/runs/"
                f"{self.producer['runId']}/attempts/{self.producer['runAttempt']}/jobs", "jobs", self._token)
            self._resume = self._capture(_RESUME, jobs)
            if self._resume is None:
                raise ValueError("In-run iOS package lacks the observed resumed Contract originals")
        return self._resume

    def _contract_receipts(self, rows):
        """The Contract's original receipts, selected from the resumed closure by admitted digest alone."""
        receipts = {}
        with zipfile.ZipFile(self._resume_archive()) as archive:
            for phase, identity in _CONTRACTS.items():
                for entry in archive.infolist():
                    if (entry.filename.endswith(f"/execution-closure/receipts/{phase}.json")
                            and 0 < entry.file_size <= _RECEIPT_LIMIT):
                        raw = archive.read(entry)
                        if sha256_bytes(raw) == rows[identity]["receiptSha256"]:
                            receipts[identity] = raw
                            break
                else:
                    raise ValueError(f"In-run iOS package lacks its original Contract {phase} receipt")
        return receipts

    def pinned_contract(self, row, receipt_bytes):
        """The pinned completion when it proves exactly this Contract, else None.

        A Contract resumed under the pins travels as receipts only: the resume upload of S98 (run 49711424296) held
        no Contract object, and every iOS validation would have failed here. Its body then comes from the pinned
        original, through the completion's own authentication.
        """
        from reuse_qualification import CompletedFrozenReuse
        if self.pinned is not None and type(self.pinned) is not CompletedFrozenReuse:
            raise TypeError("Only a concrete pinned completion can supply the in-run Contract")
        if self.pinned is None or CONTRACT not in self.pinned._values()[1]:
            return None
        if self.pinned.envelope(row, receipt_bytes) is None:
            raise ValueError("Pinned Contract lacks its exact admitted receipt")
        return self.pinned

    def copy_contract_object(self, row, destination):
        from runtime_reference_archive import copy_reference_member
        suffix = "/" + object_relative_path(row["buildKey"], row["receiptSha256"])
        with zipfile.ZipFile(self._resume_archive()) as archive:
            names = [entry.filename for entry in archive.infolist() if entry.filename.endswith(suffix)]
            if not names:
                raise ValueError("In-run iOS package lacks its original Contract object")
            copy_reference_member(archive, names[0], destination,
                {"relativePath": names[0], "bytes": archive.getinfo(names[0]).file_size, "sha256": row["objectSha256"]})

    def _complete(self, rows, raw):
        import product_reuse as products
        from runtime_reference_archive import open_reference_archive
        from sdk_apple_upload_locator import locate_original_apple_upload
        receipts = {PACKAGE: raw, **self._contract_receipts(rows)}
        locators = {}
        for identity, name in ((PACKAGE, "packageArtifact"), (BINARY, "binaryArtifact")):
            if identity == BINARY:
                with open_reference_archive(self.artifact(locators["packageArtifact"]), self._token,
                        **products._worker_upload_reference_limits(PACKAGE)) as (archive, _stream):
                    entry = archive.getinfo("inputs/sdk-sdk-ios-binary-ios/phase-receipt.json")
                    if not 0 < entry.file_size <= _RECEIPT_LIMIT:
                        raise ValueError("In-run iOS binary receipt exceeds its bound")
                    receipts[BINARY] = archive.read(entry)
                    path = "shard/" + object_relative_path(rows[PACKAGE]["buildKey"], rows[PACKAGE]["receiptSha256"])
                    member = {"relativePath": path, "bytes": archive.getinfo(path).file_size,
                              "sha256": rows[PACKAGE]["objectSha256"]}
                if sha256_bytes(receipts[BINARY]) != rows[BINARY]["receiptSha256"]:
                    raise ValueError("In-run iOS binary receipt differs from its admitted identity")
            receipt = self._scratch / (identity.phase + "-receipt.json")
            receipt.write_bytes(receipts[identity])
            located = locate_original_apple_upload(receipt, trusted_workflow_sha=self._workflow,
                                                   environ=os.environ, token=self._token)
            locators[name] = {"artifactId": located["artifact_id"], "artifactSha256": located["artifact_sha256"]}
        for identity, value in receipts.items():
            receipt = validate_phase_receipt(load_canonical_json_bytes(value))
            if products._identity(receipt) != identity or receipt["buildKey"] != rows[identity]["buildKey"]:
                raise ValueError("In-run iOS package receipt changes its admitted phase")
        return InRunPackageCompletion(self, rows, receipts, locators, member, _SEAL)

    def completion(self, receipt_bytes, object_sha256, *, complete):
        """The completion for exactly these package bytes; ``complete=False`` only asks whether they are admitted."""
        self.require_live()
        with self._lock:
            if self._admitted is None:
                self._admitted = self._observe()
            if not self._admitted:
                return None
            job, rows = self._admitted
            if (sha256_bytes(receipt_bytes) != rows[PACKAGE]["receiptSha256"]
                    or object_sha256 not in (None, rows[PACKAGE]["objectSha256"])):
                print("::warning::[route:in-run-ios-package:other-bytes] this job selected another iOS package; "
                      "its complete gate runs here", file=sys.stderr, flush=True)
                return None
            if not complete:
                return job, rows
            if receipt_bytes not in self._completions:
                self._completions[receipt_bytes] = self._complete(rows, receipt_bytes)
            return self._completions[receipt_bytes]

    def identity(self):
        self.require_live()
        with self._lock:
            if self._admitted is None:
                self._admitted = self._observe()
            if not self._admitted:
                return None
            job, rows = self._admitted
            return {"job": job, "producer": self.producer, "rows": [rows[identity] for identity in CLOSURE]}


@contextmanager
def in_run_package_scope(values):
    """Let this invocation ask its own run attempt about P. Entering reads nothing and contacts nobody."""
    plan = values.get("plan")
    if plan is None and values.get("input_root") is not None:
        plan = Path(values["input_root"]) / "product-resume-inputs/plan/impact-plan.json"
    with ExitStack() as stack:
        scope = _Scope(Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="in-run-ios-package-"))).resolve(),
            repository_root=Path(values.get("repository_root") or Path(__file__).resolve().parents[1]),
            plan=None if plan is None else Path(plan),
            trusted_workflow_sha=values.get("trusted_workflow_sha") or values.get("sdk_original_workflow_sha"))
        marker = _SCOPE.set(scope)
        try:
            yield
        finally:
            _SCOPE.reset(marker)
            scope.close()


def attach_pinned_completion(completed_frozen):
    """Give the current invocation's scope the pinned completion that the same invocation authenticated."""
    scope = _SCOPE.get()
    if scope is not None and completed_frozen is not None:
        scope.pinned = completed_frozen  # Its concrete type is required where the Contract is read.


def in_run_package_admitted(envelope):
    """True only if this run already ran the complete gate for exactly this selected package."""
    scope = _SCOPE.get()
    return scope is not None and scope.completion(envelope["receiptBytes"], envelope["objectSha256"],
                                                  complete=False) is not None


def in_run_package_completion(receipt_bytes, object_sha256=None):
    """P's admitted closure for consumption, or None when the caller must run the complete gate."""
    scope = _SCOPE.get()
    return None if scope is None else scope.completion(receipt_bytes, object_sha256, complete=True)


def in_run_package_identity():
    """Comparison value of this attempt's admission for collection-scoped reuse, or None."""
    scope = _SCOPE.get()
    return None if scope is None else scope.identity()


def completed_package_gates():
    """Exact original gates this invocation already ran to success, or None outside an invocation."""
    scope = _SCOPE.get()
    return None if scope is None else scope.gates


def package_authority(completed_frozen, receipt_bytes, object_sha256=None):
    """The pinned completion whenever it covers P, otherwise this attempt's own admission, otherwise None.

    Any other non-empty value is handed back unchanged: the package reader refuses every type but the two it knows.
    """
    from reuse_qualification import CompletedFrozenReuse
    if completed_frozen is not None and (type(completed_frozen) is not CompletedFrozenReuse
                                         or PACKAGE in completed_frozen._values()[1]):
        return completed_frozen
    return in_run_package_completion(receipt_bytes, object_sha256)
