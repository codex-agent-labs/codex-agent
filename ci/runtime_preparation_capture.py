"""Capture original Runtime signing preparation transport, not signing authority.

The protected consumer must validate preparation records, selected originals and
full product semantics separately. No uploaded field chooses producer or policy.
"""

import argparse
import os
import hashlib
from pathlib import Path
import sys
import tempfile

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import product_reuse as products
from products.signing_isolation import require_no_signing_secret
from runtime_preparation_locator import _signing_uploads
from runtime_reference_archive import open_reference_archive
from impact import require_oid
from products.inventory import (
    canonical_json_bytes, publish_regular_tree, read_regular_file_bytes, regular_file_inventory,
    require_integer, require_sha256, sha256_bytes, sha256_file, verified_zip_contents, write_canonical_json,
    require_exact_keys, require_array, require_regular_directory,
)
from products.registry import NATIVE_TARGETS
from products.runtime_attestation import read_runtime_variant_handoff
from products.sdk_package import _require_capability_output_separate


def capture_runtime_signing_preparation(plan_path, destination, *, target, artifact_id,
        artifact_sha256, trusted_workflow_sha, repository_root=None, environ=None, token):
    """Authenticate the fixed original job/upload and preserve all original bytes."""
    if target not in (*NATIVE_TARGETS, "aggregate"):
        raise ValueError("Runtime preparation capture requires a native or aggregate target")
    require_integer(artifact_id, "Runtime preparation artifact ID", 1)
    require_sha256(artifact_sha256, "Runtime preparation artifact digest")
    if type(token) is not str or not token:
        raise ValueError("Runtime preparation capture requires an observation token")
    root = Path(repository_root or Path(__file__).resolve().parents[1]).resolve(strict=True)
    plan_path, destination = Path(plan_path).absolute(), Path(destination).absolute()

    def output_safe():
        _require_capability_output_separate(destination, (root, plan_path))
        if destination.exists() or destination.is_symlink():
            raise ValueError("Runtime preparation capture destination must not exist")

    output_safe()
    plan_bytes = read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    with tempfile.TemporaryDirectory(prefix="runtime-preparation-capture-") as temporary:
        private = Path(temporary).resolve()
        captured_plan = private / "impact-plan.json"
        captured_plan.write_bytes(plan_bytes)
        plan = products._validate_plan(captured_plan, root)
        if plan["remoteBuildAuthorized"] is not True or plan["event"] not in {"pull_request", "merge_group"}:
            raise ValueError("Runtime preparation capture requires an authorized PR or merge-group plan")
        producer = products.validate_producer(products._consumer(plan, os.environ if environ is None else environ)["producer"])
        producer, observation, located = _signing_uploads(producer, (target,), trusted_workflow_sha, token)[target]
        if (located["id"], located["digest"]) != (artifact_id, artifact_sha256):
            raise ValueError("Runtime preparation capture differs from the original locator")
        job = f"product-validation / runtime-signing-prepare-{target}"
        observed = [observation]
        name = located["name"]
        prepared = private / "captured"
        prepared.mkdir()
        archive = prepared / "original-upload.zip"
        artifact, _ = products._download_contract_ci_upload(
            artifact_id, artifact_sha256, name, producer, observed[0]["run"], token,
            destination=archive)
        if located != artifact:
            raise ValueError("Runtime preparation upload changed during acquisition")
        products._require_artifact_job_window(observed[0], job, artifact)
        zipped, _, _ = verified_zip_contents(archive, retained_paths=(), allow_empty_members=True,
                                             **products._CATALOG_ZIP_LIMITS)
        original = prepared / "original"
        products.safe_extract(archive, original)
        if regular_file_inventory(original, allow_empty=True) != zipped:
            raise ValueError("Runtime preparation extraction differs from its original archive")
        required = {"preparation.json", "selected-inputs", "selected-state-transport"}
        actual = {path.name for path in original.iterdir()}
        if actual != required and not (target == "aggregate" and actual == required | {"release-handoff"}):
            raise ValueError("Runtime preparation requires its exact original root layout")
        if any(not (original / name).is_dir() for name in actual - {"preparation.json"}):
            raise ValueError("Runtime preparation original roots must be directories")
        read_regular_file_bytes(original / "preparation.json", max_bytes=16 * 1024 * 1024,
                                reject_symlink_parents=True)
        transport = {"artifact": artifact, "captureProducer": producer, "observed": observed, "target": target}
        write_canonical_json(prepared / "capture-transport.json", transport)
        transport_bytes = canonical_json_bytes(transport)
        expected_files = sorted([
            {"relativePath": "original-upload.zip", "bytes": archive.stat().st_size, "sha256": artifact_sha256},
            {"relativePath": "capture-transport.json", "bytes": len(transport_bytes),
             "sha256": sha256_bytes(transport_bytes)},
            *({**record, "relativePath": f"original/{record['relativePath']}"} for record in zipped),
        ], key=lambda record: record["relativePath"])
        if (read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024,
                                   reject_symlink_parents=True) != plan_bytes
                or read_regular_file_bytes(captured_plan) != plan_bytes
                or regular_file_inventory(original, allow_empty=True) != zipped
                or sha256_file(archive) != artifact_sha256
                or regular_file_inventory(prepared, allow_empty=True) != expected_files):
            raise ValueError("Runtime preparation original plan or upload changed before publication")
        output_safe()
        publish_regular_tree(prepared, destination, allow_empty=True, expected_inventory=expected_files)
    return transport


