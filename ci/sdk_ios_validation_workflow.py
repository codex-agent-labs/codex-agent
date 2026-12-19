"""Execute elected Apple validation from authenticated original package inputs.

Full new validation replay and successful authenticated input context exits
precede the phase receipt. Native-completed predecessors retain references. Hosted upload observation remains a separate trust boundary.
"""

import argparse
import os
from pathlib import Path
from contextlib import ExitStack, nullcontext
import sys
import tempfile

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import product_reuse
from in_run_package_completion import in_run_package_completion
from runtime_reference_transport import measured
from sdk_metadata_policy import add_metadata_admission_arguments, metadata_admission_options
from products.inventory import (
    canonical_json_bytes, load_canonical_json_bytes, read_regular_file_bytes,
    require_integer, require_sha256, sha256_file, write_canonical_json,
)
from products.registry import PhaseInstanceId
from products.restore import verify_object
from products.restore import memoized_file_inventory as regular_file_inventory
from products.signing_isolation import require_no_signing_secret
from products.sdk_apple_content import _snapshot_apple_tree as snapshot_regular_tree
from products.sdk_apple_validation_source import capture_apple_validation_sources
from products.sdk_apple_validation_execution import verify_apple_validation_stage, replay_apple_validation_content
from products.sdk_apple_validation_context import verify_apple_validation_context
from products.sdk_apple_device_evidence import _original_directory
from products.sdk_apple_package_admission import (
    held_original_package, holding_original_packages, package_policy_identity,
)
from sdk_ios_original_package import verified_original_ios_package, verified_completed_ios_package
from sdk_ios_original_binary import verified_original_ios_binary
from sdk_ios_validation import execute as execute_validation
from sdk_ios_original_validation import (
    PACKAGE_REFERENCE_MEMBERS, PACKAGE_REFERENCE_NAME, validation_recovery_origin, verified_validation_recovery,
)


# V keeps an authenticated reference to P instead of P's payload; the layout
# names are owned by the reader (sdk_ios_original_validation), imported above.


def _recover_validation(plan, phase, producer, inputs, destination, *, repository_root, token, tooling):
    """Create new canonical output only after complete historical execution replay."""
    origin = validation_recovery_origin(phase)
    if origin is None:
        return None
    historical = origin["producer"]
    if (any(producer[name] != historical[name] for name in ("repository", "event", "pullRequest"))
            or (producer["runId"], producer["runAttempt"]) <=
               (historical["runId"], historical["runAttempt"])):
        return None
    from products.receipt import write_output_manifest
    recovery = destination / "recovery"
    recovery.mkdir()
    archive = recovery / "production-worker.zip"
    write_canonical_json(recovery / "origin.json", origin)
    with verified_validation_recovery(plan, producer, phase, origin, archive, package=inputs,
            repository_root=repository_root, token=token, download=True) as recovered:
        canonical = inputs["original"] / "inputs/contract-contract-binary-common/stage/outputs/evidence"
        content = replay_apple_validation_content(target=phase["target"], sdk_version=inputs["receipt"]["productVersion"],
            package_stage=inputs["stage"], package_receipt=inputs["receipt"],
            sdk_compatibility=inputs["sdk"]["directory"] / "sdk-compatibility.json",
            contract_digest=inputs["sdk"]["compatibility"]["contract"]["digest"],
            canonical_api=canonical / "canonical-api.json", canonical_coverage=canonical / "canonical-coverage.json",
            evidence_archive=recovered["evidenceArchive"], context=recovered["context"],
            repository=repository_root, source_revision=origin["producer"]["commit"], **tooling)
    # The original failed job remains failed. This stage belongs to the actual
    # current recovery; there is no invented prior stage or Gradle execution.
    stage = repository_root / "build/recovered-sdk-validation" / producer["tree"] / phase["target"]
    stage.mkdir(parents=True, exist_ok=False)
    write_canonical_json(stage / "outputs/validation/apple-validation.json", content)
    write_output_manifest(stage, "sdk", "sdk-ios", "validation", phase["target"],
        inputs["receipt"]["productVersion"], {"apple-validation-content": "outputs/validation"})
    write_canonical_json(recovery / "replay.json", {"schemaVersion": 1, "producer": producer,
        "buildKey": phase["buildKey"], "originSha256": product_reuse.sha256_bytes(canonical_json_bytes(origin))})
    return {"stage": stage, "evidenceArchive": archive, "evidenceSha256": origin["artifactSha256"],
            "outputInventory": regular_file_inventory(stage), "content": content}


