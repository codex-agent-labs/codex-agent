"""Locate fixed Apple uploads; never admit or download product contents."""

import argparse
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import sys
import tempfile

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import product_reuse as products
from products.inventory import (
    canonical_json_bytes, load_canonical_json_bytes, read_regular_file_bytes,
    require_integer, require_sha256, require_string,
)
from products.signing_isolation import require_no_signing_secret
from reuse import github_output


RETAINED_VALIDATION_UPLOADS = {
    "ios-arm64": (
        "sha256:1bbea1cdeb61cbd908f49480fb89fffa58c3da28de34cc42a7d0e58559ecad16",
        11934933559, "sha256:4f1ce4fc26eeb622978509d5e1a937d1f6729041694393dc8667befb6ccf14d0", 116144183690),
    "ios-simulator-arm64": (
        "sha256:e7958fc10f983e5ddc41714a80587eacf8cd9ccd715b1829873113fd606917b7",
        11935475988, "sha256:1b4e95d83b250735dd0892127b89769cff1800d54993394bc89f2ffe03d67de8", 116144183702),
}

# Exact raw receipts in the fully SHA-verified ios-arm64 original 12036959536.
# These reviewed content pins enable scoped transport, not semantic admission.
# Consumption additionally requires the matching native-qualified phase and
# fresh original job/workflow/upload observation. Never derive raw receipts
# from the deterministic projection, which intentionally omits execution hashes.
RETAINED_PARITY_SOURCE = {
    "buildKey": "sha256:468e22eaa2f42ee56fd101e6bc88a9f49eb20d721eac402c7e35c89b3d4a4bd9",
    "receiptSha256": "sha256:a9aa3a319595b754bc06ad843ff0142a4c7527824768a91cb131a3610c51adab",
    "artifactId": 12036959536,
    "artifactSha256": "sha256:835b2c7641fb225ff2a35f8f8f326746b6bf456cdffc45a2ff07c12ede280202",
    "jobId": 116893614838,
}
RETAINED_PARITY_ARCHIVE_BYTES = 1610548543
RETAINED_PARITY_REPORTS = (
    {"relativePath": "reports/objective-c-parity.json", "bytes": 438015,
     "sha256": "sha256:edce83956aeaaa95fa501b90a66fa5ee40efb43dede5d61eb2d8eda11849e6d5"},
    {"relativePath": "reports/swift-parity.json", "bytes": 439042,
     "sha256": "sha256:2ddaaad6fb5484c111df9e0c0ea9d83664f1bd9c8088d9f8b36c5a61bcfb8cc3"},
)


# Current device raw reports authenticated from the signed33-row capture
# commitment and complete original nested ZIP08f9; scoped transport only.
CURRENT_PARITY_SOURCE = {
    "buildKey": "sha256:eeeae1e4d6c317421f90d63756ae8257798a1c1e814124230e9d13b07c3fe44c",
    "receiptSha256": "sha256:d5c9b76469dbae2cddc6ec790d4dd992c9512d745e9d4af10b043826b6d119ec",
    "artifactId": 12550528177,
    "artifactSha256": "sha256:1dfc8f1b00f5a22d9af20a7612838c685497e4ffaf0c89d4cc13f22ae111ac22",
    "jobId": 120787177653,
}
CURRENT_PARITY_ARCHIVE_BYTES = 1610548444
CURRENT_PARITY_REPORTS = (
    {"relativePath": "reports/objective-c-parity.json", "bytes": 438015,
     "sha256": "sha256:cd793f6ad482568284e5e31dd02fbec2e6dbef7597a6ae9645fc24741cfc2fe1"},
    {"relativePath": "reports/swift-parity.json", "bytes": 439042,
     "sha256": "sha256:ba8100d1a75fde798af0da661290917e669f14dd9c77dec341b14296e053dd42"},
)


