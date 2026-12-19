"""One caller-ordered signed-tooling lookup; never a second product planner."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from product_reuse import (
    _CATALOG_LIMIT, _CATALOG_ZIP_LIMITS, _release_trust,
    _runtime_prior_workflow_sha, _require_ci_workflow_reference,
    api_json, download_artifact, paginated_items,
)
from tooling_capture import capture_tooling_ci
from products.inventory import (
    git_inventory, load_canonical_json_bytes, publish_regular_tree, read_regular_file_bytes,
    require_array, require_integer, require_sha256, run_git, verified_zip_contents, write_canonical_json,
)
from products.receipt import validate_producer
from products.tooling import _COMPILER_INPUTS, _RUNTIME_PACKAGE_COMPILER_INPUTS
from runtime_reference_transport import measured


_API = "https://api.github.com/repos/codex-agent-labs/codex-agent/actions"
_NAME = re.compile(r"codex-agent-release-tooling-([0-9a-f]{40})-attempt-([1-9][0-9]*)")
_RUNTIME_NAME = re.compile(r"codex-agent-runtime-package-tooling-([0-9a-f]{40})-attempt-([1-9][0-9]*)")
_PRIOR_TOOLING_WORKFLOW_SHAS = (
    "00feb2e6ffc0e633042ac4cebfb6495718fb82f7",
    "cc4f623bf4d1e244a8469eea92c4baf9c00a5434",
    "07712206009da19a5de9c4d237cb241cda81be84",
    "894ecc38ae7463c98ee2742fca69c0f08dca56d2",
    "b4fbebd49866c0607bceee8fa9882f041ef0f2b0",
    "f339db79f75765d8dca66b4acee1cd7e88163cea",
    "6077e16066e7ee8cfd6c59088c4859dba2ebb146",
    "4552e2da1684d5af0b86386bf94e5113326761c5",
    "39a98de51cdc803d958187dc69e7940529b6d8e1",
    "8e3c5272c0ae38b225b772f264105908a0344dbb",
    "e8276706ada7114429b43228988b02fe57932b79",
    "54151c488002cd24ca2a191ee7324720192eebc1",
    # Protected publisher of the signed release-tooling original from run 45201645704.
    "10822b990e847b58f4338efea8902939f508b1cc",
)


@measured
def _original_tooling_workflow(producer, current_sha, token, *, repository_root=None):
    producer = validate_producer(producer, 'Original tooling producer hint')
    if not isinstance(current_sha, str) or re.fullmatch(r'[0-9a-f]{40}', current_sha) is None:
        raise ValueError('Tooling workflow requires a pinned current SHA')
    run = api_json(f"{_API}/runs/{producer['runId']}/attempts/{producer['runAttempt']}", token)
    pin = _runtime_prior_workflow_sha(run, current_sha)
    metadata_rotation = False
    if pin is None:
        # Exact reviewed tooling originals survive consumer-loader rotations.
        for prior in _PRIOR_TOOLING_WORKFLOW_SHAS:
            try:
                _require_ci_workflow_reference(run,
                    f"codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@{prior}", prior)
            except ValueError:
                continue
            pin = prior
            break
    if pin is None:
        if repository_root is None:
            raise ValueError('Original tooling lacks a reviewed publisher')
        refs = [ref for ref in require_array(run.get('referenced_workflows'), 'Original tooling references')
                if isinstance(ref, dict) and isinstance(ref.get('path'), str)
                and ref['path'].split('@', 1)[0] ==
                'codex-agent-labs/codex-agent/.github/workflows/product-validation.yml']
        if (len(refs) != 1 or refs[0].get('ref') != 'refs/heads/reuse-authority'
                or not isinstance(refs[0].get('sha'), str)
                or re.fullmatch(r'[0-9a-f]{40}', refs[0]['sha']) is None):
            raise ValueError('Original tooling lacks an exact protected publisher reference')
        pin = refs[0]['sha']
        _require_ci_workflow_reference(run,
            f'codex-agent-labs/codex-agent/.github/workflows/product-validation.yml@{pin}', pin)
        try:
            for sha in (pin, current_sha):
                if run_git(repository_root, '--no-replace-objects', 'rev-parse', f'{sha}^{{commit}}').strip() != sha:
                    raise ValueError('Tooling publisher must be an exact commit')
            run_git(repository_root, '--no-replace-objects', 'merge-base', '--is-ancestor', pin, current_sha)
            changed = run_git(repository_root, '--no-replace-objects', 'diff', '--no-ext-diff',
                '--no-textconv', '--no-renames', '--name-only', '-z', pin, current_sha, '--', binary=True)
        except subprocess.CalledProcessError as error:
            raise ValueError('Tooling rotation requires available ancestor publisher commits') from error
        # Protected parent and downstream SDK orchestration are not tooling. Original
        # child authority remains exact; capture still checks every compiler
        # input and actual JAR resource against current caller Git policy.
        # D48: authority-pinned immutable GitHub reads are protected data, never tooling inputs.
        if {name for name in changed.split(b'\0') if not name.startswith(b'.reuse/pinned-reads/')} - {
                                      b'', b'.reuse/approvals.json', b'.reuse/workflow-publication.json',
                                      b'.reuse/completed-reuse.json',
                                      b'.github/workflows/product-validation.yml',
                                      b'.github/workflows/sdk-validation.yml',
                                      b'.github/workflows/sdk-binding-parity.yml'}:
            raise ValueError('Tooling publisher rotation changes executable or other source bytes')
        metadata_rotation = True
    path = ".github/workflows/contract-validation.yml"
    if any(isinstance(ref, dict) and isinstance(ref.get('path'), str)
           and ref['path'].split('@', 1)[0] == f"codex-agent-labs/codex-agent/{path}"
           for ref in run['referenced_workflows']):
        if metadata_rotation and any(
                ref.get('ref') != 'refs/heads/reuse-authority'
                for ref in run['referenced_workflows'] if isinstance(ref, dict)
                and isinstance(ref.get('path'), str)
                and ref['path'].split('@', 1)[0] == f'codex-agent-labs/codex-agent/{path}'):
            raise ValueError('Original tooling child workflow lacks its protected publisher reference')
        _require_ci_workflow_reference(run, f"codex-agent-labs/codex-agent/{path}@{pin}", pin)
        return {'trusted_workflow_sha': pin, 'trusted_workflow_path': path,
                'trusted_job_name': 'product-validation / contract-validation / tooling-attestation'}
    return {'trusted_workflow_sha': pin}


def candidate_run_ids(artifacts):
    """Reuse the caller's global listing; hints still require full authentication."""
    candidates = []
    for artifact in artifacts:
        if (type(artifact) is not dict or type(artifact.get("name")) is not str
                or _NAME.fullmatch(artifact["name"]) is None or artifact.get("expired") is not False):
            continue
        identifier = artifact.get("id")
        run = artifact.get("workflow_run")
        run_id = run.get("id") if type(run) is dict else None
        if type(identifier) is int and identifier > 0 and type(run_id) is int and run_id > 0:
            candidates.append((identifier, run_id))
    return tuple(dict.fromkeys(run_id for _, run_id in sorted(candidates, reverse=True)))


