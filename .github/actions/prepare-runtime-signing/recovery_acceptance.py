"""Admit one reviewed Runtime recovery without claiming current full acceptance."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ci"))

import product_reuse as products
from impact import evaluate_remote_build_authorization, require_oid
from producer_scope import OWNER_PULL_REQUESTS
from products.inventory import (
    canonical_json_bytes, git_regular_blob_bytes, load_json_bytes,
    read_regular_file_bytes, run_git,
)
from reuse import github_output
from products.registry import PHASE_INSTANCE_IDS, PhaseInstanceId
from products.reuse import _phase_git_inventories


# GitHub removes old runs without notice: 36915181232 (2026-10-01) answered 404 on 2026-12-31.
# This anchor is the completed all-green pull request run of merged PR 57 (2026-12-26).
# Renew it from a later completed green run before it is 90 days old.
BASELINE_PRODUCER = {
    "commit": "da0dc37d0910b7ce1ea98f10301653ec7c6ec257",
    "event": "pull_request", "pullRequest": 57,
    "repository": "codex-agent-labs/codex-agent", "runAttempt": 2,
    "runId": 51939491272, "tree": "0a3f9f6d89af0716fc066a2adda9409bb6df8214",
    "workflowPath": ".github/workflows/ci.yml",
}
BASELINE_WORKFLOW = "67c6dcff31599960594759d6e2ccf910697d3f00"
BASELINE_JOB = 160642285076
# Content baseline of the generic reviewed scope. It is a Git tree, not a run.
BASELINE_TREE = "10c7271a886a805e74a8aeb51e8eee0b1f478944"
JOB_NAME = "product-validation / CI / merge-gate"
CORRECTION_REVISION = "1ff05773e873e64633a050b4cef33f37167c2f38"
# This correction changes metadata keys, never Contract/Runtime B/P/V inputs.
PRODUCT_CORRECTION_REVISION = "ddf9f3f839b82e3de978437576da11bb0c0e1439"
PRODUCT_CORRECTION_FILES = {
    "ci/products/aggregate.py", "ci/products/runtime_aggregate.py",
    "ci/products/runtime_adapter_content.py", "ci/products/adapter_runtime_inputs.py",
    "ci/tests/test_product_runtime_aggregate.py", "ci/tests/test_product_runtime_integration.py",
}
CI = ".github/workflows/ci.yml"
CORRECTED_FILES = {
    ".github/actions/prepare-runtime-signing/action.yml",
    "ci/tests/test_prepare_runtime_signing_action.py",
}
HELPER = ".github/actions/prepare-runtime-signing/recovery_acceptance.py"
NEW_FILES = {HELPER, "ci/tests/test_runtime_recovery_acceptance.py"}
# The completed reuse controls keep their independently reviewed immutable bytes.
REUSE_CONTROL_REVISION = "b95e95744924e84155330ac911f1078ced79ad6f"
# Only the per-open download transport is corrected; phase trust stays at B95.
REFERENCE_TRANSPORT_REVISION = "7fa71dc38f1e5107a7bdd53ae7f3fe4128fb247b"
REFERENCE_TRANSPORT_FILES = {"ci/runtime_reference_archive.py", "ci/tests/test_reference_archive_download.py"}
REUSE_NEW_FILES = {
    "ci/products/verified_evidence.py", "ci/runtime_reference_archive.py",
    "ci/runtime_reference_transport.py", "ci/tests/test_persistent_runtime_evidence.py",
    "ci/tests/test_runtime_reference_transport.py",
}
REUSE_FIXED_FILES = REUSE_NEW_FILES | {
    ".github/actions/capture-runtime-state/action.yml", ".github/actions/collect-runtime-wave/action.yml",
    "ci/products/restore.py", "ci/products/reuse.py", "ci/products/selection.py",
    "ci/runtime_prepared_state.py", "ci/runtime_signing_preparation.py",
    "ci/tests/test_ci.py", "ci/tests/test_product_restore.py",
    "ci/tests/test_product_reuse_adapter.py",
    "ci/tests/test_runtime_aggregate_upload.py", "ci/tests/test_runtime_prepared_state.py",
    "ci/tests/test_runtime_signing_preparation.py",
}
REUSE_FIXED_FILES -= REFERENCE_TRANSPORT_FILES
# Only these independently reviewed cache controls supersede their B95 bytes.
# Product ownership and all other completed reuse gates remain fixed.
CACHE_CONTROL_REVISION = "ff966b6ba12e3a1bf693fa6997a379eb766ae3be"
CACHE_NEW_FILES = {
    ".github/actions/hydrated-evidence-cache/.gitignore",
    ".github/actions/hydrated-evidence-cache/action.yml",
    ".github/actions/hydrated-evidence-cache/cache.mjs",
    ".github/actions/hydrated-evidence-cache/cache.test.mjs",
    ".github/actions/hydrated-evidence-cache/entry.mjs",
    ".github/actions/hydrated-evidence-cache/execute.mjs",
    ".github/actions/hydrated-evidence-cache/package.json",
    ".github/actions/hydrated-evidence-cache/package-lock.json",
    ".github/workflows/hosted-reuse-cache-proof.yml",
    "ci/hydrated_evidence.py", "ci/hosted_reuse_proof.py",
    "ci/tests/test_hydrated_evidence.py", "ci/tests/data/hosted-frozen-reuse.json",
}
CACHE_FIXED_FILES = CACHE_NEW_FILES | {
    "ci/products/selection.py", ".github/actions/capture-runtime-state/action.yml",
    ".github/actions/capture-sdk-transport/action.yml", ".github/workflows/product-validation.yml",
    "ci/product_reuse.py", "ci/runtime_workflow.py", "ci/sdk_workflow.py",
    "ci/tests/test_product_resume_workflow.py",
}
REUSE_FIXED_FILES -= CACHE_FIXED_FILES
SDK_CONTROL_FILES = {
    ".github/actions/capture-sdk-transport/action.yml", ".github/actions/sdk-ios-binary-worker/action.yml",
    "ci/tests/test_sdk_transport_capture.py",
    ".github/actions/run-ci-lane/action.yml", ".github/actions/run-ci-lane/sdk_prerequisite_reuse.py",
    "ci/tests/test_sdk_prerequisite_reuse.py",
    ".github/workflows/apple-runtime-evidence.yml", "ci/sdk_handoff.py", "ci/sdk_workflow.py",
    "ci/tests/test_runtime_original_ci.py", "ci/tests/test_sdk_handoff.py",
    "ci/tests/test_sdk_workflow.py", "ci/tests/test_sdk_ios_binary_worker_wiring.py",
    "ci/tooling_discovery.py", "ci/tests/test_tooling_discovery.py",
    ".github/actions/capture-sdk-tooling/action.yml",
    "ci/tests/test_product_resume_workflow.py",
    ".github/workflows/sdk-binding-parity.yml",
    "gradle/build-logic/src/main/kotlin/CrossLanguageJavaBindingTasks.kt",
    "gradle/build-logic/src/main/kotlin/CrossLanguageNativeWrapperBindingEvidence.kt",
    "gradle/build-logic/src/main/kotlin/CrossLanguageNativeWrapperValidationEvidence.kt",
    "gradle/build-logic/src/main/kotlin/CrossLanguageCAbiBindingEvidence.kt",
    "gradle/build-logic/src/test/kotlin/SdkVerificationTaskGraphTest.kt",
    "gradle/build-logic/src/test/kotlin/CrossLanguageNativeWrapperBindingEvidenceTest.kt",
    "gradle/build-logic/src/test/kotlin/CrossLanguageCAbiBindingEvidenceTest.kt",
    "gradle/build-logic/src/test/kotlin/CrossLanguageJavaBindingTasksTest.kt",
}
NEW_FILES |= REUSE_NEW_FILES
NEW_FILES |= CACHE_NEW_FILES
NEW_FILES |= {".github/actions/run-ci-lane/sdk_prerequisite_reuse.py", "ci/tests/test_sdk_prerequisite_reuse.py"}
NEW_FILES.add("ci/tests/test_reference_archive_download.py")
NEW_FILES.add("gradle/build-logic/src/test/kotlin/CrossLanguageJavaBindingTasksTest.kt")
CONTROL_FILES = CORRECTED_FILES | PRODUCT_CORRECTION_FILES | NEW_FILES | {
    CI, ".github/workflows/product-validation.yml",
    ".github/workflows/contract-validation.yml",
    "ci/product_reuse.py", "ci/contract_retained_recovery.py",
    "ci/tests/test_contract_retained_recovery.py", "ci/tests/test_contract_attestation_workflow.py",
    "ci/runtime_preparation_capture.py", "ci/tests/test_runtime_preparation_capture.py",
    "ci/runtime_workflow.py", "ci/tests/test_runtime_workflow.py",
    "ci/runtime_prepared_release.py", "ci/tests/test_runtime_prepared_release.py",
    "ci/runtime_original_ci.py", "ci/tests/test_runtime_aggregate_original_ci.py",
    "ci/runtime_aggregate_release.py", "ci/tests/test_runtime_aggregate_release.py",
    "ci/products/runtime_aggregate_handoff.py", "ci/tests/test_runtime_aggregate_handoff.py",
    "ci/tests/test_runtime_native_attestation_workflow.py",
    "ci/tests/test_runtime_aggregate_attestation_workflow.py",
}
CONTROL_FILES |= REUSE_FIXED_FILES | SDK_CONTROL_FILES | REFERENCE_TRANSPORT_FILES
CONTROL_FILES |= CACHE_FIXED_FILES

# Current signed Runtime closure from 49450360981/5 (D39 re-pin): this source ancestor has
# the exact 80e6ddd8 producer tree and is present in fresh full branch checkouts.
# Original receipt/signature gates retain 80e6ddd8; no full-head acceptance.
SDK_FROZEN_REVISION = "da26150aa62f02766f576f1869ebe45f5990ae2f"
SDK_REGISTRY = "ci/products/registry.py"
# Reviewed SDK package selector; non-SDK inventories remain frozen.
SDK_SELECTION_REVISION = "da26150aa62f02766f576f1869ebe45f5990ae2f"
SDK_SELECTOR = "ci/products/selection.py"
# Exact reviewed caller syntax only; actual PR authorization remains below.
SDK_RECOVERY_CALLER = (
    b"      sdkRecoveryOnly: ${{ github.event_name == 'pull_request' && "
    b"contains(github.event.pull_request.labels.*.name, 'ci:sdk-recovery') && "
    b"!contains(github.event.pull_request.labels.*.name, 'ci:tooling-only') }}"
)
# Reviewed canonical LF writer correction. Historical acceptance never admits
# the resulting new aggregate key; ordinary production/signature gates do that.
SDK_AGGREGATE_CORRECTION = "1b33491ad273aa42ba0d6b4cd7d7b98562141ad8"
# Phase9 Runtime recovery may execute only this separately reviewed product
# correction. This never broadens SDK-only recovery or admits its new outputs.
RUNTIME_POSIX_CORRECTION = "43860b0b3acdb51d23c69b1a01df8716bd2257d1"


def _tree(root, revision):
    entries = {}
    for record in run_git(root, "ls-tree", "-r", "-z", revision, binary=True).split(b"\0"):
        if record:
            metadata, path = record.split(b"\t", 1)
            entries[path.decode("utf-8")] = tuple(metadata.decode("ascii").split())
    return entries


def _blob(root, revision, path):
    return git_regular_blob_bytes(root, revision, path, max_bytes=16 * 1024 * 1024)


def _activated_ci(original, sha):
    """Exact protected caller transition; source identity is resolved externally."""
    require_oid(sha, "Reviewed recovery source")
    jobs = list(re.finditer(rb"(?ms)^  product-validation:\n.*?(?=^  [a-z][a-z0-9-]*:|\Z)", original))
    if len(jobs) > 1 or not jobs and re.search(rb"^  [a-z][a-z0-9-]*:", original, re.MULTILINE):
        raise ValueError("Recovery caller must have exactly one product-validation job")
    start, end = jobs[0].span() if jobs else (0, len(original))
    caller = original[start:end]
    prefix = b"    uses: codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@"
    pattern = re.compile(b"^" + re.escape(prefix) + b"(?:[0-9a-f]{40}|reuse-authority)$", re.MULTILINE)
    if len(pattern.findall(caller)) != 1:
        raise ValueError("Recovery caller must have exactly one protected workflow reference")
    result = pattern.sub(lambda match: prefix + b"reuse-authority", caller)
    source = re.compile(rb"^      trustedWorkflowSha: [0-9a-f]{40}\n", re.MULTILINE)
    references = source.findall(result)
    source_fields = re.findall(rb"^      trustedWorkflowSha:.*$", result, re.MULTILINE)
    if (len(source_fields) != len(references) or len(references) > 1
            or references and prefix + b"reuse-authority" in caller
            or re.search(rb"^      trustedSourceSha:", result, re.MULTILINE)):
        raise ValueError("Protected recovery caller cannot supply workflow source identity")
    result = source.sub(b"", result)
    return original[:start] + result + original[end:]


def _reviewed_scope(trusted, candidate, sha):
    caller = _blob(trusted, sha, CI)
    if ([line for line in caller.splitlines() if line.startswith(b"      sdkRecoveryOnly:")]
            == [SDK_RECOVERY_CALLER]
            and [line for line in caller.splitlines() if line.startswith(b"      runtimeRecoveryOnly:")]
            == [b"      runtimeRecoveryOnly: false"]):
        return _sdk_reviewed_scope(trusted, candidate, sha)
    if (caller.splitlines().count(b"      sdkRecoveryOnly: true") == 1
            and caller.splitlines().count(b"      runtimeRecoveryOnly: false") == 1):
        return _sdk_reviewed_scope(trusted, candidate, sha)
    if (caller.splitlines().count(b"      runtimeRecoveryOnly: true") == 1
            and caller.splitlines().count(b"      sdkRecoveryOnly: false") == 1):
        return _sdk_reviewed_scope(trusted, candidate, sha, allow_posix_correction=True)
    baseline = _tree(trusted, BASELINE_TREE)
    reviewed = _tree(trusted, sha)
    changed = {path for path in baseline.keys() | reviewed.keys() if baseline.get(path) != reviewed.get(path)}
    if not changed <= CONTROL_FILES or any(
        reviewed.get(path, ())[:2] != ("100644", "blob")
        or (path in baseline and baseline[path][:2] != ("100644", "blob"))
        or (path not in baseline and path not in NEW_FILES)
        for path in changed
    ):
        raise ValueError("Recovery reviewed delta contains unrelated content, modes or deletions")
    if not NEW_FILES <= reviewed.keys():
        raise ValueError("Reviewed recovery helper and focused test are missing")
    corrected = _tree(trusted, CORRECTION_REVISION)
    if any(corrected.get(path, ())[:2] != ("100644", "blob")
           or reviewed.get(path) != corrected[path] for path in CORRECTED_FILES):
        raise ValueError("Recovery action or composition test differs from the reviewed correction")
    product_corrected = _tree(trusted, PRODUCT_CORRECTION_REVISION)
    if any(product_corrected.get(path, ())[:2] != ("100644", "blob")
           or reviewed.get(path) != product_corrected[path] for path in PRODUCT_CORRECTION_FILES):
        raise ValueError("Recovery metadata verifier differs from the fixed reviewed correction")
    reuse_reviewed = _tree(trusted, REUSE_CONTROL_REVISION)
    if any(reuse_reviewed.get(path, ())[:2] != ("100644", "blob")
           or reviewed.get(path) != reuse_reviewed[path] for path in REUSE_FIXED_FILES):
        raise ValueError("Completed reuse controls differ from their fixed reviewed checkpoint")
    transport_reviewed = _tree(trusted, REFERENCE_TRANSPORT_REVISION)
    if any(transport_reviewed.get(path, ())[:2] != ("100644", "blob")
           or reviewed.get(path) != transport_reviewed[path] for path in REFERENCE_TRANSPORT_FILES):
        raise ValueError("Reference transport differs from its fixed reviewed correction")
    cache_reviewed = _tree(trusted, CACHE_CONTROL_REVISION)
    if any(cache_reviewed.get(path, ())[:2] != ("100644", "blob")
           or reviewed.get(path) != cache_reviewed[path] for path in CACHE_FIXED_FILES):
        raise ValueError("Persistent cache controls differ from their fixed reviewed checkpoint")
    current = _tree(candidate, "HEAD")
    if current.keys() != reviewed.keys() or any(
        current[path] != reviewed[path] for path in current if path != CI
    ) or current.get(CI, ())[:2] != ("100644", "blob"):
        raise ValueError("Recovery candidate differs from the independently reviewed control tree")
    if _blob(candidate, "HEAD", CI) != _activated_ci(_blob(trusted, sha, CI), sha):
        raise ValueError("Recovery candidate caller has changes beyond exact activation pins")


def _sdk_reviewed_scope(trusted, candidate, sha, *, allow_posix_correction=False):
    """Keep SDK recovery frozen; Runtime mode additionally pins four binary inputs."""
    baseline = _tree(trusted, SDK_FROZEN_REVISION)
    reviewed = _tree(trusted, sha)
    changed = {path for path in baseline.keys() | reviewed.keys()
               if baseline.get(path) != reviewed.get(path)}
    if any(not (path == "ci/run-lane.sh"
                and baseline.get(path, ())[:2] == reviewed.get(path, ())[:2] == ("100755", "blob"))
           and (reviewed.get(path, ())[:2] != ("100644", "blob")
                or path in baseline and baseline[path][:2] != ("100644", "blob"))
           for path in changed):
        raise ValueError("SDK recovery reviewed delta contains modes, symlinks or deletions")
    if (len(PHASE_INSTANCE_IDS) != 112 or reviewed.get(SDK_REGISTRY) != baseline.get(SDK_REGISTRY)
            or reviewed.get(SDK_REGISTRY, ())[:2] != ("100644", "blob")):
        raise ValueError("SDK recovery product registry differs from frozen authority")
    selection_authority = _tree(trusted, SDK_SELECTION_REVISION)
    if (reviewed.get(SDK_SELECTOR) != selection_authority.get(SDK_SELECTOR)
            or reviewed.get(SDK_SELECTOR, ())[:2] != ("100644", "blob")):
        raise ValueError("SDK recovery selector differs from independently reviewed authority")
    instances = tuple(instance for instance in PHASE_INSTANCE_IDS if instance.product != "sdk")
    before = _phase_git_inventories(trusted, SDK_FROZEN_REVISION, instances)
    after = _phase_git_inventories(trusted, sha, instances)
    corrected = _phase_git_inventories(trusted, RUNTIME_POSIX_CORRECTION, tuple(
        PhaseInstanceId("runtime", target, "binary", target)
        for target in ("linux-arm64", "linux-x64", "macos-arm64", "macos-x64")
    )) if allow_posix_correction else {}
    for instance in instances:
        if before[instance] != after[instance]:
            aggregate = PhaseInstanceId("runtime", "runtime-aggregate", "metadata", "aggregate")
            if instance == aggregate and after[instance] == _phase_git_inventories(
                    trusted, SDK_AGGREGATE_CORRECTION, (aggregate,))[aggregate]:
                continue
            if instance in corrected and after[instance] == corrected[instance]:
                continue
            raise ValueError(f"SDK recovery changes frozen product inputs: {instance}")
    current = _tree(candidate, "HEAD")
    if current.keys() != reviewed.keys() or any(
            current[path] != reviewed[path] for path in current if path != CI
    ) or current.get(CI, ())[:2] != ("100644", "blob"):
        raise ValueError("SDK recovery candidate differs from independently reviewed control tree")
    if _blob(candidate, "HEAD", CI) != _activated_ci(_blob(trusted, sha, CI), sha):
        raise ValueError("SDK recovery candidate caller has changes beyond exact activation pins")


def verify_recovery_acceptance(repository_root, trusted_workflow_sha, *, token, environ,
                              trusted_source_sha=None):
    # Both authorities are workflow-owned: native publisher identity and the
    # independent protected approval's source. Context checks do not grant trust.
    publisher = require_oid(trusted_workflow_sha, "Executing recovery workflow SHA")
    sha = require_oid(trusted_source_sha or publisher, "Reviewed recovery source SHA")
    trusted = Path(__file__).resolve().parents[3]
    candidate = Path(repository_root).resolve(strict=True)
    if (candidate == trusted
            or Path(run_git(candidate, "rev-parse", "--show-toplevel").strip()).resolve() != candidate
            or Path(run_git(trusted, "rev-parse", "--show-toplevel").strip()).resolve() != trusted):
        raise ValueError("Recovery requires distinct candidate and reviewed Git checkout roots")
    if (run_git(trusted, "rev-parse", "HEAD").strip() != sha
            or run_git(trusted, "status", "--porcelain", "--untracked-files=no").strip()
            or run_git(candidate, "status", "--porcelain", "--untracked-files=no").strip()):
        raise ValueError("Recovery executable or candidate tracked checkout is not its clean pinned source")
    commit = require_oid(environ.get("GITHUB_SHA"), "Current recovery GitHub SHA")
    if (environ.get("GITHUB_ACTIONS") != "true"
            or environ.get("GITHUB_EVENT_NAME") != "pull_request"
            or environ.get("GITHUB_REPOSITORY") != BASELINE_PRODUCER["repository"]
            or run_git(candidate, "rev-parse", "HEAD").strip() != commit):
        raise ValueError("Recovery requires the actual current same-repository PR checkout")
    payload = load_json_bytes(read_regular_file_bytes(Path(environ["GITHUB_EVENT_PATH"]),
        max_bytes=16 * 1024 * 1024, reject_symlink_parents=True))
    request = payload["pull_request"]
    base, head = request["base"]["sha"], request["head"]["sha"]
    number = payload.get("number")
    if type(number) is not int or number not in OWNER_PULL_REQUESTS:
        raise ValueError("Recovery pull request is not a reviewed owner")
    if run_git(candidate, "rev-list", "--parents", "-n", "1", "HEAD").split() != [commit, base, head]:
        raise ValueError("Recovery tested merge does not bind the actual event base/head")
    authorized, _, _ = evaluate_remote_build_authorization(
        event="pull_request", event_payload=payload, repository=BASELINE_PRODUCER["repository"],
        pull_request=number, base_commit=base, head_commit=head, validation_commit=commit,
        validation_tree=run_git(candidate, "rev-parse", "HEAD^{tree}").strip(),
        github_ref=environ.get("GITHUB_REF"), github_sha=commit, dispatch_approved=False,
    )
    if not authorized:
        raise ValueError("Recovery current PR event is not authorized for remote continuation")
    _reviewed_scope(trusted, candidate, sha)
    observed = products._observe_ci_producer_jobs(
        {"acceptance": dict(BASELINE_PRODUCER)}, jobs_by_phase={"acceptance": JOB_NAME},
        trusted_workflow_sha=BASELINE_WORKFLOW, token=token,
    )
    jobs = products._matching_ci_jobs(observed[0]["jobs"], JOB_NAME)
    if len(jobs) != 1 or jobs[0]["id"] != BASELINE_JOB:
        raise ValueError("Recovery acceptance is not the fixed successful historical job")
    return {"recovery_control_admitted": True, "full_acceptance_current": False,
        "executing_workflow_sha": publisher, "reviewed_source_sha": sha,
        "historical_acceptance_producer": dict(BASELINE_PRODUCER),
        "historical_acceptance_job_id": BASELINE_JOB,
        "historical_acceptance_workflow_sha": BASELINE_WORKFLOW}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--trusted-workflow-sha", required=True)
    parser.add_argument("--trusted-source-sha")
    parser.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = verify_recovery_acceptance(args.repository_root, args.trusted_workflow_sha,
            token=os.environ["GITHUB_TOKEN"], environ=os.environ,
            trusted_source_sha=args.trusted_source_sha)
        result["historical_acceptance_producer"] = canonical_json_bytes(
            result["historical_acceptance_producer"]).decode().strip()
        github_output(args.github_output, result)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