# Device reports authenticated from the signed capture inventory and complete
# nested ZIP b61a5bb0; exact transport pins, never native phase admission.
UPDATED_PARITY_SOURCE = {
    "buildKey": "sha256:7988022dc469f232898a83643bcb5124b8991d6bff4fad4c4dbb2e2efebc0050",
    "receiptSha256": "sha256:df681cfa14cd2e4fbbe04e077a2d4696c0bbcad0cde0e0b6732076d206020034",
    "artifactId": 13212931745,
    "artifactSha256": "sha256:65863c8d287fd82e089255c2d3db87ec321aa1d54bb052fa136b2f7ed7502d52",
    "jobId": 125767279918
}
UPDATED_PARITY_ARCHIVE_BYTES = 1610551005
UPDATED_PARITY_REPORTS = (
    {"relativePath": "reports/objective-c-parity.json", "bytes": 438015,
     "sha256": "sha256:f40ea2f214282a46e28f5a8ac4e13e38ec9116fae405de66f95c3b7bfa8ef6f5"},
    {"relativePath": "reports/swift-parity.json", "bytes": 439042,
     "sha256": "sha256:bff8c754755c5f76000fcdd7fcad64aa7f9ba06999c2b6689e16d414f25c1f49"},
)


# Device reports of the 0.8.0 original rebuilt in run 44911620337, CRC-read from
# its nested ZIP and its signed capture copy; exact transport pins only.
Q2_PARITY_SOURCE = {
    "buildKey": "sha256:444134535180b521703eb448798a1467a8e258574fdad655dcd0e63b131dd482",
    "receiptSha256": "sha256:d5a148d3c84b857f8c185a785142b7d8a5a672d5e45159f78b50bba783d5e5a9",
    "artifactId": 14717662879,
    "artifactSha256": "sha256:5cbe94dadc743c6256ca643c70e3271bf487052db0da221d2ac53dcfa47cbf93",
    "jobId": 136912506241,
}
Q2_PARITY_ARCHIVE_BYTES = 1610549702
Q2_PARITY_REPORTS = (
    {"relativePath": "reports/objective-c-parity.json", "bytes": 438015,
     "sha256": "sha256:31fcc875561a7d6f079987c5c05925147e5aafb88ff74e5dae41415a006c6b01"},
    {"relativePath": "reports/swift-parity.json", "bytes": 439042,
     "sha256": "sha256:c79bdc2bed50b8bd912de44aa0f6c88d26ecc368272bb18ac148463b4d7d7dc4"},
)


# Device reports of the original rebuilt in run 45264669881 (job 138052173408), range-read
# from its nested ZIP through the ETag-pinned reference transport; exact transport pins only.
Q3_PARITY_SOURCE = {
    "buildKey": "sha256:bb8f0fff94d4304ec323277d4813d71bd8e14bc3875fa7a65a5db51916ea3fd4",
    "receiptSha256": "sha256:cbddcbc76444139adb57d08db51d36c1c84f4e9caa21dc15409b6820f27d64bc",
    "artifactId": 14872631531,
    "artifactSha256": "sha256:71ece97d2225b188b33e4c1d95927f5284b507c9de9302c3ea2150f1baec9573",
    "jobId": 138052173408,
}
Q3_PARITY_ARCHIVE_BYTES = 1610549052
Q3_PARITY_REPORTS = (
    {"relativePath": "reports/objective-c-parity.json", "bytes": 438015,
     "sha256": "sha256:b3abdf8f8e436f8e53fcbccab191ebf0715afcbbd4d38968d8e57bfd1ea58ad9"},
    {"relativePath": "reports/swift-parity.json", "bytes": 439042,
     "sha256": "sha256:cee8fc680b22bfdfaf19433c79f381f5faf440a9b0c602bb85dc2391400a1a1d"},
)


