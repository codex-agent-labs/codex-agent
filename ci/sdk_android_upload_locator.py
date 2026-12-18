"""Locate the final protected Android upload without admitting its contents."""

from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import tempfile
from typing import Mapping

if __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import product_reuse as products
from products.inventory import (
    canonical_json_bytes, load_canonical_json_bytes, read_regular_file_bytes, require_array,
    require_exact_keys, verified_zip_contents,
    require_integer, require_sha256, require_string,
)
from products.signing_isolation import require_no_signing_secret


REPOSITORY = "codex-agent-labs/codex-agent"
ANDROID_WORKFLOW = ".github/workflows/android-runtime-evidence.yml"
ANDROID_WORKFLOW_REFERENCE = f"{REPOSITORY}/{ANDROID_WORKFLOW}@reuse-authority"
FIREBASE_JOB = "product-validation / android-runtime-evidence / firebase-arm64-runtime"
ATTACH_JOB = "product-validation / android-runtime-evidence / attach-evidence"
_OID = re.compile(r"[0-9a-f]{40}")


def completed_validation_origin(completed_frozen, record, consumer, token):
    """Bind an eligible validation receipt to the exact original in the native extension."""
    from reuse_qualification import CompletedFrozenReuse
    if type(completed_frozen) is not CompletedFrozenReuse:
        raise ValueError("Android recovery requires a concrete completed verifier")
    envelope = completed_frozen.envelope(record)
    if envelope is None:
        return None
    receipt = envelope["receipt"]
    if tuple(receipt[key] for key in ("product", "component", "phase", "target")) != (
            "sdk", "sdk-android", "validation", "android"):
        raise ValueError("Android recovery requires the exact validation receipt")
    _, artifact, _ = completed_frozen.observe_extended_sdk(record, producer=consumer, token=token)
    original, = (row for row in completed_frozen.sdk_extension()["spec"]["originals"]
                 if products._identity(row) == products._identity(receipt))
    return dict(producer=receipt["producer"], workflowSha=original["workflowSha"],
        receiptSha256=envelope["receiptSha256"], artifactId=artifact["id"], artifactSha256=artifact["digest"])


def historical_validation_origin(completed_frozen, receipt, consumer, token, *, artifact=None):
    """Use only the exact signed validation for an earlier run's workflow authority."""
    from reuse_qualification import CompletedFrozenReuse
    from products.inventory import sha256_bytes
    if completed_frozen is None or receipt["producer"]["runId"] == consumer["runId"]:
        return None
    if type(completed_frozen) is not CompletedFrozenReuse:
        raise ValueError("Historical Android validation requires concrete native authority")
    identity = products._identity(receipt)
    if identity not in completed_frozen.completed_phases():
        return None
    extension = completed_frozen.sdk_extension()
    if extension is None:
        raise ValueError("Historical Android validation lacks native extension")
    record, = (row for row in extension["spec"]["completedPhases"] if products._identity(row) == identity)
    origin = completed_validation_origin(completed_frozen, record, consumer, token)
    if (origin is None or origin["receiptSha256"] != sha256_bytes(canonical_json_bytes(receipt))
            or origin["producer"] != receipt["producer"]
            or artifact is not None and artifact != (origin["artifactId"], origin["artifactSha256"])):
        raise ValueError("Historical Android validation differs from its native original")
    return origin


def _require_android_reference(observed, sha):
    # The reusable workflow is declared at @reuse-authority. Pin its resolved SHA separately.
    references = require_array(observed["run"].get("referenced_workflows"), "Android workflow references")
    rows = [row for row in references if type(row) is dict and type(row.get("path")) is str
            and row["path"].split("@", 1)[0] == ANDROID_WORKFLOW_REFERENCE.split("@", 1)[0]]
    if (len(rows) != 1 or rows[0]["path"] != ANDROID_WORKFLOW_REFERENCE or rows[0].get("sha") != sha):
        raise ValueError("Original Android upload lacks its protected publisher")


def _successful_upload(uploads, name, job, producer, observed, workflow_sha, android_sha, token):
    """A failed execution may have uploaded the same name before losing its runner."""
    from sdk_apple_upload_locator import resolve_job_origin
    _require_android_reference(observed, android_sha)
    original, observed = resolve_job_origin(producer, observed, job=job,
        trusted_workflow_sha=workflow_sha, token=token)
    if original != producer:
        _require_android_reference(observed, android_sha)
    execution, = products._matching_ci_jobs(observed["jobs"], job)
    start = _utc(execution["started_at"], "Android upload start")
    end = _utc(execution["completed_at"], "Android upload finish")
    named = [row for row in uploads if type(row) is dict and row.get("name") == name
             and row.get("expired") is False]
    if len(named) > 1 and "run_started_at" not in observed["run"]:
        raise ValueError("Same-name Android uploads require an observed execution attempt")
    matches = [row for row in named if start <= _utc(row.get("created_at"), "Upload") <= end]
    if len(matches) != 1:
        raise ValueError("Android upload is missing or ambiguous in successful job window")
    return matches[0], original, observed