def capture_runtime_native_release_handoffs(plan_path, destination, *, recovery,
        selected_receipt_sha256s, trusted_workflow_sha, repository_root=None, environ=None, token):
    """Authenticate historical signed uploads against current selected receipts."""
    recovery = require_exact_keys(recovery, {"producer", "trustedWorkflowSha", "artifacts"}, "native recovery")
    producer = products.validate_producer(recovery["producer"])
    original_workflow = require_oid(recovery["trustedWorkflowSha"], "native recovery workflow SHA")
    require_oid(trusted_workflow_sha, "current trusted workflow SHA")
    if type(token) is not str or not token:
        raise ValueError("Native recovery requires an observation token")
    selected = require_exact_keys(selected_receipt_sha256s, NATIVE_TARGETS, "selected native receipts")
    for target in NATIVE_TARGETS:
        require_exact_keys(selected[target], {"binary", "package", "validation", "metadata"}, "selected native phases")
        for digest in selected[target].values():
            require_sha256(digest, "selected native receipt digest")
    artifacts = {}
    ids = set()
    for record in require_array(recovery["artifacts"], "native recovery artifacts"):
        require_exact_keys(record, {"target", "artifactId", "artifactSha256"}, "native recovery artifact")
        target = record["target"]
        if type(target) is not str or target not in NATIVE_TARGETS or target in artifacts:
            raise ValueError("Native recovery requires each exact native target once")
        require_integer(record["artifactId"], "native recovery artifact ID", 1)
        require_sha256(record["artifactSha256"], "native recovery artifact digest")
        if record["artifactId"] in ids:
            raise ValueError("Native recovery artifact IDs must be unique")
        ids.add(record["artifactId"])
        artifacts[target] = dict(record)
    if set(artifacts) != set(NATIVE_TARGETS):
        raise ValueError("Native recovery requires all five targets")
    authority_bytes = canonical_json_bytes({"recovery": recovery, "selected": selected})
    root = Path(repository_root or Path(__file__).resolve().parents[1]).resolve(strict=True)
    plan_path, destination = Path(plan_path).absolute(), Path(destination).absolute()

    def output_safe():
        _require_capability_output_separate(destination, (plan_path,))
        if destination == root or root not in destination.parents:
            raise ValueError("Native recovery destination must be below the repository")
        for parent in destination.parents:
            if parent.exists() or parent.is_symlink():
                require_regular_directory(parent)
        if destination.exists() or destination.is_symlink():
            raise ValueError("Native recovery destination must not exist")

    output_safe()
    plan_bytes = read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    with tempfile.TemporaryDirectory(prefix="runtime-native-recovery-") as temporary:
        private = Path(temporary).resolve()
        captured_plan = private / "impact-plan.json"
        captured_plan.write_bytes(plan_bytes)
        plan = products._validate_plan(captured_plan, root)
        if plan["remoteBuildAuthorized"] is not True or plan["event"] not in {"pull_request", "merge_group"}:
            raise ValueError("Native recovery requires an authorized PR or merge-group plan")
        consumer = products.validate_producer(products._consumer(plan, os.environ if environ is None else environ)["producer"])
        if (producer["repository"] != consumer["repository"]
                or producer["event"] != consumer["event"]
                or producer.get("pullRequest") != consumer.get("pullRequest")):
            raise ValueError("Native recovery original producer must match the current repository and PR context")
        jobs = {target: f"product-validation / runtime-native-attestation-{target}" for target in NATIVE_TARGETS}
        observed = products._observe_ci_producer_jobs({target: producer for target in NATIVE_TARGETS},
            jobs_by_phase=jobs, trusted_workflow_sha=original_workflow, token=token)
        policy_root = private / "policy"
        trust = products._release_trust(root, plan["validationCommit"], policy_root)
        if trust is None:
            raise ValueError("Native recovery requires a tracked release signing policy")
        policy_inventory = regular_file_inventory(policy_root)
        prepared = private / "captured"
        prepared.mkdir()
        records = []
        expected_files = []
        for target in NATIVE_TARGETS:
            record = artifacts[target]
            name = f"codex-agent-runtime-release-handoff-{target}-{producer['tree']}-attempt-{producer['runAttempt']}"
            artifact = products._contract_ci_upload_metadata(record["artifactId"],
                record["artifactSha256"], name, producer, observed[0]["run"], token)
            products._require_artifact_job_window(observed[0], jobs[target], artifact)
            leaf = prepared / target / "runtime-input"
            leaf.mkdir(parents=True)
            # The original job and stable ranges bind transport; the unchanged
            # release verifier below authenticates every selected leaf byte.
            # Do not claim the unread outer archive's body hash was verified.
            with open_reference_archive(artifact, token) as (zipped, stream):
                entries = [entry for entry in zipped.infolist()
                           if entry.filename.startswith("runtime-input/") and not entry.is_dir()]
                if len(entries) != 9 or sum(entry.file_size for entry in entries) > 2 * 1024**3:
                    raise ValueError("Native recovery requires the exact bounded nine-file signed leaf")
                for entry in entries:
                    relative = entry.filename.removeprefix("runtime-input/")
                    output = leaf / relative
                    output.parent.mkdir(parents=True, exist_ok=True)
                    digest, total = hashlib.sha256(), 0
                    with zipped.open(entry) as incoming, output.open("xb") as outgoing:
                        while chunk := incoming.read(32 * 1024**2):
                            total += len(chunk)
                            if total > entry.file_size:
                                raise ValueError("Native recovery member exceeds its declared size")
                            digest.update(chunk)
                            outgoing.write(chunk)
                    if total != entry.file_size:
                        raise ValueError("Native recovery member is truncated")
                    expected_files.append({"relativePath": f"{target}/runtime-input/{relative}",
                                           "bytes": total, "sha256": "sha256:" + digest.hexdigest()})
                transferred = stream.transferred
            verified = read_runtime_variant_handoff(leaf, target=target,
                keyring=trust.keyring, keys_directory=trust.keys)
            actual = {phase: sha256_bytes(raw) for phase, raw in verified["receiptBytes"].items()}
            if actual != selected[target]:
                raise ValueError("Native recovery receipts differ from the current selected originals")
            records.append({"target": target, "artifact": artifact, "receiptSha256s": actual,
                            "archiveBytesRead": transferred, "archiveBodyHashed": False,
                            "verifiedScope": "complete-signed-runtime-handoff"})
        transport = {"producer": producer, "trustedWorkflowSha": original_workflow,
            "captureProducer": consumer, "captureTrustedWorkflowSha": trusted_workflow_sha,
            "observed": observed, "artifacts": records}
        raw = canonical_json_bytes(transport)
        write_canonical_json(prepared / "transport.json", transport)
        expected_files.append({"relativePath": "transport.json", "bytes": len(raw), "sha256": sha256_bytes(raw)})
        expected_files.sort(key=lambda record: record["relativePath"])
        if (read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True) != plan_bytes
                or read_regular_file_bytes(captured_plan) != plan_bytes
                or canonical_json_bytes({"recovery": recovery, "selected": selected}) != authority_bytes
                or regular_file_inventory(policy_root) != policy_inventory
                or regular_file_inventory(prepared) != expected_files):
            raise ValueError("Native recovery authority or original bytes changed before publication")
        output_safe()
        publish_regular_tree(prepared, destination, expected_inventory=expected_files)
    return destination