def retained_validation_origin(target, build_key, consumer):
    """Select two reviewed successful uploads; selection grants no admission.

    Each consumer still observes the original job/upload and authenticates its
    complete bytes. Keep the original producer and receipt when signing later.
    """
    row = RETAINED_VALIDATION_UPLOADS.get(target)
    producer = {"repository": "codex-agent-labs/codex-agent", "workflowPath": ".github/workflows/ci.yml",
        "commit": "1f8c236eca5e2651bbfc18afb8b8232526445537", "tree": "6ba89c3ff4c8cb9b30f7216641ac3461c0d94206",
        "event": "pull_request", "runId": 38649218072, "runAttempt": 1, "pullRequest": 31}
    if (row is None or row[0] != build_key
            or any(consumer.get(name) != producer[name] for name in ("repository", "workflowPath", "event", "pullRequest"))
            or any(type(consumer.get(name)) is not int or consumer[name] < 1 for name in ("runId", "runAttempt"))
            or (consumer["runId"], consumer["runAttempt"]) <= (producer["runId"], producer["runAttempt"])):
        return None
    return {"producer": producer, "artifact_id": row[1], "artifact_sha256": row[2], "job_id": row[3],
            "workflow_sha": "950d5d73b96d95d99c38156297f3bcd6031e19f1"}


def retained_validation_attestation_origin(target, build_key, consumer):
    """Keep the two completed protected signatures when later collection fails."""
    worker = retained_validation_origin(target, build_key, consumer)
    if worker is None:
        return None
    producer = {**worker["producer"], "commit": "38045b7856bf12a6007306df07661f2f71672c0b",
        "tree": "8a0c0ba0fb7446dfe83d689ef624d96e553a7342", "runId": 38660614466, "runAttempt": 1}
    if (consumer["runId"], consumer["runAttempt"]) <= (producer["runId"], producer["runAttempt"]):
        return None
    row = {
        "ios-arm64": (11939829176, "sha256:9d3a933a94186474d41c5bb648d683e4182d9cbb7ee73d98ab1a0990bc376f6e",
            3225406781, 116186904230, "sha256:f4d24e7f2f09630811e0d930a86f1f8964711898b6577ee48e386d86b8926be0"),
        "ios-simulator-arm64": (11939862672, "sha256:2a98b32a3f2f1494c0259c9db060bea29ef15f549e1ad7a10572860b6ef99526",
            3225851351, 116186904368, "sha256:0088a74dbd328828ba42ca6bf83d166f09aa1f50eceb206bea94659af97243c4"),
    }[target]
    return {"producer": producer, "artifact_id": row[0], "artifact_sha256": row[1],
        "artifact_bytes": row[2], "job_id": row[3], "receipt_sha256": row[4],
        "workflow_sha": "0217db8b553dfe4ed3a09b6531636ff5aa7e2ede"}


def observe_retained_validation_attestation(target, build_key, consumer, *, token):
    """Fresh fixed-origin routing only; full capture/signature/admission follow."""
    origin = retained_validation_attestation_origin(target, build_key, consumer)
    if origin is None:
        return None
    producer = origin["producer"]
    job = f"product-validation / sdk-apple-validation-attestation-{target}"
    observed = products._observe_ci_producer_jobs({"attestation": producer},
        jobs_by_phase={"attestation": job}, trusted_workflow_sha=origin["workflow_sha"], token=token)
    jobs = [value for value in observed[0]["jobs"] if value.get("name") == job]
    if len(jobs) != 1 or jobs[0].get("id") != origin["job_id"]:
        raise ValueError("Retained Apple attestation differs from its reviewed successful job")
    name = (f"codex-agent-sdk-apple-validation-evidence-{target}-{origin['receipt_sha256'][7:]}-"
            f"{producer['tree']}-attempt-{producer['runAttempt']}")
    artifact = products._contract_ci_upload_metadata(origin["artifact_id"], origin["artifact_sha256"],
        name, producer, observed[0]["run"], token)
    products._require_artifact_job_window(observed[0], job, artifact)
    if artifact["size_in_bytes"] != origin["artifact_bytes"]:
        raise ValueError("Retained Apple attestation differs from its reviewed upload size")
    return {**origin, "artifact": artifact, "observed": observed}