def completed_android_authority(origin, token):
    """Read the protected job's own binding at the validation receipt's original attempt."""
    producer, workflow = origin["producer"], origin["workflowSha"]
    observed = products._observe_ci_producer_jobs({"firebase": producer}, jobs_by_phase={"firebase": FIREBASE_JOB},
        trusted_workflow_sha=workflow, token=token)[0]
    name = f"codex-agent-ci-android-firebase-{producer['commit']}"
    uploads = products.paginated_items(
        f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{producer['runId']}/artifacts", "artifacts", token)
    listed, producer, observed = _successful_upload(
        uploads, name, FIREBASE_JOB, producer, observed, workflow, workflow, token)
    with tempfile.TemporaryDirectory(prefix="android-authority-") as temporary:
        artifact, archive = products._download_contract_ci_upload(listed["id"], listed["digest"],
            name, producer, observed["run"], token, destination=Path(temporary).resolve() / "protected.zip")
        products._require_artifact_job_window(observed, FIREBASE_JOB, artifact)
        _, files, identity = verified_zip_contents(archive, retained_paths=("input-binding.json",),
            max_retained_bytes=64 * 1024, allow_empty_members=True, **products._CATALOG_ZIP_LIMITS)
        if identity["sha256"] != artifact["digest"]:
            raise ValueError("Protected Android upload digest changed")
        binding = require_exact_keys(load_canonical_json_bytes(files["input-binding.json"]),
            {"schemaVersion", "kind", "candidateCommit", "candidateTree", "trustedSourceCommit",
             "trustedSourceTree", "files"}, "Protected Firebase binding")
        if (require_integer(binding["schemaVersion"], "Firebase binding schema") != 1
                or binding["kind"] != "firebase-android-input-binding"
                or binding["candidateCommit"] != producer["commit"] or binding["candidateTree"] != producer["tree"]
                or any(not _OID.fullmatch(require_string(binding[key], key))
                       for key in ("trustedSourceCommit", "trustedSourceTree"))):
            raise ValueError("Protected Firebase binding differs from completed validation")
        return {"schemaVersion": 1, "trustedAndroidWorkflowSha": workflow,
            "trustedSourceCommit": binding["trustedSourceCommit"], "trustedSourceTree": binding["trustedSourceTree"]}


def retained_android_evidence_origin(build_key, consumer, *, phase="validation"):
    """Select reviewed device evidence, not a validation verdict or new producer."""
    fixture_authority = {"schemaVersion": 1,
        "trustedAndroidWorkflowSha": "50b21ae250d6a515f29a2d067628ad4e0bf6f213",
        "trustedSourceCommit": "d8fff91c7fde6e3721fe4979fe911e2020dc7eda",
        "trustedSourceTree": "678cbafb596df74e698560c4ff6e8319883fb8a6"}
    if phase == "metadata" and build_key in {
            "sha256:6390796ea14dbff3a02840ccbe8683f08976985da6dbc3a4dec533d8937c50ba",
            "sha256:0cb03e6e5ea0f2b262139a8ff9ec37a88a7502892923e2af6f3d5d65caf7b83d"}:
        from sdk_campaign_original_locator import retained_core_origin
        origin = retained_core_origin(phase, build_key, consumer, component="sdk-android", target="android")
        if origin is None:
            return None
        # Both metadata originals consumed the same protected Firebase run.
        # The later metadata producer has its own distinct workflow and tree.
        return {"authority": fixture_authority}
    fixture_validation = (phase == "validation" and
        build_key == "sha256:812589fb951acd978bded008066d57eb59113c597a4ebbef66873cada8332571")
    producer = {"repository": REPOSITORY, "workflowPath": ".github/workflows/ci.yml",
        "commit": "986d173ae4c05cf3ec456bef463641376a65e6d3",
        "tree": "554dee42106c5c00e0114d166fb2c52b2a5aa1e0", "event": "pull_request",
        "runId": 39012954522, "runAttempt": 2, "pullRequest": 31}
    expected = {"validation": "sha256:2ff282b398d370be407038bdbf3e4cace0ef024c1c9d2e2f0fca5ba20a228637",
                "metadata": "sha256:a0b5893e50c08d2f0386781d732032a075d4032717fe36648becd8c43e22b93d"}
    if fixture_validation:
        producer = {**producer, "commit": "db89763a59757d36b72da56117f5498efe02acd6",
            "tree": "678cbafb596df74e698560c4ff6e8319883fb8a6", "runId": 40140521274}
        expected = {"validation": build_key}
    if (phase not in expected or build_key != expected[phase]
            or any(consumer.get(name) != producer[name]
                   for name in ("repository", "workflowPath", "event", "pullRequest"))
            or any(type(consumer.get(name)) is not int or consumer[name] < 1
                   for name in ("runId", "runAttempt"))
            or (consumer["runId"], consumer["runAttempt"]) <= (producer["runId"], producer["runAttempt"])):
        return None
    if fixture_validation:
        return {"producer": producer,
            "workflowSha": fixture_authority["trustedAndroidWorkflowSha"],
            "authority": fixture_authority,
            "final": {"artifact_id": 12579597166,
                "artifact_sha256": "sha256:d3c5d81e248085b1801a931853d76904f0ec4306b7cda1cbac8566be83ab9aab"},
            "protected": {"artifact_id": 12579348524,
                "artifact_sha256": "sha256:decfa84a095914eb4a7231f05f88bcbdef95fe987e36b796adc079531998fd6c"}}
    return {"producer": producer,
        "workflowSha": "26622ad8247c4c411890d22bc3519332ad11fb25",
        "authority": {"schemaVersion": 1,
            "trustedAndroidWorkflowSha": "26622ad8247c4c411890d22bc3519332ad11fb25",
            "trustedSourceCommit": "acb00a8f065d86e96ec047b17db7fc33fd2b2992",
            "trustedSourceTree": "554dee42106c5c00e0114d166fb2c52b2a5aa1e0"},
        "final": {"artifact_id": 12094264612,
            "artifact_sha256": "sha256:a04694b9c916300ba3e68db3665f132894a8b5e8fdfd14787e68d2f4434eec38"},
        "protected": {"artifact_id": 12094334017,
            "artifact_sha256": "sha256:731bbd6c9795735f1bcbe629fb2433c69c5ed74b18804bd6e6a47187be4fb113"}}


def require_retained_android_authority(origin, *, trusted_source_commit, trusted_source_tree,
                                       trusted_android_workflow_sha=None):
    if origin is None:
        return
    authority = origin["authority"]
    if (trusted_source_commit != authority["trustedSourceCommit"]
            or trusted_source_tree != authority["trustedSourceTree"]
            or trusted_android_workflow_sha is not None and
               trusted_android_workflow_sha != authority["trustedAndroidWorkflowSha"]):
        raise ValueError("Retained Android evidence differs from caller-owned source/workflow authority")


def require_retained_android_capture(origin, final, protected):
    if origin is not None and any(
            value.get("captureProducer") != origin["producer"] or value.get("locator") != origin[name]
            for name, value in (("final", final), ("protected", protected))):
        raise ValueError("Retained Android capture differs from its reviewed original identity")


# Fresh workers can no longer be elected on merged PR 31. Original
# validation replay still checks the final/protected captures above and
# authenticates their own embedded plans, without a separate plan download.
_RETAINED_ANDROID_PLANS = {}


def capture_retained_android_plan(origin, root, destination, *, token):
    """One scoped reader, four pinned controls; no product body or trust shortcut."""
    from runtime_reference_archive import open_reference_archive, copy_reference_member
    from runtime_reference_transport import count
    producer = {**origin["producer"], "runAttempt": 1}  # Original successful planner, never retry alias.
    if producer["runId"] not in _RETAINED_ANDROID_PLANS:
        raise ValueError("Retained Android validation has no reviewed plan")
    artifact_id, artifact_sha256, members = _RETAINED_ANDROID_PLANS[producer["runId"]]
    job = "product-validation / plan"
    observed = products._observe_ci_producer_jobs({"plan": producer}, jobs_by_phase={"plan": job},
        trusted_workflow_sha=origin["workflowSha"], token=token)[0]
    artifact = products._contract_ci_upload_metadata(artifact_id, artifact_sha256,
        "codex-agent-ci-plan-" + producer["tree"], producer, observed["run"], token)
    products._require_artifact_job_window(observed, job, artifact)
    destination = Path(destination)
    if destination.exists() or destination.is_symlink() or destination.resolve(strict=False) != destination:
        raise ValueError("Retained Android plan destination must be fresh and non-symbolic")
    with open_reference_archive(artifact, token, max_bytes=16 * 1024**2) as (archive, stream):
        for name, (size, digest) in members.items():
            copy_reference_member(archive, name, destination / name,
                {"bytes": size, "sha256": "sha256:" + digest})
        count("androidRetainedPlanRangeBytes", stream.transferred)
    plan = destination / "impact-plan.json"
    products._validate_plan(plan, root, expected_revision=producer["commit"])
    return plan


def _utc(value, label):
    parsed = datetime.fromisoformat(require_string(value, label).replace("Z", "+00:00"))
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Android evidence job timestamps must be UTC")
    return parsed


def locate_android_validation_upload(
    plan_path: Path,
    candidate_root: Path,
    *,
    trusted_workflow_sha: str,
    trusted_android_workflow_sha: str,
    environ: Mapping[str, str] | None = None,
    token: str,
    expected_revision: str | None = None,
) -> dict[str, object]:
    """Return the final post-attach upload locator, never content authority.

    Protected workflow execution and the downloaded seven-file Firebase closure
    still require independent admission. Protected dispatch additionally requires
    the exact-attempt, caller-pinned environment-gated job observation.
    """
    environment = os.environ if environ is None else environ
    require_no_signing_secret(environment)
    if type(token) is not str or not token:
        raise ValueError("Android upload locator requires an observation token")
    if type(trusted_android_workflow_sha) is not str or _OID.fullmatch(trusted_android_workflow_sha) is None:
        raise ValueError("Android upload locator requires a caller-pinned reusable workflow SHA")
    source = Path(plan_path).absolute()
    source_bytes = read_regular_file_bytes(source, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    candidate = Path(candidate_root).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="android-upload-locator-") as temporary:
        captured = Path(temporary).resolve() / "impact-plan.json"
        captured.write_bytes(source_bytes)
        plan = products._validate_plan(captured, candidate, expected_revision=expected_revision)
        android = plan.get("lanes", {}).get("android", {}) if isinstance(plan.get("lanes"), dict) else {}
        if (plan.get("remoteBuildAuthorized") is not True
                or plan.get("event") not in {"pull_request", "merge_group", "workflow_dispatch"}
                or plan.get("androidEvidenceRequired") is not True
                or type(android) is not dict
                or not any(android.get(action) is True for action in ("build", "test", "metadata"))):
            raise ValueError("Android upload locator requires authorized Android evidence work")
        plan_bytes = canonical_json_bytes(plan)
        producer = products.validate_producer(products._consumer(plan, environment)["producer"])
        if producer["event"] == "workflow_dispatch":
            from sdk_android_dispatch_observer import observe_android_protected_dispatch
            observation = observe_android_protected_dispatch(producer,
                trusted_workflow_sha=trusted_workflow_sha,
                trusted_android_workflow_sha=trusted_android_workflow_sha, token=token)
        else:
            observation = products._observe_ci_producer_jobs(
                {"firebase": producer, "attach": producer},
                jobs_by_phase={"firebase": FIREBASE_JOB, "attach": ATTACH_JOB},
                trusted_workflow_sha=trusted_workflow_sha,
                token=token,
            )[0]
        jobs = observation["jobs"]
        firebase = next(job for job in jobs if job.get("name") == FIREBASE_JOB)
        attach = next(job for job in jobs if job.get("name") == ATTACH_JOB)
        if _utc(firebase.get("completed_at"), "Firebase completion") > \
                _utc(attach.get("started_at"), "Android attach start"):
            raise ValueError("Android attach job started before Firebase evidence completed")

        api = f"https://api.github.com/repos/{REPOSITORY}/actions"
        name = f"codex-agent-ci-android-{producer['tree']}"
        artifacts = products.paginated_items(
            f"{api}/runs/{producer['runId']}/artifacts", "artifacts", token,
        )
        listed, _, observation = _successful_upload(artifacts, name, ATTACH_JOB, producer,
            observation, trusted_workflow_sha, trusted_android_workflow_sha, token)
        artifact_id = require_integer(listed.get("id"), "Android upload ID", 1)
        digest = require_sha256(listed.get("digest"), "Android upload digest")
        url = f"{api}/artifacts/{artifact_id}"
        detail = products.api_json(url, token)
        if (type(detail) is not dict or any(detail.get(field) != listed.get(field) for field in (
                "id", "name", "digest", "expired", "workflow_run", "created_at",
                "archive_download_url"))
                or detail.get("archive_download_url") != url + "/zip"
                or type(detail.get("workflow_run")) is not dict
                or require_integer(detail["workflow_run"].get("id"), "Android upload run", 1) != producer["runId"]
                or detail["workflow_run"].get("head_sha") != observation["run"]["head_sha"]):
            raise ValueError("Android upload differs from its observed run or listing")
        products._require_artifact_job_window(observation, ATTACH_JOB, detail)
        require_no_signing_secret(environment)
        if (read_regular_file_bytes(source, max_bytes=16 * 1024 * 1024,
                                    reject_symlink_parents=True) != source_bytes
                or read_regular_file_bytes(captured) != source_bytes
                or canonical_json_bytes(plan) != plan_bytes
                or products.validate_producer(products._consumer(plan, environment)["producer"]) != producer):
            raise ValueError("Android locator plan or current producer changed during observation")
    return {"artifact_id": artifact_id, "artifact_sha256": digest}