def discover_tooling_ci(destination, repository_root, *, candidate_run_ids,
                        trusted_workflow_sha, policy_revision, java_executable, token, tooling_use="full"):
    """Candidate hints cannot bypass capture's original job/signature/policy gate."""
    if tooling_use not in {"full", "runtime-package"}:
        raise ValueError("Unsupported tooling discovery purpose")
    compiler_inputs = _RUNTIME_PACKAGE_COMPILER_INPUTS if tooling_use == "runtime-package" else _COMPILER_INPUTS
    artifact_name = _RUNTIME_NAME if tooling_use == "runtime-package" else _NAME
    runs = tuple(dict.fromkeys(require_integer(value, "Candidate tooling run ID", 1)
                               for value in candidate_run_ids))
    repository = Path(repository_root).resolve(strict=True)
    if run_git(repository, "rev-parse", f"{policy_revision}^{{commit}}").strip() != policy_revision:
        raise ValueError("Tooling discovery requires an exact caller policy commit")
    compiler = git_inventory(repository, policy_revision, compiler_inputs)
    if not isinstance(trusted_workflow_sha, str) or re.fullmatch(r"[0-9a-f]{40}", trusted_workflow_sha) is None:
        raise ValueError("Tooling discovery requires a pinned workflow SHA")
    java = Path(java_executable)
    if not java.is_absolute():
        raise ValueError("Tooling discovery requires an absolute caller Java path")
    java_bytes = read_regular_file_bytes(java, max_bytes=128 * 1024 * 1024, reject_symlink_parents=True)
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Tooling discovery destination must not exist")
    if destination != destination.parent.resolve(strict=False) / destination.name:
        raise ValueError("Tooling discovery requires a real absolute destination")
    for source in (repository, java):
        if destination == source or destination in source.parents or source in destination.parents:
            raise ValueError("Tooling discovery output overlaps caller inputs")
    report = {"schemaVersion": 1, "selected": None, "attempts": [], "toolingPolicy": None}
    with tempfile.TemporaryDirectory(prefix="tooling-discovery-") as temporary:
        root = Path(temporary).resolve()
        if _release_trust(repository, policy_revision, root) is None:
            raise ValueError("Tooling discovery requires caller-pinned release keys")
        prepared = root / "prepared"
        prepared.mkdir()
        for run_id in runs:
            artifacts = paginated_items(f"{_API}/runs/{run_id}/artifacts", "artifacts", token)
            for artifact in artifacts:
                match = artifact_name.fullmatch(artifact.get("name", "")) if type(artifact) is dict and type(artifact.get("name")) is str else None
                if match is None or artifact.get("expired") is not False:
                    continue
                identifier_hint = artifact.get("id")
                attempt = {"runId": run_id, "artifactId": identifier_hint
                           if type(identifier_hint) is int and identifier_hint > 0 else None}
                try:
                    # A local tree hint can reject obsolete compiler inputs, never admit tooling.
                    # Missing historical Git keeps the existing full authentication path.
                    try:
                        prior_compiler = git_inventory(repository, match[1], compiler_inputs)
                    except subprocess.CalledProcessError:
                        prior_compiler = None
                    if prior_compiler is not None and prior_compiler != compiler:
                        raise ValueError("Tooling candidate Git hint has incompatible compiler inputs")
                    identifier = require_integer(artifact.get("id"), "Tooling candidate artifact ID", 1)
                    digest = require_sha256(artifact.get("digest"), "Tooling candidate digest")
                    detail_url = f"{_API}/artifacts/{identifier}"
                    detail = api_json(detail_url, token)
                    if any(detail.get(field) != artifact.get(field) for field in
                           ("id", "name", "digest", "expired", "size_in_bytes", "workflow_run")):
                        raise ValueError("Tooling candidate changed after listing")
                    size = require_integer(detail.get("size_in_bytes"), "Tooling candidate bytes", 1)
                    if (size > _CATALOG_LIMIT or detail.get("archive_download_url") != detail_url + "/zip"
                            or type(detail.get("workflow_run")) is not dict
                            or detail["workflow_run"].get("id") != run_id):
                        raise ValueError("Tooling candidate transport is not the expected run/upload")
                    raw = download_artifact(detail, token)
                    if len(raw) != size:
                        raise ValueError("Tooling candidate transport length differs")
                    archive = root / "locator.zip"
                    archive.write_bytes(raw)
                    _, contents, _ = verified_zip_contents(archive, retained_paths=("caller.json",),
                        max_retained_bytes=16 * 1024 * 1024, allow_empty_members=True, **_CATALOG_ZIP_LIMITS)
                    caller = load_canonical_json_bytes(contents.get("caller.json", b""))
                    producer = validate_producer(caller.get("transportProducer") if type(caller) is dict else None)
                    if (producer["runId"] != run_id or producer["tree"] != match[1]
                            or producer["runAttempt"] != int(match[2])):
                        raise ValueError("Tooling locator differs from original upload identity")
                    policy = capture_tooling_ci(prepared / "capture", repository,
                        transport_archive=archive,
                        artifact_id=identifier, artifact_sha256=digest, transport_producer=producer,
                        policy_revision=policy_revision, java_executable=java, token=token,
                        **({"tooling_use": tooling_use} if tooling_use != "full" else {}),
                        **_original_tooling_workflow(producer, trusted_workflow_sha, token,
                                                     repository_root=repository))
                except (ValueError, OSError) as error:
                    attempt.update(result="miss", reason=str(error))
                    report["attempts"].append(attempt)
                    continue
                # Only invocation paths change; signed evidence/original receipts do not.
                for field in ("evidence", "publicKey", "keyring", "keysDirectory"):
                    policy[field] = str(destination / Path(policy[field]).relative_to(prepared))
                write_canonical_json(prepared / "capture/tooling-policy.json", policy)
                report["selected"] = {"artifactId": identifier, "artifactSha256": digest,
                                      "transportProducer": producer}
                report["toolingPolicy"] = policy
                attempt.update(result="selected", reason="authenticated-compatible-tooling")
                report["attempts"].append(attempt)
                break
            if report["selected"] is not None:
                break
        if read_regular_file_bytes(java, reject_symlink_parents=True) != java_bytes:
            raise ValueError("Caller Java changed during tooling discovery")
        write_canonical_json(prepared / "discovery.json", report)
        publish_regular_tree(prepared, destination, allow_empty=True)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("destination", "repository-root", "java-executable"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    for name in ("trusted-workflow-sha", "policy-revision"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--candidate-run-id", type=int, action="append", default=[])
    parser.add_argument("--purpose", choices=("full", "runtime-package"), default="full")
    args = parser.parse_args(argv)
    try:
        discover_tooling_ci(args.destination, args.repository_root, candidate_run_ids=args.candidate_run_id,
            trusted_workflow_sha=args.trusted_workflow_sha, policy_revision=args.policy_revision,
            java_executable=args.java_executable, token=os.environ["GITHUB_TOKEN"],
            **({"tooling_use": args.purpose} if args.purpose != "full" else {}))
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