def resolve_job_origin(producer, observation, *, job, trusted_workflow_sha, token,
                       expected_build_key=None, workflow_path=".github/workflows/product-validation.yml"):
    """Trace a success from _observe_ci_producer_jobs to its actual execution.

    GitHub reissues the job ID and attempt on every retained success. Follow
    only identical execution windows through authenticated consecutive attempts.
    The caller must still check the exact original upload, window and contents.
    """
    def utc(value):
        stamp = datetime.fromisoformat(require_string(value, "Job retry timestamp").replace("Z", "+00:00"))
        if stamp.utcoffset() != timedelta(0):
            raise ValueError("Job retry requires UTC timestamps")
        return stamp

    projected = None
    while True:
        run = observation["run"]
        attempt = require_integer(producer["runAttempt"], "Job retry attempt", 1)
        matches = products._matching_ci_jobs(observation["jobs"], job, expected_build_key=expected_build_key)
        if len(matches) != 1:
            raise ValueError("Job retry original is missing or ambiguous")
        selected, = matches
        require_integer(selected.get("id"), "Job retry ID", 1)
        if (run.get("run_attempt") != attempt or run.get("id") != producer["runId"]
                or selected.get("run_id") != producer["runId"] or selected.get("head_sha") != run["head_sha"]
                or selected.get("status") != "completed" or selected.get("conclusion") != "success"):
            raise ValueError("Job retry differs from its successful original")
        if projected is None and "run_started_at" not in run and "run_attempt" not in selected:
            # Legacy observations can only authorize the exact current suffix.
            return producer, observation
        if (require_integer(selected.get("run_attempt"), "Job retry attempt", 1) != attempt or
                projected is not None and any(selected.get(field) != projected[field]
                    for field in ("name", "started_at", "completed_at", "head_sha", "run_id"))):
            raise ValueError("Job retry changed or superseded its original")
        start, finish = utc(selected.get("started_at")), utc(selected.get("completed_at"))
        boundary = utc(run.get("run_started_at"))
        if finish < start:
            raise ValueError("Job retry execution window is invalid")
        if start >= boundary:
            return producer, observation
        if attempt <= 1 or finish >= boundary:
            raise ValueError("Job retry does not identify an earlier execution")
        projected = selected
        producer = {**producer, "runAttempt": attempt - 1}
        observation = products._observe_ci_producer_jobs({"relay": producer},
            jobs_by_phase={"relay": job}, trusted_workflows_by_phase={
                "relay": {"path": workflow_path, "sha": trusted_workflow_sha}}, token=token,
            **({"build_keys_by_phase": {"relay": expected_build_key}} if expected_build_key is not None else {}))[0]


def _locate(producer, *, phase, job, name, token, trusted_workflow_sha=None,
            trusted_workflows_by_phase=None, expected_build_key=None, expected_job_id=None, relay=False):
    """Shared fixed-callsite observation/list/detail/window checks, no downloads."""
    producer_bytes = canonical_json_bytes(producer)
    observation = products._observe_ci_producer_jobs({phase: producer},
        jobs_by_phase={phase: job}, trusted_workflow_sha=trusted_workflow_sha,
        trusted_workflows_by_phase=trusted_workflows_by_phase, token=token,
        **({"build_keys_by_phase": {phase: expected_build_key}} if expected_build_key is not None else {}))[0]
    if relay:
        original, observation = resolve_job_origin(producer, observation, job=job,
            trusted_workflow_sha=trusted_workflow_sha, token=token, expected_build_key=expected_build_key)
        name = name.rsplit("-attempt-", 1)[0] + f"-attempt-{original['runAttempt']}"
    if expected_build_key is not None:
        matching = products._matching_ci_jobs(observation["jobs"], job, expected_build_key=expected_build_key)
        if len(matching) != 1:
            raise ValueError("Apple original worker job is missing or ambiguous")
        if expected_job_id is not None and matching[0].get("id") != expected_job_id:
            raise ValueError("Apple original worker differs from its reviewed successful job")
        job = matching[0]["name"]
    api = f"https://api.github.com/repos/{producer['repository']}/actions"
    artifacts = products.paginated_items(f"{api}/runs/{producer['runId']}/artifacts", "artifacts", token)
    selected = [value for value in artifacts if type(value) is dict
                and value.get("name") == name and value.get("expired") is False]
    if len(selected) != 1:
        raise ValueError("Apple original upload is missing or ambiguous")
    listed = selected[0]
    artifact_id = require_integer(listed.get("id"), "Apple upload ID", 1)
    digest = require_sha256(listed.get("digest"), "Apple upload digest")
    url = f"{api}/artifacts/{artifact_id}"
    detail = products.api_json(url, token)
    if (type(detail) is not dict or any(detail.get(field) != listed.get(field) for field in (
            "id", "name", "digest", "expired", "workflow_run", "created_at"))
            or detail.get("archive_download_url") != url + "/zip"
            or type(detail.get("workflow_run")) is not dict
            or require_integer(detail["workflow_run"].get("id"), "Apple upload run", 1) != producer["runId"]
            or detail["workflow_run"].get("head_sha") != observation["run"]["head_sha"]):
        raise ValueError("Apple upload differs from its observed run or listing")
    products._require_artifact_job_window(observation, job, detail)
    if canonical_json_bytes(producer) != producer_bytes:
        raise ValueError("Apple upload producer changed during observation")
    return {"artifact_id": artifact_id, "artifact_sha256": digest}