def capture_current_native_handoffs(plan_path, candidate_root, *, destination,
                                    trusted_workflow_sha, token, environ=None):
    """Capture each successful native signer. Downstream consumers still verify all signatures."""
    environment = os.environ if environ is None else environ
    require_no_signing_secret(environment)
    if type(token) is not str or not token:
        raise ValueError("Runtime handoff capture requires an observation token")
    candidate = Path(candidate_root).resolve(strict=True)
    destination = Path(destination).absolute()
    plan_path = Path(plan_path).absolute()

    def output_safe():
        _require_capability_output_separate(destination, (candidate, plan_path))
        if destination.exists() or destination.is_symlink():
            raise ValueError("Runtime handoff capture destination must not exist")

    output_safe()
    plan_bytes = read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    with tempfile.TemporaryDirectory(prefix="runtime-native-signers-") as temporary:
        private = Path(temporary).resolve()
        captured = private / "impact-plan.json"
        captured.write_bytes(plan_bytes)
        plan = products._validate_plan(captured, candidate)
        if plan["remoteBuildAuthorized"] is not True or plan["event"] not in {"pull_request", "merge_group"}:
            raise ValueError("Runtime handoff capture requires an authorized PR or merge-group plan")
        current = products.validate_producer(products._consumer(plan, environment)["producer"])
        uploads = _signing_uploads(current, NATIVE_TARGETS, trusted_workflow_sha, token, native=True)
        expected = []
        prepared = private / "captured"
        for target in NATIVE_TARGETS:
            producer, observation, located = uploads[target]
            archive = private / "handoff.zip"
            actual, _ = products._download_contract_ci_upload(located["id"], located["digest"],
                located["name"], producer, observation["run"], token, destination=archive)
            if actual != located:
                raise ValueError("Runtime native handoff changed during capture")
            zipped, _, _ = verified_zip_contents(archive, retained_paths=(), allow_empty_members=True,
                                                 **products._CATALOG_ZIP_LIMITS)
            # Authenticate the whole ZIP. Only the detached signed closure is passed onward.
            consumed = [row for row in zipped if row["relativePath"].startswith("runtime-input/")]
            if not consumed:
                raise ValueError("Missing native Runtime signed input")
            root = prepared / target
            products._extract_runtime_original_projection(archive, [
                row for row in zipped if row["relativePath"] == "caller.json" or row in consumed], root)
            archive.unlink()
            caller = products._canonical_control(root / "caller.json", "Native Runtime signer")
            if (products.validate_producer(caller["transportProducer"]) != producer
                    or caller.get("trustedWorkflowSha") != trusted_workflow_sha or caller.get("target") != target):
                raise ValueError("Native handoff differs from its exact signer")
            (root / "caller.json").unlink()
            expected.extend({**row, "relativePath": f"{target}/{row['relativePath']}"} for row in consumed)
        expected.sort(key=lambda row: row["relativePath"])
        require_no_signing_secret(environment)
        if (read_regular_file_bytes(plan_path, max_bytes=16 * 1024 * 1024, reject_symlink_parents=True) != plan_bytes
                or read_regular_file_bytes(captured) != plan_bytes
                or regular_file_inventory(prepared, allow_empty=True) != expected):
            raise ValueError("Native Runtime handoffs or plan changed during capture")
        output_safe()
        publish_regular_tree(prepared, destination, allow_empty=True, expected_inventory=expected)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Capture current native Runtime signer outputs.", allow_abbrev=False)
    for name in ("plan", "candidate-root", "native-handoffs"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--trusted-workflow-sha", required=True)
    args = parser.parse_args()
    capture_current_native_handoffs(args.plan, args.candidate_root, destination=args.native_handoffs,
        trusted_workflow_sha=args.trusted_workflow_sha, token=os.environ["GITHUB_TOKEN"])