@measured
def execute(plan, discovery, state, destination, *, target, expected_build_key,
            package_artifact_id=None, package_artifact_sha256=None, trusted_workflow_sha,
            binary_artifact_id=None, binary_artifact_sha256=None, rust_host,
            keyring, keys_directory, tooling_evidence, tooling_public_key,
            java_executable, policy_revision, required_trust_domain,
            repository_root, environ, token, tooling_keyring=None, tooling_keys_directory=None,
            sdk_apple_validation_policy=None, sdk_facade_metadata_admission=None,
            sdk_android_metadata_admission=None, retained_sdk_inputs_source=None, completed_frozen=None):
    """Finalize elected validation only after replay and immutable original retention."""
    require_no_signing_secret(environ)
    for artifact_id, digest in ((package_artifact_id, package_artifact_sha256),
                               (binary_artifact_id, binary_artifact_sha256)):
        if (artifact_id is None) != (digest is None):
            raise ValueError("Apple original upload ID and digest must be supplied together")
        if artifact_id is not None:
            require_integer(artifact_id, "Apple original artifact ID", 1)
            require_sha256(digest, "Apple original artifact digest")
    if target not in ("ios-arm64", "ios-simulator-arm64"):
        raise ValueError("SDK iOS validation requires an exact iOS target")
    root = Path(repository_root).resolve(strict=True)
    discovery, state, destination = product_reuse._product_materialization_paths(
        root, discovery, state, destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError("SDK iOS validation destination must not exist")
    if environ.get("GITHUB_ACTIONS") == "true":
        # Phase 9.1 capacity control, never admission: refuse before the
        # multi-GB state/package verification when the measured V peak
        # (package capture, Apple verifier scratch, Xcode/simulator) cannot fit.
        from runtime_reference_transport import sdk_ios_worker_preflight
        sdk_ios_worker_preflight(target, [Path(tempfile.gettempdir()).resolve(),
            destination.parent if destination.parent.is_dir() else root], environ=environ)
    developer = str(_original_directory(environ.get("DEVELOPER_DIR"), "Selected Apple Developer directory"))
    plan_bytes = read_regular_file_bytes(Path(plan), max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
    tooling = {"evidence": str(Path(tooling_evidence).absolute()),
        "publicKey": str(Path(tooling_public_key).absolute()),
        "javaExecutable": str(Path(java_executable).absolute()),
        "requiredTrustDomain": required_trust_domain,
        "keyring": str(Path(tooling_keyring).absolute()) if tooling_keyring is not None else None,
        "keysDirectory": str(Path(tooling_keys_directory).absolute()) if tooling_keys_directory is not None else None}
    admissions = {name: value for name, value in (
        ("sdk_facade_metadata_admission", sdk_facade_metadata_admission),
        ("sdk_android_metadata_admission", sdk_android_metadata_admission),
    ) if value is not None}
    instance = PhaseInstanceId("sdk", "sdk-ios", "validation", target)
    # One complete original package gate per process: the state admission keeps
    # its private capture open for this execution; all exits precede finalization.
    with holding_original_packages() as hold:
        verified = product_reuse._verified_product_state(plan, discovery, state, root, environ, tooling,
            sdk_original_workflow_sha=trusted_workflow_sha, requested_scope=(instance,),
            **({"sdk_apple_validation_policy": sdk_apple_validation_policy}
               if sdk_apple_validation_policy is not None else {}), **admissions,
                    **({"completed_frozen": completed_frozen} if completed_frozen is not None else {}))
        ready = verified.prior_ready_plans.get(instance)
        if ready is None or ready["buildKey"] != expected_build_key:
            raise ValueError("SDK iOS validation is not ready with the elected build key")
        package = PhaseInstanceId("sdk", "sdk-ios", "package", "ios")
        if package not in verified.sources or package not in verified.prior_carrier_phases:
            raise ValueError("SDK iOS validation lacks its selected original package")
        record = verified.prior_carrier_phases[package]
        original = None if completed_frozen is None else completed_frozen.envelope(record)
        package_authority = None if original is None else completed_frozen
        if original is None:
            original = verify_object(verified.sources[package], build_key=record["buildKey"],
                receipt_sha256=record["receiptSha256"], object_sha256=record["objectSha256"])
            package_authority = in_run_package_completion(original["receiptBytes"], record["objectSha256"])
        native_package = package_authority is not None
        version = verified.expected_fixed["versions"]["sdk"]
        if (tuple(original["receipt"][name] for name in ("product", "component", "phase", "target")) !=
                ("sdk", "sdk-ios", "package", "ios") or original["receipt"]["productVersion"] != version):
            raise ValueError("SDK iOS validation package identity/version differs from its selection")
        selection_bytes = {"impact-plan.json": plan_bytes,
                           "phase-plan.json": canonical_json_bytes(ready),
                           "producer.json": canonical_json_bytes(verified.producer)}
        destination = product_reuse._prepare_destination(destination, root)
        selection = destination / "selection"
        selection.mkdir()
        for name, raw in selection_bytes.items():
            (selection / name).write_bytes(raw)
        retained = {selection: regular_file_inventory(selection)}

        def retain(source, output):
            inventory = regular_file_inventory(source, allow_empty=True)
            snapshot_regular_tree(source, output, allow_empty=True)
            if (regular_file_inventory(source, allow_empty=True) != inventory or
                    regular_file_inventory(output, allow_empty=True) != inventory):
                raise ValueError("SDK iOS validation retained originals differ from their capture")
            retained[output] = inventory

        def retain_package_reference(package, output, artifact_id, artifact_sha256):
            capture = Path(package["packageCapture"])
            members = {name: read_regular_file_bytes(capture / name, max_bytes=16 * 1024 * 1024,
                                                     reject_symlink_parents=True)
                       for name in PACKAGE_REFERENCE_MEMBERS}
            transport = load_canonical_json_bytes(members["capture-transport.json"])
            artifact = transport.get("artifact") if isinstance(transport, dict) else None
            receipt_bytes = package["receiptBytes"]
            receipt_sha256 = product_reuse.sha256_bytes(receipt_bytes)
            if (not isinstance(artifact, dict)
                    or (artifact.get("id"), artifact.get("digest")) != (artifact_id, artifact_sha256)
                    or transport.get("packageReceiptSha256") != receipt_sha256
                    or transport.get("captureProducer") != package["receipt"]["producer"]
                    or members["original/shard/phase-receipt.json"] != receipt_bytes):
                raise ValueError("SDK iOS validation package reference differs from its verified capture")
            reference = canonical_json_bytes({
                "schemaVersion": 1,
                "packageArtifact": {"artifactId": artifact_id, "artifactSha256": artifact_sha256},
                "packageReceiptSha256": receipt_sha256,
                "packageBuildKey": package["receipt"]["buildKey"],
                "packageProducer": package["receipt"]["producer"],
            })
            for name, raw in {**members, PACKAGE_REFERENCE_NAME: reference}.items():
                (output / name).parent.mkdir(parents=True, exist_ok=True)
                with (output / name).open("xb") as stream:
                    stream.write(raw)
            expected = sorted(({"relativePath": name, "bytes": len(raw), "sha256": product_reuse.sha256_bytes(raw)}
                               for name, raw in {**members, PACKAGE_REFERENCE_NAME: reference}.items()),
                              key=lambda row: row["relativePath"])
            if regular_file_inventory(output, allow_empty=True) != expected:
                raise ValueError("SDK iOS validation package reference changed during retention")
            retained[output] = expected

        def retained_unchanged():
            if (canonical_json_bytes(ready) != selection_bytes["phase-plan.json"] or
                    canonical_json_bytes(verified.producer) != selection_bytes["producer.json"] or
                    read_regular_file_bytes(Path(plan), max_bytes=16 * 1024 * 1024,
                        reject_symlink_parents=True) != plan_bytes or
                    any(regular_file_inventory(path, allow_empty=True) != inventory
                        for path, inventory in retained.items())):
                raise ValueError("SDK iOS validation retained evidence or election changed")

        with tempfile.TemporaryDirectory(prefix="sdk-ios-validation-inputs-") as temporary:
            private = Path(temporary).resolve()
            selected_receipt = private / "package-receipt.json"
            selected_receipt.write_bytes(original["receiptBytes"])
            if package_artifact_id is None and not native_package:
                from sdk_apple_upload_locator import locate_original_apple_upload
                locator = locate_original_apple_upload(selected_receipt,
                    trusted_workflow_sha=trusted_workflow_sha, environ=environ, token=token)
                package_artifact_id, package_artifact_sha256 = locator["artifact_id"], locator["artifact_sha256"]
            sources = private / "source"
            capture_apple_validation_sources(root, verified.producer["commit"], sources)
            source_before = regular_file_inventory(sources)

            def unchanged():
                if (read_regular_file_bytes(Path(plan), max_bytes=16 * 1024 * 1024,
                        reject_symlink_parents=True) != plan_bytes
                        or regular_file_inventory(sources) != source_before
                        or read_regular_file_bytes(selected_receipt) != original["receiptBytes"]):
                    raise ValueError("SDK iOS validation selected inputs changed during execution")

            try:
                held = None if native_package else held_original_package(hold, original["receiptBytes"],
                    artifact_id=package_artifact_id, artifact_sha256=package_artifact_sha256,
                    policy=lambda: package_policy_identity(keyring=keyring, keys_directory=keys_directory,
                        tooling_evidence=tooling_evidence, tooling_public_key=tooling_public_key,
                        java_executable=java_executable, policy_revision=policy_revision,
                        required_trust_domain=required_trust_domain, tooling_keyring=tooling_keyring,
                        tooling_keys_directory=tooling_keys_directory, repository_root=root,
                        retained_sdk_inputs_source=retained_sdk_inputs_source))
                package_context = (verified_completed_ios_package(plan, selected_receipt,
                    completed_frozen=package_authority, repository_root=root, environ=environ, token=token,
                    trusted_workflow_sha=trusted_workflow_sha) if native_package else
                    nullcontext(held) if held is not None else
                    verified_original_ios_package(plan, selected_receipt,
                        artifact_id=package_artifact_id, artifact_sha256=package_artifact_sha256,
                        trusted_workflow_sha=trusted_workflow_sha, keyring=keyring, keys_directory=keys_directory,
                        repository_root=root, environ=environ, token=token, tooling_evidence=tooling_evidence,
                        tooling_public_key=tooling_public_key, java_executable=java_executable,
                        policy_revision=policy_revision, required_trust_domain=required_trust_domain,
                        tooling_keyring=tooling_keyring, tooling_keys_directory=tooling_keys_directory,
                        **({"retained_sdk_inputs_source": retained_sdk_inputs_source}
                           if retained_sdk_inputs_source is not None else {})))
                with package_context as inputs, ExitStack() as binary_context:
                    if native_package:
                        for name, identifier, digest in (("packageArtifact", package_artifact_id, package_artifact_sha256),
                                                          ("binaryArtifact", binary_artifact_id, binary_artifact_sha256)):
                            if identifier is not None and inputs[name] != {"artifactId": identifier, "artifactSha256": digest}:
                                raise ValueError("Selected Apple original differs from native completion")
                        package_artifact_id = inputs["packageArtifact"]["artifactId"]
                        package_artifact_sha256 = inputs["packageArtifact"]["artifactSha256"]
                        binary_artifact_id = inputs["binaryArtifact"]["artifactId"]
                        binary_artifact_sha256 = inputs["binaryArtifact"]["artifactSha256"]
                        retain(inputs["completedCapture"], destination / "originals/completed")
                    else:
                        binary = inputs["original"] / "inputs/sdk-sdk-ios-binary-ios"
                        binary_receipt = binary / "phase-receipt.json"
                        selected_binary_bytes = read_regular_file_bytes(binary_receipt,
                            max_bytes=16 * 1024 * 1024, reject_symlink_parents=True)
                        if binary_artifact_id is None:
                            from sdk_apple_upload_locator import locate_original_apple_upload
                            locator = locate_original_apple_upload(binary_receipt,
                                trusted_workflow_sha=trusted_workflow_sha, environ=environ, token=token)
                            binary_artifact_id, binary_artifact_sha256 = locator["artifact_id"], locator["artifact_sha256"]
                        binary_inputs = binary_context.enter_context(verified_original_ios_binary(
                            plan, binary_receipt, artifact_id=binary_artifact_id, artifact_sha256=binary_artifact_sha256,
                            trusted_workflow_sha=trusted_workflow_sha, repository_root=root, environ=environ, token=token,
                            rust_host=rust_host, tooling_evidence=tooling_evidence, tooling_public_key=tooling_public_key,
                            java_executable=java_executable, policy_revision=policy_revision,
                            required_trust_domain=required_trust_domain, tooling_keyring=tooling_keyring,
                            tooling_keys_directory=tooling_keys_directory))
                        if (binary_inputs["receiptBytes"] != selected_binary_bytes or
                                regular_file_inventory(binary_inputs["stage"]) != regular_file_inventory(binary / "stage")):
                            raise ValueError("Original Apple binary differs from the package's exact predecessor")
                        # P is retained by authenticated reference: its ~20 GB upload and
                        # extraction are never re-uploaded; consumers recapture it by digest.
                        retain_package_reference(inputs, destination / "originals/package",
                            package_artifact_id, package_artifact_sha256)
                        for name, capture in (("sdk", inputs["sdkCapture"]),
                                ("binary", binary_inputs["binaryCapture"]),
                                ("native", binary_inputs["native"]["captureRoot"])):
                            retain(capture, destination / "originals" / name)
                    retained[destination / "originals"] = regular_file_inventory(destination / "originals", allow_empty=True)
                    contract = inputs["original"] / "inputs/contract-contract-binary-common"
                    contract_receipt = contract / "phase-receipt.json"
                    contract_value = product_reuse.validate_phase_receipt(product_reuse._canonical_control(
                        contract_receipt, "Original signed Contract binary receipt"))
                    unchanged()
                    result = None
                    if native_package and validation_recovery_origin(ready) is not None:
                        result = _recover_validation(product_reuse._validate_plan(Path(plan), root), ready,
                            verified.producer, inputs, destination, repository_root=root, token=token,
                            tooling=dict(tooling_evidence=tooling_evidence, tooling_public_key=tooling_public_key,
                                java_executable=java_executable, policy_revision=policy_revision,
                                required_trust_domain=required_trust_domain, tooling_keyring=tooling_keyring,
                                tooling_keys_directory=tooling_keys_directory))
                    recovered_production = result is not None
                    if recovered_production:
                        content = result["content"]
                        retained[destination / "recovery"] = regular_file_inventory(destination / "recovery")
                    else:
                        result = execute_validation(ready, producer=verified.producer, sdk_version=version,
                            package_stage={"stage": inputs["stage"], "receiptPath": inputs["receiptPath"],
                                           "receipt": inputs["receipt"]},
                            contract_binary_stage={"stage": contract / "stage", "receiptPath": contract_receipt,
                                                   "receipt": contract_value},
                            sdk_compatibility=inputs["sdk"]["directory"] / "sdk-compatibility.json",
                            test_application=sources / "codex-agent-runtime-ios/apple/TestApp",
                            compiler_consumers=sources / "codex-agent-runtime-ios/apple/CompilerEvidence",
                            repository_root=root, destination=destination / "worker", environ=environ)
                        retained[destination / "worker"] = regular_file_inventory(destination / "worker", allow_empty=True)
                        canonical = contract / "stage/outputs/evidence"
                        api, coverage = canonical / "canonical-api.json", canonical / "canonical-coverage.json"
                        compatibility = inputs["sdk"]["directory"] / "sdk-compatibility.json"
                        module = root / "codex-agent-runtime-ios"
                        execution = module / "build/imported-sdk-validation" / verified.producer["tree"] / target
                        retain(result["evidenceArchive"].parent, destination / "execution")
                        # This is external execution identity, never a reusable output.
                        context = destination / "context"
                        context.mkdir()
                        write_canonical_json(context / "execution-context.json", {
                            "schemaVersion": 1, "producer": verified.producer, "target": target,
                            "packageArtifact": {"artifactId": package_artifact_id, "artifactSha256": package_artifact_sha256},
                            "binaryArtifact": {"artifactId": binary_artifact_id, "artifactSha256": binary_artifact_sha256},
                            "rustHost": rust_host, "developerDirectory": developer,
                            "originalWorkingDirectory": str(module),
                            "originalDeviceWorkDirectory": str(execution / "device-execution"),
                            "originalTestApplicationDirectory": str(execution / "device-consumer/CodexAgentTestApp"),
                            "evidenceSha256": result["evidenceSha256"],
                        })
                        execution_context = verify_apple_validation_context(context / "execution-context.json",
                            producer=verified.producer, target=target,
                            evidence_archive=destination / "execution" / result["evidenceArchive"].name,
                            original_working_directory=str(module))
                        retained[context] = regular_file_inventory(context)
                        content = verify_apple_validation_stage(validation_stage=result["stage"], target=target,
                            sdk_version=version, package_stage=inputs["stage"], package_receipt=inputs["receipt"],
                            sdk_compatibility=compatibility, contract_digest=inputs["sdk"]["compatibility"]["contract"]["digest"],
                            canonical_api=api, canonical_coverage=coverage,
                            evidence_archive=destination / "execution" / result["evidenceArchive"].name,
                            context=execution_context, repository=root, source_revision=verified.producer["commit"],
                            tooling_evidence=tooling_evidence, tooling_public_key=tooling_public_key,
                            java_executable=java_executable, policy_revision=policy_revision,
                            required_trust_domain=required_trust_domain, tooling_keyring=tooling_keyring,
                            tooling_keys_directory=tooling_keys_directory)
                    retained_unchanged()
            finally:
                unchanged()
    retained_unchanged()
    if sha256_file(result["evidenceArchive"]) != result["evidenceSha256"]:
        raise ValueError("SDK iOS validation raw archive changed during context exit")
    if regular_file_inventory(result["stage"]) != result["outputInventory"]:
        raise ValueError("SDK iOS validation output changed during context exit")
    if read_regular_file_bytes(result["stage"] / "outputs/validation/apple-validation.json",
            max_bytes=16 * 1024 * 1024, reject_symlink_parents=True) != canonical_json_bytes(content):
        raise ValueError("SDK iOS validation staged content differs from complete evidence replay")
    trust = "development" if verified.producer["event"] == "pull_request" else "release"
    require_no_signing_secret(environ)
    product_reuse._runtime_worker_checkout(root, verified.producer)
    shard = product_reuse.finalize_phase_object(stage_root=result["stage"], phase_plan=ready,
        producer=verified.producer, product_version=version, trust_domain=trust,
        destination=destination / "shard")
    return {**result, "evidenceArchive": (result["evidenceArchive"] if recovered_production else
            destination / "execution" / result["evidenceArchive"].name),
            "content": content, "shard": shard}


def main(argv=None) -> int:
    from reuse_qualification import add_completed_frozen_argument, completed_frozen_options
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("plan", "destination", "repository-root", "keyring", "keys-directory",
                 "tooling-evidence", "tooling-public-key", "java-executable"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--discovery-root", dest="discovery", type=Path, required=True)
    parser.add_argument("--state-root", dest="state", type=Path, required=True)
    parser.add_argument("--target", choices=("ios-arm64", "ios-simulator-arm64"), required=True)
    parser.add_argument("--rust-host", choices=("aarch64-apple-darwin",), required=True)
    for name in ("expected-build-key", "trusted-workflow-sha", "policy-revision"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("package-artifact-id", "binary-artifact-id"):
        parser.add_argument(f"--{name}", type=int)
    for name in ("package-artifact-sha256", "binary-artifact-sha256"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--required-trust-domain", choices=("development", "release"), required=True)
    parser.add_argument("--tooling-keyring", type=Path)
    parser.add_argument("--tooling-keys-directory", type=Path)
    parser.add_argument("--sdk-apple-validation-policy", type=Path)
    parser.add_argument("--retained-sdk-inputs-source", type=Path, default=argparse.SUPPRESS)
    add_metadata_admission_arguments(parser)
    add_completed_frozen_argument(parser)
    arguments = vars(parser.parse_args(argv))
    if (arguments["tooling_keyring"] is None) != (arguments["tooling_keys_directory"] is None):
        parser.error("Apple tooling keyring and keys directory must be supplied together")
    for phase in ("package", "binary"):
        if (arguments[f"{phase}_artifact_id"] is None) != (arguments[f"{phase}_artifact_sha256"] is None):
            parser.error("Apple original upload ID and digest must be supplied together")
    try:
        with metadata_admission_options(arguments) as admissions, completed_frozen_options(arguments) as semantic:
            if "retained_sdk_inputs_source" in arguments:
                arguments["retained_sdk_inputs_source"] = product_reuse._canonical_control(
                    arguments["retained_sdk_inputs_source"], "Original retained SDK input source")
            apple_policy = arguments.pop("sdk_apple_validation_policy")
            if apple_policy is not None:
                arguments["sdk_apple_validation_policy"] = product_reuse._canonical_control(
                    apple_policy, "Caller Apple validation policy")
            execute(**arguments, environ=os.environ, token=os.environ.get("GITHUB_TOKEN", ""),
                    **admissions, **semantic)
    except (OSError, ValueError) as error:
        from products.gradle_bootstrap import FetchExhausted, report_referenced_logs
        report_referenced_logs(str(error))
        if isinstance(error, FetchExhausted) and os.environ.get("GITHUB_OUTPUT") and os.environ.get("BUILD_KEY"):
            return error.report()
        parser.error(str(error))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