@products._fresh_ci_observations(share_nested=True)
def locate_original_apple_upload(receipt_path, *, trusted_workflow_sha, token, environ=None):
    """Locate the selected original iOS binary/package upload, not current work.

    The caller must independently authenticate/select the original receipt.
    Canonical structure and official upload metadata do not replace recapture
    and complete original content admission. Current environment cannot relabel
    the receipt's producer, build key, run or attempt.
    """
    environment = os.environ if environ is None else environ
    require_no_signing_secret(environment)
    if type(token) is not str or not token:
        raise ValueError("Apple upload locator requires an observation token")
    receipt_path = Path(receipt_path).absolute()
    raw = read_regular_file_bytes(receipt_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    receipt = products.validate_phase_receipt(load_canonical_json_bytes(raw))
    if ((receipt["product"], receipt["component"], receipt["target"]) != ("sdk", "sdk-ios", "ios")
            or receipt["phase"] not in ("binary", "package")):
        raise ValueError("Original Apple upload locator requires an exact iOS binary or package receipt")
    producer, phase = receipt["producer"], receipt["phase"]
    if (not isinstance(trusted_workflow_sha, str)
            or re.fullmatch(r"[0-9a-f]{40}", trusted_workflow_sha) is None):
        raise ValueError("Original Apple upload requires a pinned caller workflow")
    if (producer["repository"] != "codex-agent-labs/codex-agent"
            or producer["workflowPath"] != ".github/workflows/ci.yml"
            or producer["event"] not in {"pull_request", "merge_group"}):
        raise ValueError("Original Apple upload requires an eligible original CI producer")
    original_workflow = products._runtime_prior_workflow_sha(
        products._original_ci_run(producer, token), trusted_workflow_sha)
    if original_workflow is None:
        raise ValueError("Original Apple upload lacks a reviewed workflow")
    job = f"product-validation / sdk-sdk-ios-{phase}-ios"
    name = (f"codex-agent-sdk-worker-sdk-ios-{phase}-ios-{receipt['buildKey'].removeprefix('sha256:')}-"
            f"{producer['tree']}-attempt-{producer['runAttempt']}")
    result = _locate(producer, phase=phase, job=job, name=name,
                     trusted_workflow_sha=original_workflow, token=token,
                     expected_build_key=receipt["buildKey"])
    require_no_signing_secret(environment)
    if (read_regular_file_bytes(receipt_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True) != raw
            or canonical_json_bytes(receipt) != raw):
        raise ValueError("Original Apple receipt changed during observation")
    return result


def locate_apple_upload(plan_path, candidate_root, *, mode, target,
        trusted_workflow_sha, expected_build_key=None, environ=None, token):
    """Return only an official locator; consumption must independently recapture.

    The producer is the current authorized plan/environment or its exact
    reviewed retained success. Uploaded receipts, matrix outputs and newest-run
    heuristics cannot select a producer or replace the original upload pins.
    """
    environment = os.environ if environ is None else environ
    require_no_signing_secret(environment)
    if mode not in ("validation", "preparation"):
        raise ValueError("Apple upload locator requires validation or preparation mode")
    if target not in ("ios-arm64", "ios-simulator-arm64"):
        raise ValueError("Apple upload locator requires an exact validation target")
    if mode == "validation":
        require_sha256(expected_build_key, "Selected Apple validation build key")
    elif expected_build_key is not None:
        raise ValueError("Apple preparation locator does not accept a build key")
    if type(token) is not str or not token:
        raise ValueError("Apple upload locator requires an observation token")
    candidate = Path(candidate_root).resolve(strict=True)
    plan_bytes = read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    with tempfile.TemporaryDirectory(prefix="apple-upload-locator-") as temporary:
        captured_plan = Path(temporary).resolve() / "impact-plan.json"
        captured_plan.write_bytes(plan_bytes)
        plan = products._validate_plan(captured_plan, candidate)
        if plan["remoteBuildAuthorized"] is not True or plan["event"] not in {"pull_request", "merge_group"}:
            raise ValueError("Apple upload locator requires an authorized PR or merge-group plan")
        plan_value = canonical_json_bytes(plan)
        producer = products.validate_producer(products._consumer(plan, environment)["producer"])
        current_producer = dict(producer)
        origin = None
        if mode == "validation":
            origin = retained_validation_origin(target, expected_build_key, producer)
            if origin is not None:
                producer = origin["producer"]
            job = f"product-validation / sdk-sdk-ios-validation-{target}"
            name = (f"codex-agent-sdk-worker-sdk-ios-validation-{target}-"
                    f"{expected_build_key.removeprefix('sha256:')}-{producer['tree']}-attempt-{producer['runAttempt']}")
        else:
            job = f"product-validation / sdk-apple-signing-prepare-{target}"
            name = (f"codex-agent-sdk-apple-signing-preparation-{target}-"
                    f"{producer['tree']}-attempt-{producer['runAttempt']}")
        result = _locate(producer, phase=mode, job=job, name=name,
                         trusted_workflow_sha=origin["workflow_sha"] if origin else trusted_workflow_sha, token=token,
                         expected_build_key=expected_build_key, relay=origin is None,
                         **({"expected_job_id": origin["job_id"]} if origin else {}))
        if origin is not None and result != {name: origin[name] for name in ("artifact_id", "artifact_sha256")}:
            raise ValueError("Apple original upload differs from its reviewed successful artifact")
        require_no_signing_secret(environment)
        if (read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True) != plan_bytes
                or read_regular_file_bytes(captured_plan) != plan_bytes
                or canonical_json_bytes(plan) != plan_value
                or products.validate_producer(products._consumer(plan, environment)["producer"]) != current_producer):
            raise ValueError("Apple locator plan or current producer changed during observation")
    return result


def _digest(value):
    try:
        return require_sha256(value, "Apple validation build key")
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("validation", "preparation"):
        command = modes.add_parser(mode, allow_abbrev=False)
        for name in ("plan", "candidate-root"):
            command.add_argument(f"--{name}", type=Path, required=True)
        command.add_argument("--target", choices=("ios-arm64", "ios-simulator-arm64"), required=True)
        command.add_argument("--trusted-workflow-sha", required=True)
        command.add_argument("--github-output", type=Path)
        if mode == "validation":
            command.add_argument("--expected-build-key", type=_digest, required=True)
    args = parser.parse_args(argv)
    try:
        value = locate_apple_upload(args.plan, args.candidate_root, mode=args.mode, target=args.target,
            trusted_workflow_sha=args.trusted_workflow_sha,
            **({"expected_build_key": args.expected_build_key} if args.mode == "validation" else {}),
            environ=os.environ, token=os.environ["GITHUB_TOKEN"])
        if args.github_output is None:
            print(canonical_json_bytes(value).decode().strip())
        else:
            github_output(args.github_output, value)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
