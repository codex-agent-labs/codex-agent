"""Validate incremental SDK completion controls after independent native admission.

These checks do not create semantic authority. The native issuer authenticates
the successful admission upload and each consumed original object. The consumer
authenticates its attestation before creating the sealed completed-reuse capability.
"""

from contextlib import contextmanager
import os
from pathlib import Path

from products.inventory import (
    canonical_json_bytes, load_canonical_json_bytes, load_json_bytes, require_exact_keys,
    require_relative_path, require_sha256, sha256_bytes, validate_file_record,
)
from producer_scope import OWNER_PULL_REQUESTS
from products.receipt import validate_phase_receipt, validate_producer
from products.registry import PHASE_INSTANCE_IDS, PhaseInstanceId
from sdk_phase import CHECKPOINT_ROUTES, SDK_FAMILY_INSTANCES


IDENTITY = ("product", "component", "phase", "target")
OBJECT = ("buildKey", "receiptSha256", "objectSha256")
LIMIT = 16 * 1024 * 1024
IOS_PACKAGE = PhaseInstanceId("sdk", "sdk-ios", "package", "ios")
COLLECTED_VALIDATION_JOB = "product-validation / sdk-collect-9"
_CORE_COLLECTOR = "product-validation / sdk-core-binary-wave / sdk-collect-11"
_CORE_PACKAGE_COLLECTOR = "product-validation / sdk-core-package-wave / sdk-collect-12"
# The legacy JavaScript frontend precedes family continuation routing, but its
# successful collector uses the same bounded, independently verified format.
_COLLECTED_WAVES = {"product-validation / sdk-collect-1": 1,
                    "product-validation / sdk-collect-19": 19,
                    # Package replay has its own reader; do not also register it
                    # as a generic compact replay through CHECKPOINT_ROUTES.
                    "product-validation / sdk-collect-5": 5,
                    **{job: row.wave for job, row in CHECKPOINT_ROUTES.items()}}
SOURCE_PLAN = "product-resume-inputs/plan/impact-plan.json"
_SOURCE_UPLOADS = {
    "product-validation / product-resume": "codex-agent-product-resume-",
    "product-validation / plan": "codex-agent-planned-product-resume-",
    **{job: f"codex-agent-sdk-wave-{wave}-state-" for job, wave in _COLLECTED_WAVES.items()},
}


def _identity(record):
    return PhaseInstanceId(*(record.get(field) for field in IDENTITY))


def original_worker_member(spec):
    """Compact states omit bodies; consumption uses exact original workers."""
    return spec["schemaVersion"] in (3, 4)


def source_predecessor_context(spec):
    return type(spec) is dict and type(spec.get("schemaVersion")) is int and spec["schemaVersion"] == 4


def source_predecessors(spec):
    """Observed source context, never additional native completion claims."""
    if not source_predecessor_context(spec):
        return {}
    rows = spec.get("sourcePredecessors")
    if type(rows) is not list or not rows or len(rows) > len(PHASE_INSTANCE_IDS):
        raise ValueError("Planned SDK completion requires bounded source predecessors")
    result = _records(rows, "Planned SDK source predecessors")
    for row in result.values():
        require_exact_keys(row, set(IDENTITY + OBJECT), "Planned SDK source predecessor")
        for field in OBJECT:
            require_sha256(row[field], "Planned SDK predecessor " + field)
    return result


def collected_validation(spec):
    return (type(spec) is dict and type(spec.get("source")) is dict
            and type(spec["source"].get("jobName")) is str
            and spec["source"]["jobName"] in _COLLECTED_WAVES)


def _records(rows, label):
    import reuse_qualification
    return reuse_qualification._phase_records(rows, label)


def _object_limit(instance):
    if instance == IOS_PACKAGE:
        return 8 * 1024**3
    if instance in (SDK_FAMILY_INSTANCES['android-binary'] | SDK_FAMILY_INSTANCES['android-package']
                    | SDK_FAMILY_INSTANCES['native-package'] | SDK_FAMILY_INSTANCES['native-validation']):
        # Packages and native validation's compiled test closures are bounded
        # object bodies, not JSON controls. Receipt/manifest JSON keeps LIMIT.
        return 512 * 1024 * 1024
    return LIMIT


def _receipt_objects(spec):
    """Only exact collected objects may supply their embedded receipt control."""
    from products.restore import object_relative_path
    objects = spec.get("receiptObjects", [])
    if type(objects) is not list or len(objects) > len(spec["completedPhases"]):
        raise ValueError("Collected receipt objects exceed their selected scope")
    selected = {row["receiptPath"]: row for row in spec["completedPhases"]}
    result = {}
    for row in objects:
        if type(row) is not dict:
            raise ValueError("Collected receipt object must be a record")
        has_hint, hint = "receipt" in row, row.get("receipt")
        row = {key: value for key, value in row.items() if key != "receipt"}
        validate_file_record(row, "Collected receipt object", with_kind=False)
        path = row["relativePath"] + "/phase-receipt.json"
        phase = selected.get(path)
        # Same hashed-body bound as original consumption; receipt JSON stays small.
        limit = _object_limit(_identity(phase)) if phase is not None else LIMIT
        if (path in result or phase is None or not 0 < row["bytes"] <= limit
                or row["sha256"] != phase["objectSha256"]
                or row["relativePath"] != spec["stateRoot"] + "/original-objects/"
                    + object_relative_path(phase["buildKey"], phase["receiptSha256"])):
            raise ValueError("Collected receipt object differs from its exact selected phase")
        if has_hint:
            raw = canonical_json_bytes(validate_phase_receipt(hint))
            if len(raw) > LIMIT or sha256_bytes(raw) != phase["receiptSha256"]:
                raise ValueError("Collected receipt hint differs from its pinned original")
        result[path] = (row, phase)
    return result


def validate_controls(spec, controls, base):
    """Bind every new SDK receipt to the exact successful state and native base."""
    selected = _records(spec["completedPhases"], "Incremental completed SDK phases")
    if (not selected or any(instance not in PHASE_INSTANCE_IDS or instance.product != "sdk"
                            for instance in selected)):
        raise ValueError("Incremental completion requires registered SDK phases")
    rows = spec["controls"]
    if (type(rows) is not list or not 3 <= len(rows) <= 128
            or type(controls) is not dict
            or len({row["relativePath"] for row in rows}) != len(rows)
            or set(controls) != {row["relativePath"] for row in rows}):
        raise ValueError("Incremental completion changes its fixed controls")
    for row in rows:
        validate_file_record(row, "Incremental SDK control", with_kind=False)
        value = controls[row["relativePath"]]
        if collected_validation(spec) and row["relativePath"] == SOURCE_PLAN:
            if type(value) is not str or value != spec["sourcePlan"]:
                raise ValueError("Collector source plan changes its exact original bytes")
            raw = value.encode("utf-8")
        else:
            raw = canonical_json_bytes(value)
        if len(raw) > LIMIT or len(raw) != row["bytes"] or sha256_bytes(raw) != row["sha256"]:
            raise ValueError("Incremental SDK control differs from its approved original")
    prefix = require_relative_path(spec["stateRoot"], "Incremental SDK state root") + "/"
    producer = validate_producer(spec["source"]["producer"])
    request = controls[prefix + "reuse-wave-request.json"]
    result = controls[prefix + "reuse-wave-result.json"]
    if SUBSET_FAILURES in controls:
        _successful_subset_controls(spec["source"], controls)
    if collected_validation(spec):
        from product_reuse import _same_run_state_consumer
        _same_run_state_consumer({"producer": producer}, controls[prefix + "producer.json"])
    elif controls[prefix + "producer.json"] != producer:
        raise ValueError("Incremental SDK completion changes its original consumer or policy")
    if (request["repositoryRevision"] != producer["commit"]
            or any(request[field] != base["request"][field]
                   for field in ("repository", "pullRequest", "versions", "catalogs"))
            or request.get("sdkRuntimeSource") is not None):
        raise ValueError("Incremental SDK completion changes its original consumer or policy")
    phases = _records(result["phases"], "Incremental SDK result")
    available = _records(request["availableObjects"], "Incremental SDK available objects")
    frozen = _records(base["expectedResult"]["phases"], "Native completed predecessors")
    if set(selected) & set(frozen):
        raise ValueError("Incremental SDK completion replaces an existing native phase")
    context = source_predecessors(spec)
    if source_predecessor_context(spec) and set(context) & set(selected):
        raise ValueError("Planned SDK source context overlaps selected native claims")
    expected = {**(context if source_predecessor_context(spec) else frozen), **selected}
    if (set(available) != set(expected)
            or {instance for instance, row in phases.items() if row["state"] in {"retained", "reused"}}
            != set(expected) or result["matrices"]["contract"] or result["matrices"]["runtime"]):
        raise ValueError("Incremental SDK completion changes its successful original scope")
    authorities = _records(request["phaseAuthorities"], "Incremental SDK authorities")
    original_authorities = _records(base["request"]["phaseAuthorities"], "Native predecessor authorities")
    for instance, expected_phase in expected.items():
        if any(phases[instance].get(field) != expected_phase[field]
               or available[instance].get(field) != expected_phase[field] for field in OBJECT):
            raise ValueError("Incremental SDK completion changes an admitted original")
        if (instance in frozen and (not source_predecessor_context(spec)
                or all(context.get(instance, {}).get(field) == frozen[instance][field] for field in OBJECT))
                and authorities.get(instance) != original_authorities[instance]):
            raise ValueError("Incremental SDK completion changes a native predecessor authority")
    if source_predecessor_context(spec):
        from products.reuse import _dependency_closure
        if not set(_dependency_closure(tuple(selected))) <= set(expected):
            raise ValueError("Planned SDK source context lacks a selected dependency closure")
        if any(instance not in authorities for instance in expected):
            raise ValueError("Planned SDK source context lacks its phase authorities")
    receipts = []
    receipt_prefixes = (prefix, "product-resume-state/") if collected_validation(spec) else (prefix,)
    for instance, phase in selected.items():
        require_exact_keys(phase, set(IDENTITY + OBJECT) | {"receiptPath"}, "Incremental SDK phase")
        path = require_relative_path(phase["receiptPath"], "Incremental SDK receipt path")
        receipt = validate_phase_receipt(controls[path])
        if (not path.startswith(receipt_prefixes) or _identity(receipt) != instance
                or receipt["buildKey"] != phase["buildKey"]
                or sha256_bytes(canonical_json_bytes(receipt)) != phase["receiptSha256"]
                or any(receipt["producer"][field] != producer[field]
                       for field in ("repository", "event", "pullRequest"))
                or (receipt["producer"]["runId"], receipt["producer"]["runAttempt"])
                > (producer["runId"], producer["runAttempt"])):
            raise ValueError("Incremental SDK receipt differs from its admitted original")
        receipts.append(receipt)
    return request, [phases[instance] for instance in sorted(selected)], receipts


def validate_current(request, phases, receipts, *, root, revision, original_revision):
    """Reuse completion only for identical current owning inputs and authorities."""
    import product_reuse
    from products.inventory import tree_entries
    from products.selection import phase_inventory_paths
    from reuse_qualification import QualificationIncompatible, _changed_inventory_paths
    before, after = (dict(tree_entries(Path(root), commit)) for commit in (original_revision, revision))
    changed = _changed_inventory_paths(before, after)
    expected = _records(request["phaseAuthorities"], "Incremental SDK authorities")
    by_id = {_identity(receipt): receipt for receipt in receipts}
    for phase in phases:
        instance = _identity(phase)
        if phase_inventory_paths(changed, instance):
            raise QualificationIncompatible("Incremental SDK owning inputs changed")
        authorities, unavailable = product_reuse._authorities(root, revision, (instance,))
        if unavailable or authorities != [expected[instance]]:
            raise QualificationIncompatible("Incremental SDK current authority changed")
        if any(by_id[instance]["inputs"][field] != expected[instance][field]
               for field in ("toolchainProfileDigest", "flagsDigest", "outputSchemaVersion")):
            raise ValueError("Incremental SDK receipt changes its admitted phase authority")


def observe_original(original, receipt, token, *, native_locator=None, _fresh_observation=None):
    """Fresh original gates; native_locator requires an authenticated native subject."""
    import product_reuse as products
    receipt = validate_phase_receipt(receipt)
    producer = validate_producer(receipt["producer"])
    if (producer["repository"] != "codex-agent-labs/codex-agent" or producer["event"] != "pull_request"
            or producer["pullRequest"] not in OWNER_PULL_REQUESTS or producer["workflowPath"] != ".github/workflows/ci.yml"):
        raise ValueError("Incremental original changes its approved repository or PR scope")
    instance = _identity(receipt)
    if instance.product != "sdk" or instance not in PHASE_INSTANCE_IDS:
        raise ValueError("Incremental original must be a registered SDK phase")
    base_job = f"product-validation / sdk-{instance.component}-{instance.phase}-{instance.target}"
    workflow = {"trusted_workflow_sha": original["workflowSha"]}
    child = next((row for row in CHECKPOINT_ROUTES.values()
                  if row.child and instance in SDK_FAMILY_INSTANCES[row.family]), None)
    if child is not None:
        from sdk_campaign_original_locator import fresh_sdk_worker_route
        base_job, _ = fresh_sdk_worker_route(instance, receipt)
        workflow = {"trusted_workflows_by_phase": {"original": {
            "path": child.workflow_path, "sha": original["workflowSha"]}}}
    if native_locator is not None and (type(native_locator) is not dict
            or type(native_locator.get("job")) is not dict or native_locator["job"].get("id") != original["jobId"]):
        raise ValueError("Native original locator changes its independently pinned job")
    observed = products._observe_ci_producer_jobs({"original": producer},
        jobs_by_phase={"original": base_job}, build_keys_by_phase={"original": receipt["buildKey"]},
        token=token, **workflow,
        **({"_fresh_observation": _fresh_observation} if _fresh_observation is not None else {}),
        **({"native_job_ids_by_phase": {"original": original["jobId"]}} if native_locator is not None else {}))
    matches = products._matching_ci_jobs(observed[0]["jobs"], base_job, expected_build_key=receipt["buildKey"])
    if len(matches) != 1 or matches[0].get("id") != original["jobId"]:
        raise ValueError("Incremental SDK original job is missing or ambiguous")
    name = (products._worker_artifact_prefix("sdk", instance) +
            f"{receipt['buildKey'][7:]}-{producer['tree']}-attempt-{producer['runAttempt']}")
    from sdk_apple_upload_locator import archived_apple_upload
    artifact = archived_apple_upload(original, receipt, native_locator, name, observed[0]["run"].get("head_sha"))
    if artifact is None:
        artifact = products._contract_ci_upload_metadata(original["artifactId"], original["artifactSha256"],
            name, producer, observed[0]["run"], token,
            **({"upload_limit": products._IOS_PACKAGE_UPLOAD_LIMIT} if instance in products._LARGE_SDK_UPLOADS else {}))
    products._require_artifact_job_window(observed[0], matches[0]["name"], artifact)
    locator = products._runtime_original_locator(
        artifact, original["workflowSha"], instance, matches[0])
    if native_locator is not None and locator != native_locator:
        raise ValueError("Fresh original differs from its authenticated native locator")
    return artifact, observed, locator


def observe_source(source, token, *, contract=False, native_locator=None, _fresh_observation=None):
    """Issuers select fully; native consumers bind the complete authenticated locator."""
    import product_reuse as products
    import reuse_qualification as native
    producer = validate_producer(source["producer"])
    if (producer["repository"] != native.REPOSITORY or producer["event"] != "pull_request"
            or producer["pullRequest"] not in OWNER_PULL_REQUESTS or producer["workflowPath"] != ".github/workflows/ci.yml"):
        raise ValueError("Incremental source changes its approved producer scope")
    if contract:
        job, prefix = ("product-validation / contract-validation / contract-attestation",
                       "codex-agent-contract-release-controls-")
    else:
        job = source.get("jobName")
        if type(job) is not str or job not in _SOURCE_UPLOADS:
            raise ValueError("Incremental source requires a fixed native state producer")
        prefix = _SOURCE_UPLOADS[job]
    if native_locator is not None and (type(native_locator) is not dict
            or type(native_locator.get("job")) is not dict or native_locator["job"].get("id") != source["jobId"]):
        raise ValueError("Native source locator changes its independently pinned job")
    route = CHECKPOINT_ROUTES.get(job)
    child = route.workflow_path if route is not None and route.child else None
    workflow = ({"trusted_workflows_by_phase": {"source": {
        "path": child, "sha": source["workflowSha"]}}}
        if child is not None else {"trusted_workflow_sha": source["workflowSha"]})
    observed = products._observe_ci_producer_jobs({"source": producer}, jobs_by_phase={"source": job},
        token=token, **workflow,
        **({"_fresh_observation": _fresh_observation} if _fresh_observation is not None else {}),
        **({"native_job_ids_by_phase": {"source": source["jobId"]}} if native_locator is not None else {}))
    selected = products._matching_ci_jobs(observed[0]["jobs"], job)
    if len(selected) != 1 or selected[0]["id"] != source["jobId"]:
        raise ValueError("Incremental source differs from its approved successful job")
    suffix = f"-attempt-{producer['runAttempt']}" if job in _COLLECTED_WAVES else ""
    artifact = products._contract_ci_upload_metadata(source["artifactId"], source["artifactSha256"],
        prefix + producer["tree"] + suffix, producer, observed[0]["run"], token)
    if artifact["size_in_bytes"] != source["artifactBytes"]:
        raise ValueError("Incremental source size changed")
    products._require_artifact_job_window(observed[0], job, artifact)
    locator = products._runtime_original_locator(artifact, source["workflowSha"],
        PhaseInstanceId("contract", "contract", "metadata", "common") if contract else
        PhaseInstanceId("sdk", "javascript", "metadata", "node"), selected[0])
    if native_locator is not None and locator != native_locator:
        raise ValueError("Fresh source differs from its authenticated native locator")
    return artifact, observed, locator


def _base(frozen, sdk):
    import reuse_qualification as native
    base = load_canonical_json_bytes(canonical_json_bytes(frozen))
    request, phase, receipt, _ = native._completed_sdk_controls(
        sdk["spec"], sdk["proof"]["controls"], frozen, sdk["original"])
    instance = _identity(receipt)
    for field in ("availableObjects", "phaseAuthorities"):
        base["request"][field].append(_records(request[field], field)[instance])
    base["expectedResult"]["phases"].append(phase)
    return base


def _spec(spec):
    import reuse_qualification as native
    collected = collected_validation(spec)
    context = source_predecessor_context(spec)
    reuse = (collected or context) and "reuseCompletion" in spec
    checkpoint = context and "reuseCheckpoint" in spec
    require_exact_keys(spec, {"schemaVersion", "parent", "parentProofSha256", "source", "stateRoot",
        "controls", "completedPhases", "originals", "contractControls", "contractFiles"}
        | ({"sourcePlan"} if collected else set())
        | ({"receiptObjects"} if collected and "receiptObjects" in spec else set())
        | ({"sourcePredecessors"} if context else set())
        | ({"reuseCompletion", "reuseCompletionProofSha256"} if reuse else set())
        | ({"reuseCheckpoint"} if checkpoint else set()), "Incremental SDK spec")
    if type(spec["schemaVersion"]) is not int or spec["schemaVersion"] not in (2, 3, 4):
        raise ValueError("Unsupported incremental SDK spec")
    if context:
        source_predecessors(spec)
        if not collected and (spec["source"].get("jobName") != "product-validation / plan"
                or spec["stateRoot"] != "product-resume-state"):
            raise ValueError("SDK source context requires an exact successful plan or registered collector role")
    native._native_pin_arguments(spec["parent"])
    native.require_sha256(spec["parentProofSha256"], "Approved native parent subject")
    selected = _records(spec["completedPhases"], "Incremental SDK phases")
    originals = _records(spec["originals"], "Incremental SDK originals")
    if set(selected) != set(originals):
        raise ValueError("Incremental SDK original scope changed")
    for source, contract in ((spec["source"], False), (spec["contractControls"], True)):
        require_exact_keys(source, {"producer", "workflowSha", "jobId", "artifactId", "artifactSha256",
            "artifactBytes"} | (set() if contract else {"jobName", "inventoryCommit"})
            | ({"referenceControlSha256"} if collected and not contract else set()), "Incremental native source")
        validate_producer(source["producer"])
        native._commit(source["workflowSha"])
        native.require_sha256(source["artifactSha256"], "Incremental original upload")
        for field in ("jobId", "artifactId", "artifactBytes"):
            if type(source[field]) is not int or source[field] <= 0:
                raise ValueError("Incremental native source has invalid positive identity")
        bound = (64 * 1024**2 if context and not collected and not contract else
                 16 * 1024**3 if collected and not contract else LIMIT)
        if source["artifactBytes"] > bound:
            raise ValueError("Incremental controls exceed the bounded original upload")
    if (spec["stateRoot"] != ("runtime-state" if collected else "product-resume-state")
            or type(spec["source"]["jobName"]) is not str
            or spec["source"]["jobName"] not in _SOURCE_UPLOADS
            or collected and spec["schemaVersion"] not in (3, 4)):
        raise ValueError("Incremental native source changes its successful resume contract")
    if collected:
        _receipt_objects(spec)
        native.require_sha256(spec["source"]["referenceControlSha256"], "Approved collector reference control")
        if type(spec["sourcePlan"]) is not str:
            raise ValueError("Collector source plan must preserve its original JSON text")
        raw = spec["sourcePlan"].encode("utf-8")
        if len(raw) > LIMIT:
            raise ValueError("Collector source plan exceeds its bounded control size")
        plan, producer = load_json_bytes(raw), spec["source"]["producer"]
        if (type(plan) is not dict or plan.get("remoteBuildAuthorized") is not True
                or any(plan.get(field) != producer[field] for field in ("repository", "event", "pullRequest"))
                or plan.get("validationCommit") != producer["commit"]
                or plan.get("validationTree") != producer["tree"]):
            raise ValueError("Collector source plan differs from its exact authorized producer")
        expected = {"relativePath": SOURCE_PLAN, "bytes": len(raw), "sha256": sha256_bytes(raw)}
        if len(raw) > LIMIT or [row for row in spec["controls"] if row["relativePath"] == SOURCE_PLAN] != [expected]:
            raise ValueError("Collector source plan lacks its exact bounded control pin")
    if reuse:
        native._native_pin_arguments(spec["reuseCompletion"])
        native.require_sha256(spec["reuseCompletionProofSha256"], "Approved earlier native completion subject")
        earlier = spec["reuseCompletion"]
        producer = spec["source"]["producer"]
        if (earlier["runId"], earlier["runAttempt"]) >= (producer["runId"], producer["runAttempt"]):
            raise ValueError("Reused native completion must precede its collected source")
    if checkpoint:
        if reuse or spec["source"]["jobName"] not in {
                "product-validation / sdk-collect-10",
                "product-validation / sdk-android-metadata-result / sdk-collect-18"}:
            raise ValueError("Completed checkpoint requires the distinct final collector recipe")
        selection = require_exact_keys(spec["reuseCheckpoint"], {"ownerPolicySha256", "checkpoint"},
                                       "Completed checkpoint selector")
        require_sha256(selection["ownerPolicySha256"], "Completed checkpoint owner digest")
        output = require_exact_keys(selection["checkpoint"], {"kind", "source", "native", "subjectSha256"},
                                    "Completed checkpoint envelope selector")
        if output["kind"] != "sdk-checkpoint" or output["source"] != spec["source"]:
            raise ValueError("Completed checkpoint changes its exact final collector source")
        native._native_pin_arguments(output["native"])
        require_sha256(output["subjectSha256"], "Completed checkpoint native subject")
    native._commit(spec["source"]["inventoryCommit"])
    for row in originals.values():
        require_exact_keys(row, set(IDENTITY) | {"artifactId", "artifactSha256", "jobId", "workflowSha"},
                           "Incremental original")
        native._commit(row["workflowSha"])
        native.require_sha256(row["artifactSha256"], "Incremental original digest")
        if any(type(row[key]) is not int or row[key] <= 0 for key in ("artifactId", "jobId")):
            raise ValueError("Incremental original identity is invalid")
    return originals


def _inventory_revision(spec, root, *, token=None):
    from products.inventory import run_git
    revision = spec["source"]["inventoryCommit"]
    if token is not None:
        from sdk_handoff import _ensure_pinned_git_commit
        _ensure_pinned_git_commit(root, revision, spec["source"]["producer"]["tree"], token)
    if run_git(root, "rev-parse", revision + "^{tree}").strip() != spec["source"]["producer"]["tree"]:
        raise ValueError("Incremental inventory revision differs from the admitted producer tree")
    return revision


def _contract_files(spec, files, sdk):
    """Bind small signed controls to the unchanged, independently qualified handoff."""
    import reuse_qualification as native
    rows = spec["contractFiles"]
    if (type(files) is not dict or type(rows) is not list or len(rows) != 9
            or len({row["relativePath"] for row in rows}) != 9
            or set(files) != {row["relativePath"] for row in rows}):
        raise ValueError("Incremental Contract control inventory changed")
    qualified = {row["relativePath"]: row for row in native._sdk_input_members(sdk["proof"]["sdkInputs"])}
    for row in rows:
        validate_file_record(row, "Incremental Contract control", with_kind=False)
        raw = files[row["relativePath"]].encode("utf-8")
        if len(raw) != row["bytes"] or len(raw) > LIMIT or sha256_bytes(raw) != row["sha256"]:
            raise ValueError("Incremental Contract control differs from approved original")
        name = row["relativePath"].removeprefix("contract-input/")
        if name == "contract-manifest.json":
            continue  # Its original signature and frozen semantic projections are checked on use.
        matches = [value for path, value in qualified.items() if path.endswith("/" + name)
                   and any(path.startswith("sdk-inputs/inputs/" + prefix + "/") for prefix in
                           ("contractAttestation", "contractAttestationSignature", "contractPublicKey"))]
        if len(matches) != 1 or any(matches[0][field] != row[field] for field in ("bytes", "sha256")):
            raise ValueError("Incremental Contract control differs from native predecessor evidence")
    return files


def validate_extension(spec, proof, arguments, *, root, revision, frozen, token, consumer_revision=None,
                       _checkpoint=None, requalification_baseline=None):
    """The caller has authenticated this exact new native subject first."""
    import reuse_qualification as native
    originals = _spec(spec)
    if _checkpoint is not None:
        if type(_checkpoint) not in (_CheckpointConsumer, _HistoricalCheckpointConsumer, _HistoricalCheckpointIssuer, _CompletedCheckpointIssuer):
            raise ValueError("Checkpoint semantics require a private authenticated consumer witness")
        _checkpoint.match(spec, proof, arguments, consumer_revision, token)
    if source_predecessor_context(spec):
        if consumer_revision is None:
            raise ValueError("Planned SDK completion requires an explicit current consumer revision")
        native._commit(consumer_revision)
    if requalification_baseline is not None:
        # Only the outer native consumer supplies this explicit policy baseline;
        # it must restrict the admitted originals to current inputs before return.
        # The checkpoint witness still matches the actual consumer revision.
        if native._commit(requalification_baseline) != revision:
            raise ValueError("SDK requalification baseline differs from native admission revision")
    require_exact_keys(proof, {"schemaVersion", "kind", "issuerCommit", "specSha256", "parentProof",
        "controls", "source", "originals", "members", "contractSource", "contractFiles"},
        "Incremental native completion")
    if (type(proof["schemaVersion"]) is not int or proof["schemaVersion"] != spec["schemaVersion"]
            or proof["kind"] != "completed-sdk-reuse" or proof["issuerCommit"] != arguments["signer_commit"]
            or proof["specSha256"] != sha256_bytes(canonical_json_bytes(spec))
            or sha256_bytes(canonical_json_bytes(proof["parentProof"])) != spec["parentProofSha256"]
            or proof["parentProof"].get("schemaVersion") != 1):
        raise ValueError("Incremental completion changes its approved native issuer or parent")
    # Body inheritance authenticates the old subject at its own pinned product
    # baseline, which may predate its signer. Explicit consumer revisions still
    # pass the unchanged current-input gate below.
    if revision is None:
        revision = _inventory_revision(spec, root, token=token)
    # The new native issuer authenticated this exact old native subject before
    # signing it. Its immutable SHA is independently pinned in the issuer Git spec.
    sdk = native._validate_completed_sdk(proof["parentProof"], native._native_pin_arguments(spec["parent"]),
        root=root, revision=revision, frozen=frozen, token=token)
    request, phases, receipts = validate_controls(spec, proof["controls"], _base(frozen, sdk))
    import product_reuse as products
    from products.restore import bounded_verify
    _contract_files(spec, proof["contractFiles"], sdk)
    if type(proof["originals"]) is not list or len(proof["originals"]) != len(receipts):
        raise ValueError("Incremental SDK native original scope changed")
    with products._ci_observation_batch(
            tuple(str(os.environ.get(name)) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))):
        products._prime_runtime_artifact_metadata([
            {"receipt": receipt, "artifactId": originals[_identity(receipt)]["artifactId"]}
            for receipt in receipts if _checkpoint is None or receipt["producer"] != spec["source"]["producer"]], token)
        source, contract, *expected_locators = bounded_verify(lambda observe: observe()[2], (
            (lambda: observe_source(spec["source"], token, native_locator=proof["source"]))
            if _checkpoint is None else _checkpoint.source,
            lambda: observe_source(spec["contractControls"], token, contract=True, native_locator=proof["contractSource"]),
            *(lambda receipt=receipt, locator=locator: (
                observe_original(originals[_identity(receipt)], receipt, token, native_locator=locator)
                if _checkpoint is None else _checkpoint.original(originals[_identity(receipt)], receipt, locator, token))
              for receipt, locator in zip(receipts, proof["originals"]))))
    if source != proof["source"]:
        raise ValueError("Incremental completed source changed")
    if contract != proof["contractSource"]:
        raise ValueError("Incremental Contract source changed")
    if expected_locators != proof["originals"]:
        raise ValueError("Incremental SDK original native observations changed")
    # A fresh runner may lack the original PR merge even with full branch history.
    # Acquire only the exact native-pinned tree after its live source checks pass.
    # A same-run checkpoint proves newly elected products on the consumer
    # tree. The frozen parent above still uses its own approved baseline.
    # Historical extensions keep their baseline and subsequent restriction.
    target = consumer_revision if source_predecessor_context(spec) else revision
    if requalification_baseline is not None and type(_checkpoint) is not _CheckpointConsumer:
        target = requalification_baseline
    validate_current(request, phases, receipts, root=root, revision=target,
                     original_revision=_inventory_revision(spec, root, token=token))
    available = _records(request["availableObjects"], "Incremental original objects")
    if type(proof["members"]) is not list or len(proof["members"]) != len(phases):
        raise ValueError("Incremental SDK object members changed")
    embedded_objects = {_identity(phase): row for row, phase in _receipt_objects(spec).values()}
    for phase, member in zip(phases, proof["members"]):
        validate_file_record(member, "Incremental SDK object", with_kind=False)
        expected = spec["stateRoot"] + "/" + available[_identity(phase)]["objectPath"]
        limit = LIMIT
        if original_worker_member(spec):
            from products.restore import object_relative_path
            expected = "shard/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
            limit = _object_limit(_identity(phase))
        if (member["relativePath"] != expected or member["sha256"] != phase["objectSha256"]
                or not 0 < member["bytes"] <= limit):
            raise ValueError("Incremental SDK consumed object changed")
        embedded = embedded_objects.get(_identity(phase))
        if embedded is not None and member["bytes"] != embedded["bytes"]:
            raise ValueError("Incremental original size differs from its collected declaration")
    if _checkpoint is not None:
        _checkpoint.match(spec, proof, arguments, consumer_revision, token)
    sdk["extension"] = {"spec": spec, "proof": proof}
    return sdk


def _qualified_members(spec, prior, phases, receipts, *, root=None, _checkpoint=None):
    """Join only after _fetch_completed_sdk freshly authenticates the native subject.

    The new issuer reuses exact byte qualification; current source admission,
    owning inputs, receipts and fresh original locators remain mandatory.
    """
    extension = prior.get("extension")
    if extension is None:
        raise ValueError("Object reuse requires an earlier incremental native completion")
    old, proof = extension["spec"], extension["proof"]
    if _checkpoint is not None:
        if type(_checkpoint) not in (_CheckpointConsumer, _HistoricalCheckpointIssuer, _CompletedCheckpointIssuer):
            raise ValueError("Checkpoint inheritance requires a private authenticated predecessor")
        _checkpoint.inherit(spec, prior)
    if (old["schemaVersion"] not in (3, 4) or old["parent"] != spec["parent"]
            or sha256_bytes(canonical_json_bytes(prior["proof"])) != spec["parentProofSha256"]
            or _checkpoint is None and sha256_bytes(canonical_json_bytes(proof)) != spec["reuseCompletionProofSha256"]):
        raise ValueError("Reused native completion differs from its pinned subject or parent")
    selected = _records(phases, "Current admitted SDK phases")
    earlier = _records(old["completedPhases"], "Previously native-qualified SDK phases")
    current_receipts = {_identity(receipt): canonical_json_bytes(receipt) for receipt in receipts}
    omitted = set(earlier) - set(selected)
    if omitted:
        if root is None:
            raise ValueError("Reused native completion drops a previously admitted SDK phase")
        from products.inventory import tree_entries
        from products.selection import phase_inventory_paths
        from reuse_qualification import _changed_inventory_paths
        before, after = (dict(tree_entries(root, _inventory_revision(subject, root)))
                         for subject in (old, spec))
        changed = _changed_inventory_paths(before, after)
        from products.reuse import _dependency_closure
        if any(not any(phase_inventory_paths(changed, dependency) for dependency in
                       (_dependency_closure((instance,)) if source_predecessor_context(spec) else (instance,)))
               for instance in omitted):
            raise ValueError("Reused native completion drops an unchanged SDK phase")
    qualified = {}
    for instance, member, locator in zip(sorted(earlier), proof["members"], proof["originals"], strict=True):
        phase = earlier[instance]
        if instance in omitted:
            # Its old proof/receipt remains immutable in reuseCompletion. Changed
            # inputs invalidate this key; no replacement receives body authority.
            continue
        if phase['buildKey'] != selected[instance]['buildKey']:
            # A changed key inherits no qualification: the issuer below verifies
            # its new successful original and complete object independently.
            continue
        if (any(phase[field] != selected[instance][field] for field in OBJECT)
                or canonical_json_bytes(proof["controls"][phase["receiptPath"]]) != current_receipts[instance]):
            raise ValueError("Reused native completion changes an original SDK object or receipt")
        qualified[instance] = member, locator
    return qualified


def _inherited_receipt_objects(spec, prior, *, _checkpoint=None):
    """Read exact descriptors from the pinned prior subject, not current inventory."""
    extension = prior.get("extension")
    if extension is None:
        raise ValueError("Receipt inheritance requires an earlier incremental completion")
    old, proof = extension["spec"], extension["proof"]
    if _checkpoint is not None:
        if type(_checkpoint) not in (_CheckpointConsumer, _HistoricalCheckpointIssuer, _CompletedCheckpointIssuer):
            raise ValueError("Receipt inheritance requires an authenticated checkpoint")
        _checkpoint.inherit(spec, prior)
    if (old["schemaVersion"] not in (3, 4) or old["parent"] != spec["parent"]
            or sha256_bytes(canonical_json_bytes(prior["proof"])) != spec["parentProofSha256"]
            or _checkpoint is None and sha256_bytes(canonical_json_bytes(proof)) != spec["reuseCompletionProofSha256"]):
        raise ValueError("Inherited receipt changes its pinned native subject or parent")
    earlier = _records(old["completedPhases"], "Prior receipt phases")
    objects = _receipt_objects(old)
    result = {}
    from products.restore import object_relative_path
    for instance, member in zip(sorted(earlier), proof["members"], strict=True):
        phase = earlier[instance]
        path = phase["receiptPath"]
        if path not in objects:
            continue
        row, _ = objects[path]
        receipt = validate_phase_receipt(proof["controls"][path])
        validate_file_record(member, "Native inherited object", with_kind=False)
        if (member["relativePath"] != "shard/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
                or any(member[field] != row[field] for field in ("bytes", "sha256"))
                or _identity(receipt) != instance or receipt["buildKey"] != phase["buildKey"]
                or sha256_bytes(canonical_json_bytes(receipt)) != phase["receiptSha256"]):
            raise ValueError("Inherited receipt differs from its native collected declaration")
        result[path] = {**row, "receipt": receipt}
    return result


def _observe_incremental_originals(originals, receipts, qualified, token, *, _checkpoint=None):
    """Fresh bounded provenance; only authenticated inherited objects pin jobs."""
    import product_reuse as products
    from products.restore import bounded_verify

    def observe(receipt):
        instance = _identity(receipt)
        fresh = _checkpoint is not None and receipt["producer"] == _checkpoint.producer
        if instance in qualified and _checkpoint is not None and _checkpoint.previous is not None:
            return _checkpoint.previous.original(originals[instance], receipt, qualified[instance][1], token)
        result = observe_original(originals[instance], receipt, token,
            **({"_fresh_observation": _checkpoint.observation}
               if fresh else {}),
            **({"native_locator": qualified[instance][1]} if instance in qualified and not fresh else {}))
        return result

    batch = ({"current_attempt": tuple(str(_checkpoint.producer[key]) for key in ("runId", "runAttempt")),
              "share_nested": True} if _checkpoint is not None else {})
    with products._ci_observation_batch(**batch):
        products._prime_runtime_artifact_metadata([
            {"receipt": receipt, "artifactId": originals[_identity(receipt)]["artifactId"]}
            for receipt in receipts if _checkpoint is None
            or _checkpoint.previous is None and _identity(receipt) in qualified], token)
        return bounded_verify(observe, receipts)


_CHECKPOINT_INPUTS = object()


class _CheckpointIssueInputs:
    """Authenticated in this issuer invocation, never decoded from retained JSON."""
    __slots__ = ("spec_sha", "revision", "controls", "controls_sha", "source", "parent_frozen",
                 "sdk", "prior", "observation", "producer", "token", "authority_sha", "previous")

    def __init__(self, spec, revision, controls, source, parent_frozen, sdk, prior, observation, token, seal,
                 previous=None):
        if seal is not _CHECKPOINT_INPUTS:
            raise ValueError("Checkpoint issuance requires authenticated private inputs")
        self.spec_sha, self.revision = sha256_bytes(canonical_json_bytes(spec)), revision
        self.controls, self.controls_sha = controls, sha256_bytes(canonical_json_bytes(controls))
        self.source, self.parent_frozen, self.sdk, self.prior = source, parent_frozen, sdk, prior
        self.observation, self.producer, self.token = observation, spec["source"]["producer"], token
        self.previous = previous
        self.authority_sha = sha256_bytes(canonical_json_bytes([source, parent_frozen, sdk, prior]))

    def check(self, spec, revision, token):
        import product_reuse as products
        if (revision != self.revision or sha256_bytes(canonical_json_bytes(spec)) != self.spec_sha
                or sha256_bytes(canonical_json_bytes(self.controls)) != self.controls_sha
                or sha256_bytes(canonical_json_bytes([self.source, self.parent_frozen, self.sdk, self.prior]))
                   != self.authority_sha):
            raise ValueError("Checkpoint issuer controls changed during use")
        products._fresh_ci_observation_values(self.observation, self.producer, token)
        if self.previous is not None:
            self.previous.check(token=token)
            self.previous.inherit(spec, self.prior)


def _checkpoint_historical_publisher(run, source, path, history):
    """Protected owner history selects an original publisher, never a result pin."""
    import product_reuse as products
    import reuse_qualification as native
    history = validate_checkpoint_history(history)
    if history["currentOwner"]["collectorWorkflowSha"] != source["workflowSha"]:
        raise ValueError("Original publisher history changes its current protected collector")
    selected = set()
    for row in history["historicalPolicies"]:
        owner = row["policy"]
        paths = {CHECKPOINT_ROUTES[job].workflow_path if job in CHECKPOINT_ROUTES else
                 ".github/workflows/product-validation.yml" for job in owner["collectors"]}
        if path not in paths:
            continue
        sha = owner["collectorWorkflowSha"]
        try:
            for workflow in {".github/workflows/product-validation.yml", path}:
                products._require_ci_workflow_reference(run, f"{native.REPOSITORY}/{workflow}@{sha}", sha)
        except ValueError:
            continue
        selected.add(sha)
    if len(selected) != 1:
        raise ValueError("Original SDK publisher is missing or ambiguous in protected owner history")
    return selected.pop()


def _carried_job(live, producer, name, path, workflow_sha, token, *, key=None, observation=None):
    """Follow an earlier job only through the live role's authenticated success."""
    import product_reuse as products
    from sdk_apple_upload_locator import resolve_job_origin
    current, = products._observe_ci_producer_jobs({"carried": live},
        jobs_by_phase={"carried": name}, token=token, _fresh_observation=observation,
        trusted_workflows_by_phase={"carried": {"path": path, "sha": workflow_sha}},
        **({"build_keys_by_phase": {"carried": key}} if key else {}))
    origin, observed = resolve_job_origin(live, current, job=name, trusted_workflow_sha=workflow_sha,
        token=token, expected_build_key=key, workflow_path=path)
    if origin != producer:
        raise ValueError("Checkpoint source differs from latest successful execution")
    return observed


def _checkpoint_originals(controls, prior, base, source, observation, token, *, _history=None):
    """Keep qualified pins; resolve new originals at their own reviewed source."""
    import product_reuse as products
    from sdk_campaign_original_locator import fresh_sdk_worker_route, retained_core_origin
    from products.inventory import require_integer
    available = _records(controls["runtime-state/reuse-wave-request.json"]["availableObjects"], "Checkpoint available")
    inherited = _records(base["expectedResult"]["phases"], "Checkpoint native base")
    selected = {instance: row for instance, row in available.items()
                if instance.product == "sdk" and instance not in inherited}
    old = prior["extension"]
    phases = _records(old["spec"]["completedPhases"], "Checkpoint previous phases")
    originals = _records(old["spec"]["originals"], "Checkpoint previous originals")
    result, pending = {}, []
    for instance, phase in sorted(selected.items()):
        receipts = [row for row in controls.values() if type(row) is dict and _identity(row) == instance
                    and sha256_bytes(canonical_json_bytes(row)) == phase["receiptSha256"]]
        if not receipts:
            raise ValueError("Checkpoint phase lacks its exact authenticated receipt")
        receipt = validate_phase_receipt(receipts[0])
        previous = phases.get(instance)
        if previous is not None and previous["buildKey"] == phase["buildKey"]:
            if (any(previous[field] != phase[field] for field in OBJECT)
                    or old["proof"]["controls"][previous["receiptPath"]] != receipt):
                raise ValueError("Checkpoint changes a native-qualified original tuple")
            result[instance] = originals[instance]
        else:
            producer, current = receipt["producer"], source["producer"]
            if (any(producer[key] != current[key] for key in ("repository", "workflowPath", "event", "pullRequest"))
                    or producer["runId"] > current["runId"]):
                raise ValueError("New checkpoint original changes its source scope or chronology")
            if producer["runId"] == current["runId"]:
                products._same_run_state_consumer({"producer": current}, producer)
            pending.append((instance, phase, receipt))
    artifacts_by_run = {}
    for instance, phase, receipt in pending:
        producer = receipt["producer"]
        current = producer == source["producer"]
        job, name = fresh_sdk_worker_route(instance, receipt)
        child = next((row for row in CHECKPOINT_ROUTES.values()
                      if row.child and instance in SDK_FAMILY_INSTANCES[row.family]), None)
        path = child.workflow_path if child is not None else ".github/workflows/product-validation.yml"
        retained = None
        same_run = producer["runId"] == source["producer"]["runId"]
        if not same_run:
            if instance.component == "sdk-ios" and instance.phase == "validation":
                from sdk_apple_upload_locator import retained_validation_origin
                retained = retained_validation_origin(instance.target, phase["buildKey"], source["producer"])
            else:
                retained = retained_core_origin(instance.phase, phase["buildKey"], source["producer"],
                    target=instance.target, component=instance.component)
            if retained is not None and retained["producer"] != producer:
                retained = None  # A same-key locator for another producer cannot replace this receipt.
        if retained is not None:
            if (any(retained[key] != phase[field] for key, field in (
                    ("receipt_sha256", "receiptSha256"), ("object_sha256", "objectSha256")) if key in retained)
                    or (retained.get("workflow_path", path), retained.get("job_name", job)) != (path, job)):
                raise ValueError("Checkpoint retained original changes its reviewed tuple or registered route")
            workflow_sha = retained["workflow_sha"]
        else:
            if same_run:
                workflow_sha = source["workflowSha"]
            else:
                original_run = products._original_ci_run(producer, token)
                workflow_sha = products._runtime_prior_workflow_sha(original_run, source["workflowSha"])
                if workflow_sha is None and _history is not None:
                    workflow_sha = _checkpoint_historical_publisher(original_run, source, path, _history)
        if workflow_sha is None:
            raise ValueError("New checkpoint original lacks its reviewed original workflow")
        if same_run and not current:
            observed = _carried_job(source["producer"], producer, job, path, workflow_sha, token,
                                    key=receipt["buildKey"], observation=observation)
        else:
            observed = products._observe_ci_producer_jobs({"original": receipt["producer"]},
                jobs_by_phase={"original": job}, build_keys_by_phase={"original": receipt["buildKey"]},
                trusted_workflows_by_phase={"original": {"path": path, "sha": workflow_sha}},
                token=token, **({"_fresh_observation": observation} if current else {}))[0]
        jobs = products._matching_ci_jobs(observed["jobs"], job, expected_build_key=receipt["buildKey"])
        if retained is not None:
            if jobs[0]["id"] != retained["job_id"]:
                raise ValueError("Checkpoint retained original changes its reviewed successful job")
            result[instance] = {**{key: phase[key] for key in IDENTITY},
                "artifactId": require_integer(retained["artifact_id"], "Reviewed original upload", 1),
                "artifactSha256": require_sha256(retained["artifact_sha256"], "Reviewed original upload digest"),
                "jobId": jobs[0]["id"], "workflowSha": workflow_sha}
            continue  # observe_original still checks this exact upload before any new object is opened.
        run = producer["repository"], producer["runId"]
        if run not in artifacts_by_run:
            artifacts_by_run[run] = products.paginated_items(
                f"https://api.github.com/repos/{run[0]}/actions/runs/{run[1]}/artifacts", "artifacts", token)
        matches = [row for row in artifacts_by_run[run] if type(row) is dict and row.get("name") == name
                   and row.get("expired") is False]
        if len(matches) != 1:
            raise ValueError("Checkpoint original upload is missing or ambiguous")
        record = matches[0]
        identity = require_integer(record.get("id"), "Checkpoint original upload", 1)
        digest = require_sha256(record.get("digest"), "Checkpoint original upload digest")
        # Discovery selects untrusted pins. observe_original performs the one full
        # upload/name/run/size/window check before issue_extension opens any body.
        result[instance] = {**{key: phase[key] for key in IDENTITY}, "artifactId": identity,
            "artifactSha256": digest, "jobId": jobs[0]["id"], "workflowSha": workflow_sha}
    return [result[instance] for instance in sorted(result)]


def issue_checkpoint(policy, source, control_selector, work, *, root, revision, frozen, token, previous=None,
                     history=None, current_policy=None, _previous_archive_bytes=None, issuer_attempt=None):
    """Prepare one flat completion envelope for the existing protected signer.

    This core operation does not sign, upload or provision its caller-owned policy.
    It authenticates the whole small controls and one bootstrap native proof, then
    uses the existing issuer to fully verify only previously unqualified objects.
    """
    import time
    from contextlib import ExitStack
    import product_reuse as products
    import reuse_qualification as native
    from products.inventory import read_regular_file_bytes, write_canonical_json
    from sdk_handoff import _ensure_observed_sdk_commit
    started = time.perf_counter()
    policy, source, control_selector = (load_canonical_json_bytes(canonical_json_bytes(value))
                                        for value in (policy, source, control_selector))
    previous = (load_canonical_json_bytes(canonical_json_bytes(previous)) if previous is not None else
        {"kind": "existing-sdk-completion", "native": policy["bootstrap"],
         "subjectSha256": policy["bootstrapProofSha256"]})
    historical = previous if "ownerPolicySha256" in previous else None
    if history is not None or historical is not None:
        history = validate_checkpoint_history(history)
        native.validate_completed_reuse_policy(current_policy)
        if (history["currentOwner"] != policy
                or history["consumerCommit"] != current_policy["consumerCommit"]
                or policy["bootstrap"] != current_policy.get("sdkCompletion")):
            raise ValueError("Historical issuance requires its independent current owner and consumer policy")
    if historical is not None:
        previous = require_exact_keys(historical, {"ownerPolicySha256", "checkpoint"},
                                      "Historical issuer selector")["checkpoint"]
    else:
        checkpoint_selection(policy, previous)
    identity = checkpoint_archive_identity(policy, source, signer_commit=revision,
        source_commit=source["producer"]["commit"], run_id=source["producer"]["runId"],
        run_attempt=source["producer"]["runAttempt"] if issuer_attempt is None else issuer_attempt)
    work = Path(work).resolve()
    work.mkdir(exist_ok=False)
    with ExitStack() as lifetime, products._fresh_ci_observation(source["producer"], token) as observation, products._ci_observation_batch(
            tuple(str(source["producer"][key]) for key in ("runId", "runAttempt")), share_nested=True):
        if identity["producer"] != source["producer"]:
            path = identity["collectorWorkflow"].split("@")[0].removeprefix(native.REPOSITORY + "/")
            original = _carried_job(identity["producer"], source["producer"], source["jobName"],
                                    path, source["workflowSha"], token)
            collector, = products._matching_ci_jobs(original["jobs"], source["jobName"])
            if collector["id"] != source["jobId"]:
                raise ValueError("Retried checkpoint does not name the true collector")
        collected = fetch_collector_controls(source, control_selector, work / "controls",
            producer=source["producer"], job_name=source["jobName"], workflow_sha=policy["collectorWorkflowSha"],
            token=token, _fresh_observation=observation)
        subset_report = {}
        if SUBSET_FAILURES in collected["controls"]:
            failure = _successful_subset_controls(source, collected["controls"])
            subset_report = {"successfulSubset": True, "originalWaveFailed": True,
                             "failedPhasesPreserved": len(failure["failedPhases"])}
        _ensure_observed_sdk_commit(root, source["producer"], token)
        plan_path = work / "source-plan.json"
        plan_path.write_bytes(collected["controls"][SOURCE_PLAN].encode("utf-8"))
        products._validate_plan(plan_path, root, expected_revision=source["producer"]["commit"])
        parent_frozen = native._sdk_parent_frozen_spec(root, policy["bootstrap"], frozen, token)
        predecessor = None
        if historical is not None:
            predecessor = lifetime.enter_context(_historical_checkpoint_issuer(history, historical, work / "previous",
                root=root, current_policy=current_policy, source=source, token=token,
                _archive_bytes=_previous_archive_bytes, issuer=identity["producer"]))
            prior = predecessor.validate(root=root, revision=None, frozen=parent_frozen,
                consumer_revision=source["inventoryCommit"], token=token)
        elif previous["kind"] == "sdk-checkpoint":
            predecessor = lifetime.enter_context(checkpoint_consumer(policy, previous, work / "previous",
                root=root, consumer={"kind": "ci", "producer": identity["producer"]},
                job="sdk-checkpoint-" + str(_COLLECTED_WAVES[source["jobName"]]), token=token,
                _next_source=source, _observation=observation))
            prior = predecessor.validate(root=root, revision=None, frozen=parent_frozen,
                consumer_revision=source["inventoryCommit"], token=token)
        else:
            # Inheritance authenticates the approved prior subject at its own
            # signed source, then the new collected controls gate current keys.
            from products.inventory import git_regular_blob_bytes
            prior_issuer = policy["bootstrap"]["signerCommit"]
            prior_spec = load_canonical_json_bytes(git_regular_blob_bytes(root, prior_issuer,
                native._sdk_completed_spec_path(root, prior_issuer), max_bytes=LIMIT))
            prior_revision = _inventory_revision(prior_spec, root, token=token)
            prior = native._fetch_completed_sdk(work / "previous", policy["bootstrap"], root=root,
                revision=prior_revision, frozen=parent_frozen, token=token,
                consumer_revision=source["inventoryCommit"], requalification_baseline=prior_revision)
        old = prior.get("extension")
        if (old is None or old["spec"]["parent"] != policy["parent"]
                or sha256_bytes(canonical_json_bytes(prior["proof"])) != policy["parentProofSha256"]
                or predecessor is None and sha256_bytes(canonical_json_bytes(old["proof"])) != policy["bootstrapProofSha256"]):
            raise ValueError("Checkpoint bootstrap differs from its approved native subjects")
        # The validated flat bootstrap already carries its exact authenticated
        # schema-one parent. Fetching/authenticating that parent again adds no gate.
        sdk = {key: value for key, value in prior.items() if key != "extension"}
        originals = _checkpoint_originals(collected["controls"], prior, _base(parent_frozen, sdk),
                                          source, observation, token, _history=history)
        recipe_policy = {"parent": policy["parent"], "parentProofSha256": policy["parentProofSha256"],
            "contractControls": old["spec"]["contractControls"], "contractFiles": old["spec"]["contractFiles"]}
        if predecessor is None:
            recipe_policy.update(reuseCompletion=policy["bootstrap"], reuseCompletionProofSha256=policy["bootstrapProofSha256"])
        recipe, controls, preparation = prepare_collected_extension(recipe_policy, source, collected["references"],
            collected["controls"], originals, root=root, frozen=parent_frozen, parent_sdk=sdk, previous_sdk=prior,
            _checkpoint=predecessor)
        if (preparation["newSdkObjectsRequiringQualification"] == 0
                and preparation["selectedSdkPhases"] == len(old["spec"]["completedPhases"])):
            return {**subset_report, "reusedCheckpoint": previous["native"], "reusedCheckpointOutput": previous,
                "reusedCheckpointSubjectSha256": previous["subjectSha256"],
                "checkpointControlUploadBytes": collected["controlArchive"]["bytes"],
                "checkpointPreparation": preparation, "verifiedObjectBytes": 0,
                "originalMemberRangeBytes": 0, "productPhasesExecuted": 0,
                "checkpointSeconds": str(time.perf_counter() - started), "nativeAttestationIssued": False}
        inputs = _CheckpointIssueInputs(recipe, revision, controls, collected["stateLocator"],
            parent_frozen, sdk, prior, observation, token, _CHECKPOINT_INPUTS, previous=predecessor)
        inner = work / "inner"
        inner.mkdir()
        report = issue_extension(recipe, inner, root=root, revision=revision, frozen=frozen,
                                 token=token, _checkpoint=inputs)
        inputs.check(recipe, revision, token)
        completion = load_canonical_json_bytes(read_regular_file_bytes(inner / "completion.json", max_bytes=LIMIT,
                                                                      reject_symlink_parents=True))
        envelope = {"schemaVersion": 1, "kind": "completed-sdk-checkpoint", "issuerCommit": revision,
            "ownerPolicySha256": sha256_bytes(canonical_json_bytes(policy)), "recipe": recipe,
            "completion": completion, "sourceCheckpoint": {"source": source, "controlArtifact": control_selector},
            "precedingCheckpoint": {"native": previous["native"], "subjectSha256": previous["subjectSha256"],
                **({"ownerPolicySha256": historical["ownerPolicySha256"], "source": previous["source"]}
                   if historical is not None else {})}}
        if identity["producer"] != source["producer"]:
            envelope["sourceCheckpoint"]["issuerAttempt"] = identity["producer"]["runAttempt"]
        # A valid generic extension alone cannot authorize a Core metadata checkpoint.
        if source["jobName"] == _CORE14_COLLECTOR:
            _require_core14_coverage({"envelope": envelope})
        if len(canonical_json_bytes(envelope)) > LIMIT:
            raise ValueError("Checkpoint completion exceeds its bounded native subject")
        write_canonical_json(work / "completion.json", envelope)
    report.update(subset_report)
    report.update(checkpointControlUploadBytes=collected["controlArchive"]["bytes"],
        checkpointPreparation=preparation, checkpointArtifactName=identity["artifactName"],
        checkpointSeconds=str(time.perf_counter() - started), nativeAttestationIssued=False)
    return report


def issue_extension(spec, work, *, root, revision, frozen, token, _checkpoint=None):
    """Authenticate resumed admission, then hash only each consumed object."""
    import stat
    import time
    import zipfile
    import product_reuse as products
    import reuse_qualification as native
    from products.inventory import write_canonical_json
    from products.restore import verify_object, object_relative_path
    from runtime_reference_archive import open_reference_archive, copy_reference_member
    started = time.perf_counter()
    originals = _spec(spec)
    if _checkpoint is not None:
        if type(_checkpoint) is not _CheckpointIssueInputs:
            raise ValueError("Checkpoint issuance requires private authenticated inputs")
        _checkpoint.check(spec, revision, token)
    # Qualify the pinned successful producer's bytes, not the issuer's newer
    # product source. validate_extension still gates each consumer's inputs.
    inventory_revision = _inventory_revision(spec, root, token=token)
    if _checkpoint is None:
        parent_frozen = native._sdk_parent_frozen_spec(root, spec["parent"], frozen, token)
        sdk = native._fetch_completed_sdk(work / "parent", spec["parent"],
            root=root, revision=inventory_revision, frozen=parent_frozen, token=token)
    else:
        parent_frozen, sdk = _checkpoint.parent_frozen, _checkpoint.sdk
    if sha256_bytes(canonical_json_bytes(sdk["proof"])) != spec["parentProofSha256"]:
        raise ValueError("Incremental issuer parent differs from its fixed subject")

    prior = None

    def previous_completion():
        if _checkpoint is not None:
            return _checkpoint.prior
        previous_frozen = native._sdk_parent_frozen_spec(root, spec["reuseCompletion"], frozen, token)
        from products.inventory import git_regular_blob_bytes
        previous_issuer = spec["reuseCompletion"]["signerCommit"]
        previous_spec = load_canonical_json_bytes(git_regular_blob_bytes(root, previous_issuer,
            native._sdk_completed_spec_path(root, previous_issuer), max_bytes=LIMIT))
        previous_revision = _inventory_revision(previous_spec, root, token=token)
        return native._fetch_completed_sdk(work / "previous", spec["reuseCompletion"],
            root=root, revision=previous_revision, frozen=previous_frozen, token=token,
            consumer_revision=inventory_revision, requalification_baseline=previous_revision)

    def download(source, path, *, contract=False):
        artifact, observed, locator = observe_source(source, token, contract=contract)
        products._download_contract_ci_upload(source["artifactId"], source["artifactSha256"], artifact["name"],
            source["producer"], observed[0]["run"], token, destination=path, max_bytes=source["artifactBytes"])
        return locator

    def directory(archive):
        rows = archive.infolist()
        if len(rows) > 16384 or len({row.filename for row in rows}) != len(rows):
            raise ValueError("Incremental original ZIP directory is ambiguous or oversized")

    def read(archive, path, limit=LIMIT):
        entry = archive.getinfo(path)
        if (entry.is_dir() or entry.flag_bits & 1 or not 0 <= entry.file_size <= limit
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("Incremental original member is not bounded regular evidence")
        return archive.read(entry)

    from contextlib import nullcontext
    source_range_bytes = 0
    inherited_receipts = set()
    if _checkpoint is not None:
        controls, source = _checkpoint.controls, _checkpoint.source
        source_archive = nullcontext(None)
    elif collected_validation(spec):
        from sdk_handoff import _ensure_observed_sdk_commit
        from products.inventory import read_regular_file_bytes
        artifact, _, source = observe_source(spec["source"], token)
        producer = spec["source"]["producer"]
        _ensure_observed_sdk_commit(root, producer, token)
        plan_path = work / "source-plan.json"
        raw_plan = spec["sourcePlan"].encode("utf-8")
        plan_path.write_bytes(raw_plan)
        plan = products._validate_plan(plan_path, root, expected_revision=producer["commit"])
        destination = work / "source-controls"
        # Reviewed issuer Git independently pins this reference control and all
        # requested members. No whole-archive hash or body-admission claim here.
        base = {key: spec["source"][key] for key in
                ("artifactId", "artifactSha256", "referenceControlSha256")}
        base.update(stateWave=0, sdkStateWave=_COLLECTED_WAVES[spec["source"]["jobName"]],
                    runAttempt=producer["runAttempt"])
        receipt_objects = _receipt_objects(spec)
        # Reviewed Git may carry the exact small receipt, never body authority.
        # Bind its object to current inventory or an exact prior authenticated descriptor;
        # fresh original/job/upload and full object gates below remain mandatory.
        hints = {row["relativePath"] + "/phase-receipt.json": row["receipt"]
                 for row in spec.get("receiptObjects", []) if "receipt" in row}
        if hints and "reuseCompletion" in spec:
            # Authenticate the existing subject before borrowing its declarations.
            # Their absence from this sparse collector is not an inventory claim.
            prior = previous_completion()
            previous_objects = _inherited_receipt_objects(spec, prior)
            for path, (row, _) in receipt_objects.items():
                if path in hints and path in previous_objects:
                    if {**row, "receipt": hints[path]} != previous_objects[path]:
                        raise ValueError("Inherited receipt differs from its native collected declaration")
                    inherited_receipts.add(path)
        declared = {row["relativePath"]: row for path, (row, _) in receipt_objects.items()
                    if path in hints and path not in inherited_receipts}
        wanted = {row["relativePath"]: row for row in spec["controls"]
                  if row["relativePath"] not in receipt_objects}
        wanted.update((row["relativePath"], row) for path, (row, _) in receipt_objects.items() if path not in hints)
        transport = products._capture_runtime_reference_members(plan, raw_plan, producer, base, destination,
            trusted_workflow_sha=spec["source"]["workflowSha"], token=token,
            wanted=wanted, **({"inventory_only": declared} if declared else {}))
        if transport["artifact"] != artifact:
            raise ValueError("Collector control intake changes its observed source upload")
        controls = {}
        for row in spec["controls"]:
            embedded = receipt_objects.get(row["relativePath"])
            if row["relativePath"] in hints:
                raw = canonical_json_bytes(validate_phase_receipt(hints[row["relativePath"]]))
            elif embedded is not None:
                obj, phase = embedded
                verified = verify_object(destination / obj["relativePath"], build_key=phase["buildKey"],
                    receipt_sha256=phase["receiptSha256"], object_sha256=phase["objectSha256"])
                raw = verified["receiptBytes"]
            else:
                raw = read_regular_file_bytes(destination / row["relativePath"], max_bytes=LIMIT, reject_symlink_parents=True)
            controls[row["relativePath"]] = (raw.decode("utf-8") if row["relativePath"] == SOURCE_PLAN
                                             else load_canonical_json_bytes(raw))
        pending = [transport]
        while pending:
            current = pending.pop()
            source_range_bytes += current.get("rangeBytes", 0)
            pending.extend(current.get("originalReferenceSources", []))
            if current.get("referenceBase") is not None:
                pending.append(current["referenceBase"])
        source_archive = nullcontext(None)
    else:
        path = work / "completed-state.zip"
        source = download(spec["source"], path)
        source_archive = zipfile.ZipFile(path)
    with source_archive as archive:
        if archive is not None:
            directory(archive)
            from runtime_reference_transport import validate_original_references
            references = validate_original_references(load_canonical_json_bytes(read(archive, "runtime-original-references.json")))
            inventory = {row["relativePath"]: row for row in references["inventory"]}
            aliases = {row["relativePath"]: row for row in references["references"]}
            sources = {row["relativePath"]: row for row in references["sources"]}

            def retained(name):
                row = inventory[name]
                alias = aliases.get(name, {})
                if alias.get("source") is not None:
                    source = sources[alias["source"]]
                    receipt = source["receipt"]
                    original = originals.get(_identity(receipt))
                    if (not original_worker_member(spec) or _identity(receipt) != IOS_PACKAGE
                            or source["kind"] != "sdk-package"
                            or alias["sourcePath"] != "shard/phase-receipt.json" or original is None
                            or any(source[field] != original[field] for field in ("artifactId", "artifactSha256"))):
                        raise ValueError("Incremental external control is outside its approved package receipt")
                    # This exact receipt is inside the whole-authenticated successful
                    # resume. Its native Git pin and fresh original provenance remain mandatory.
                    raw = canonical_json_bytes(receipt)
                else:
                    raw = read(archive, alias.get("sourcePath", name))
                if len(raw) != row["bytes"] or sha256_bytes(raw) != row["sha256"]:
                    raise ValueError("Incremental retained control differs from its exact archive member")
                return raw

            controls = {row["relativePath"]: load_canonical_json_bytes(retained(row["relativePath"]))
                        for row in spec["controls"]}
        request, phases, receipts = validate_controls(spec, controls, _base(parent_frozen, sdk))
        validate_current(request, phases, receipts, root=root, revision=inventory_revision,
                         original_revision=inventory_revision)
        qualified = {}
        if "reuseCompletion" in spec or _checkpoint is not None and _checkpoint.previous is not None:
            if prior is None:
                prior = previous_completion()
            # Both subjects bind their original product source; only exact
            # matching keys/receipts/objects inherit body qualification.
            qualified = _qualified_members(spec, prior, phases, receipts, root=root,
                _checkpoint=_checkpoint.previous if _checkpoint is not None else None)
        if any(_identity(receipt_objects[path][1]) not in qualified for path in inherited_receipts):
            raise ValueError("Inherited receipt lacks exact native object qualification")
        available = _records(request["availableObjects"], "Incremental original objects")
        observation_started = time.perf_counter()
        observations = _observe_incremental_originals(originals, receipts, qualified, token,
            **({"_checkpoint": _checkpoint} if _checkpoint is not None else {}))
        observation_seconds = time.perf_counter() - observation_started
        members, locators, transferred, reused_bytes = [], [], 0, 0
        for number, phase in enumerate(phases):
            artifact, _, locator = observations[number]
            locators.append(locator)
            if _identity(phase) in qualified:
                member, previous_locator = qualified[_identity(phase)]
                if locator != previous_locator:
                    raise ValueError("Reused native object changes its freshly observed original locator")
                members.append(member)
                reused_bytes += member["bytes"]
                continue
            obj = work / f"object-{number}.zip"
            if original_worker_member(spec):
                name = "shard/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
                bounds = products._worker_upload_reference_limits(_identity(phase))
                with open_reference_archive(artifact, token, **bounds) as (original, stream):
                    member = {"relativePath": name, "bytes": original.getinfo(name).file_size,
                              "sha256": phase["objectSha256"]}
                    if not 0 < member["bytes"] <= _object_limit(_identity(phase)):
                        raise ValueError("Incremental original member exceeds its fixed bound")
                    copy_reference_member(original, name, obj, member)
                    transferred += stream.transferred
            else:
                name = spec["stateRoot"] + "/" + available[_identity(phase)]["objectPath"]
                raw = read(archive, name)
                member = {"relativePath": name, "bytes": len(raw), "sha256": sha256_bytes(raw)}
                obj.write_bytes(raw)
            verified = verify_object(obj, build_key=phase["buildKey"], receipt_sha256=phase["receiptSha256"],
                                     object_sha256=phase["objectSha256"])
            if verified["receiptBytes"] != canonical_json_bytes(receipts[number]):
                raise ValueError("Incremental SDK object changes its admitted receipt")
            members.append(member)
        embedded_objects = {_identity(phase): row for row, phase in _receipt_objects(spec).values()}
        for phase, member in zip(phases, members, strict=True):
            embedded = embedded_objects.get(_identity(phase))
            if embedded is not None and member["bytes"] != embedded["bytes"]:
                raise ValueError("Incremental original size differs from its collected declaration")
    contract_path = work / "contract-controls.zip"
    contract_source = download(spec["contractControls"], contract_path, contract=True)
    with zipfile.ZipFile(contract_path) as archive:
        directory(archive)
        if set(archive.namelist()) != {row["relativePath"] for row in spec["contractFiles"]}:
            raise ValueError("Incremental signed Contract upload changes its exact control inventory")
        files = {name: read(archive, name).decode("utf-8") for name in archive.namelist()}
    _contract_files(spec, files, sdk)
    proof = {"schemaVersion": spec["schemaVersion"], "kind": "completed-sdk-reuse", "issuerCommit": revision,
        "specSha256": sha256_bytes(canonical_json_bytes(spec)), "parentProof": sdk["proof"],
        "source": source, "controls": controls, "originals": locators, "members": members,
        "contractSource": contract_source, "contractFiles": files}
    if _checkpoint is not None:
        _checkpoint.check(spec, revision, token)
    write_canonical_json(work / "completion.json", proof)
    report = {"downloadedOriginalBytes": spec["contractControls"]["artifactBytes"] + (
        0 if collected_validation(spec) else spec["source"]["artifactBytes"]),
        "sourceControlRangeBytes": source_range_bytes, "originalMemberRangeBytes": transferred,
        "nativePinnedOriginalObservations": len(qualified),
        "discoveredOriginalObservations": len(phases) - len(qualified),
        "originalObservationSeconds": str(observation_seconds),
        "verifiedObjectBytes": sum(row["bytes"] for row in members) - reused_bytes,
        "reusedObjectBytes": reused_bytes, "completedSdkPhases": len(phases) + 1,
        "seconds": str(time.perf_counter() - started), "productPhasesExecuted": 0}
    import json
    print(json.dumps(report), flush=True)
    return report


def prepare_collected_extension(policy, source, references, controls, originals, *,
                                root, frozen, parent_sdk, previous_sdk, _checkpoint=None, first_extension=False):
    """Derive selected/context/receipt inventories without fixed phase counts.

    Policy and original locators are explicit review inputs, never inferred trust.
    No source discovery, artifact download, proof signing or policy update occurs.
    A first extension has only the schema-one parent. It cannot inherit any
    incremental qualification or receipt hint from another completion.
    """
    from products.restore import object_relative_path
    from runtime_reference_transport import validate_references
    if type(first_extension) is not bool or first_extension and (previous_sdk is not None or _checkpoint is not None):
        raise ValueError("First extension requires an explicit request without an incremental predecessor")
    reuse = _checkpoint is None and not first_extension
    require_exact_keys(policy, {"parent", "parentProofSha256", "contractControls", "contractFiles"}
        | ({"reuseCompletion", "reuseCompletionProofSha256"} if reuse else set()),
        "Recipe preparation policy")
    if (parent_sdk["spec"].get("schemaVersion") != 1
            or sha256_bytes(canonical_json_bytes(parent_sdk["proof"])) != policy["parentProofSha256"]):
        raise ValueError("Recipe preparation changes its exact schema-one parent")
    wave = _COLLECTED_WAVES.get(source.get("jobName"))
    if wave is None:
        raise ValueError("Recipe preparation requires a registered collector")
    references = validate_references(references, 0, sdk_state_wave=wave)
    if sha256_bytes(canonical_json_bytes(references)) != source.get("referenceControlSha256"):
        raise ValueError("Recipe preparation changes its pinned reference control")
    if type(controls) is not dict or not 4 <= len(controls) <= 128:
        raise ValueError("Recipe preparation requires bounded held controls")
    for path, value in controls.items():
        require_relative_path(path, "Held collector control")
        raw = value.encode("utf-8") if path == SOURCE_PLAN and type(value) is str else canonical_json_bytes(value)
        if len(raw) > LIMIT:
            raise ValueError("Held collector control exceeds its byte bound")
    base = _base(frozen, parent_sdk)
    inherited = _records(base["expectedResult"]["phases"], "Native base phases")
    prefix = "runtime-state/"
    available = _records(controls[prefix + "reuse-wave-request.json"]["availableObjects"],
                                   "Collected available phases")
    selected = {instance: row for instance, row in available.items()
                if instance.product == "sdk" and instance not in inherited}
    inventory = {row["relativePath"]: row for row in references["inventory"]}
    retained = {path: controls[path] for path in (SOURCE_PLAN,
        *(prefix + name for name in ("producer.json", "reuse-wave-request.json", "reuse-wave-result.json")))}
    if SUBSET_FAILURES in controls:
        _successful_subset_controls(source, controls)
        retained[SUBSET_FAILURES] = controls[SUBSET_FAILURES]
    phases, objects = [], []
    inherited_receipts, previous_objects = set(), None
    for instance, phase in sorted(selected.items()):
        matches = [(path, value) for path, value in controls.items()
                   if type(value) is dict and _identity(value) == instance
                   and sha256_bytes(canonical_json_bytes(value)) == phase["receiptSha256"]]
        if not matches:
            raise ValueError("Collected phase lacks its exact held receipt: " + str(instance))
        direct = [(path, receipt) for path, receipt in matches if path in inventory
                  and inventory[path]["sha256"] == phase["receiptSha256"]]
        if direct:
            path, receipt = min(direct, key=lambda item: item[0])
        else:
            receipt = matches[0][1]
            obj = prefix + "original-objects/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
            declaration = inventory.get(obj)
            if declaration is None and not first_extension:
                if previous_objects is None:
                    previous_objects = _inherited_receipt_objects({**policy, "source": source}, previous_sdk,
                        _checkpoint=_checkpoint)
                inherited_object = previous_objects.get(obj + "/phase-receipt.json")
                if inherited_object is not None and inherited_object["receipt"] == receipt:
                    declaration = {key: value for key, value in inherited_object.items() if key != "receipt"}
                    inherited_receipts.add(instance)
            if declaration is None or declaration["sha256"] != phase["objectSha256"]:
                raise ValueError("Collected receipt lacks its exact inventoried object")
            path = obj + "/phase-receipt.json"
            objects.append({**declaration, "receipt": receipt})
        retained[path] = receipt
        phases.append({**{key: phase[key] for key in IDENTITY + OBJECT}, "receiptPath": path})
    pins = []
    for path, value in sorted(retained.items()):
        raw = value.encode("utf-8") if path == SOURCE_PLAN else canonical_json_bytes(value)
        record = {"relativePath": path, "bytes": len(raw), "sha256": sha256_bytes(raw)}
        if path not in {row["relativePath"] + "/phase-receipt.json" for row in objects} and inventory.get(path) != record:
            raise ValueError("Held control differs from the exact collector inventory: " + path)
        pins.append(record)
    spec = {**policy, "schemaVersion": 4, "source": source, "stateRoot": "runtime-state",
        "sourcePlan": retained[SOURCE_PLAN], "controls": pins, "completedPhases": phases,
        "sourcePredecessors": [{key: row[key] for key in IDENTITY + OBJECT}
                               for instance, row in sorted(available.items()) if instance not in selected],
        "originals": sorted(originals, key=_identity), "receiptObjects": objects}
    _spec(spec)
    request, admitted, receipts = validate_controls(spec, retained, base)
    revision = _inventory_revision(spec, root)
    validate_current(request, admitted, receipts, root=root, revision=revision, original_revision=revision)
    qualified = {} if first_extension else _qualified_members(
        spec, previous_sdk, admitted, receipts, root=root, _checkpoint=_checkpoint)
    if not inherited_receipts <= set(qualified):
        raise ValueError("Inherited receipt lacks exact native object qualification")
    # Detach review outputs from caller-owned dictionaries; no live capability is returned.
    spec, retained = (load_canonical_json_bytes(canonical_json_bytes(value)) for value in (spec, retained))
    report = {"preparationOnly": True, "qualificationIssued": False,
        "retainedPhases": len(available), "selectedSdkPhases": len(selected),
        "sourceContextPhases": len(spec["sourcePredecessors"]), "inheritedSdkObjects": len(qualified),
        "newSdkObjectsRequiringQualification": len(selected) - len(qualified),
        "recipeSha256": sha256_bytes(canonical_json_bytes(spec)),
        "controlsSha256": sha256_bytes(canonical_json_bytes(retained)),
        "networkCalls": 0, "productBodiesRead": 0, "productExecutions": 0}
    return spec, retained, report


COLLECTOR_CONTROL_NAME = "collector-controls.json"


def validate_checkpoint_owner(policy):
    """Shape of independently provisioned policy, never read from a proof."""
    import reuse_qualification as native
    require_exact_keys(policy, {"schemaVersion", "kind", "issuerCommit", "collectorWorkflowSha",
        "parent", "parentProofSha256", "bootstrap", "bootstrapProofSha256", "collectors"},
        "Checkpoint owner policy")
    if (type(policy["schemaVersion"]) is not int or policy["schemaVersion"] != 1
            or policy["kind"] != "sdk-checkpoint-owner"):
        raise ValueError("Unsupported checkpoint owner policy")
    for field in ("issuerCommit", "collectorWorkflowSha"):
        native._commit(policy[field])
    from products.inventory import require_integer
    for field in ("parent", "bootstrap"):
        pins = native._native_pin_arguments(policy[field])
        for name in ("signer_commit", "source_commit"):
            native._commit(pins[name])
        for name in ("artifact_id", "run_id", "run_attempt"):
            require_integer(pins[name], "Checkpoint " + field + " " + name, 1)
        require_sha256(pins["artifact_sha256"], "Checkpoint " + field + " upload")
        require_sha256(policy[field + "ProofSha256"], "Checkpoint " + field + " subject")
    if policy["parent"] == policy["bootstrap"] and policy["parentProofSha256"] != policy["bootstrapProofSha256"]:
        raise ValueError("One checkpoint root cannot name different parent and bootstrap subjects")
    collectors = policy["collectors"]
    if (type(collectors) is not list or not collectors or len(collectors) > len(_COLLECTED_WAVES)
            or any(type(job) is not str or job not in _COLLECTED_WAVES for job in collectors)
            or collectors != sorted(set(collectors))):
        raise ValueError("Checkpoint owner must register exact unique collector roles")
    return policy


def checkpoint_archive_identity(policy, source, *, signer_commit, source_commit, run_id, run_attempt):
    """A distinct CI job/upload role; legacy portable issuer names stay fixed."""
    import reuse_qualification as native
    validate_checkpoint_owner(policy)
    _collector_control_source(source)
    producer = source["producer"]
    if (source["jobName"] not in policy["collectors"]
            or source["workflowSha"] != policy["collectorWorkflowSha"]
            or signer_commit != policy["issuerCommit"]
            or (source_commit, run_id) != (producer["commit"], producer["runId"])
            or type(run_attempt) is not int or not producer["runAttempt"] <= run_attempt <= 51):
        raise ValueError("Checkpoint selectors differ from the approved issuer/collector source")
    wave = _COLLECTED_WAVES[source["jobName"]]
    route = CHECKPOINT_ROUTES.get(source["jobName"])
    workflow = route.workflow_path if route is not None else ".github/workflows/product-validation.yml"
    return {"producer": dict(producer, runAttempt=run_attempt),
        "jobName": source["jobName"].rsplit(" / ", 1)[0] + f" / sdk-checkpoint-{wave} / completed-sdk-checkpoint",
        "artifactName": f"sdk-completed-checkpoint-{wave}-{run_id}-{run_attempt}-state-{source['artifactId']}",
        "collectorWorkflow": f"{native.REPOSITORY}/{workflow}@{source['workflowSha']}",
        "collectorWorkflowSha": source["workflowSha"]}


def fetch_checkpoint_envelope(policy, source, selector, work, *, token):
    """Native envelope custody only; this never constructs CompletedFrozenReuse.

    Policy is independently supplied by the protected caller. The selector and
    source are untrusted output locators. Current semantic admission, registered
    dependency ordering and actual consumer binding remain separate gates.
    """
    import reuse_qualification as native
    import product_reuse as products
    # Detach caller dictionaries before concurrent official reads or verification.
    policy, source, selector = (load_canonical_json_bytes(canonical_json_bytes(value))
                                for value in (policy, source, selector))
    arguments = native._native_pin_arguments(selector)
    identity = checkpoint_archive_identity(policy, source, **{name: arguments[name]
        for name in ("signer_commit", "source_commit", "run_id", "run_attempt")})
    with products._fresh_ci_observation(source["producer"], token) as observation:
        return _fetch_checkpoint_envelope(policy, source, arguments, identity, work, token, observation)


def _fetch_checkpoint_envelope(policy, source, arguments, identity, work, token, observation, *, _archive_bytes=None, _history=None):
    import reuse_qualification as native
    import product_reuse as products
    from datetime import datetime
    from products.inventory import require_integer
    report, captured = native._fetch_qualification_archive(work, **arguments, token=token,
        _completed_sdk=True, _checkpoint=(policy, source),
        _fresh_observation=observation if identity["producer"] == source["producer"] else None,
        owner_pull_request=source["producer"]["pullRequest"],
        **({"_archive_bytes": _archive_bytes} if _archive_bytes is not None else {}))
    # No recipe, policy or predecessor identity is accepted from JSON until the
    # entire artifact and this exact subject pass the existing native verifier.
    native._authenticate_native_subject(captured["completion.json"], captured["bundle.jsonl"],
        "completion.json", signer_commit=policy["issuerCommit"], source_commit=source["producer"]["commit"])
    envelope = require_exact_keys(load_canonical_json_bytes(captured["completion.json"]),
        {"schemaVersion", "kind", "issuerCommit", "ownerPolicySha256", "recipe", "completion",
         "sourceCheckpoint", "precedingCheckpoint"}, "Native SDK checkpoint envelope")
    if (type(envelope["schemaVersion"]) is not int or envelope["schemaVersion"] != 1
            or envelope["kind"] != "completed-sdk-checkpoint"
            or envelope["issuerCommit"] != policy["issuerCommit"]
            or envelope["ownerPolicySha256"] != sha256_bytes(canonical_json_bytes(policy))):
        raise ValueError("Native checkpoint differs from its independent owner policy")
    preceding = envelope["precedingCheckpoint"]
    historical = type(preceding) is dict and "ownerPolicySha256" in preceding
    require_exact_keys(preceding, {"native", "subjectSha256"} | ({"ownerPolicySha256", "source"} if historical else set()),
                       "Preceding native checkpoint")
    bootstrap = preceding == {"native": policy["bootstrap"], "subjectSha256": policy["bootstrapProofSha256"]}
    if not bootstrap:
        # Signed custody history, not a recursive instruction to fetch old proofs.
        # Issuance admits this exact predecessor through its live private witness.
        pins = native._native_pin_arguments(preceding["native"])
        require_sha256(preceding["subjectSha256"], "Preceding native checkpoint subject")
        for name in ("artifact_id", "run_id", "run_attempt"):
            require_integer(pins[name], "Preceding native checkpoint " + name, 1)
        require_sha256(pins["artifact_sha256"], "Preceding native checkpoint digest")
        if historical:
            history = validate_checkpoint_history(_history)
            owners = {row["sha256"]: row["policy"] for row in history["historicalPolicies"]}
            owners[sha256_bytes(canonical_json_bytes(history["currentOwner"]))] = history["currentOwner"]
            owner = owners.get(require_sha256(preceding["ownerPolicySha256"], "Preceding checkpoint owner"))
            if owners.get(envelope["ownerPolicySha256"]) != policy or owner is None:
                raise ValueError("Historical predecessor changes its independently approved owner")
            old_source = _collector_control_source(preceding["source"])
            checkpoint_archive_identity(owner, old_source, **{key: pins[key] for key in
                ("signer_commit", "source_commit", "run_id", "run_attempt")})
            native_edge = (owner == policy and old_source["producer"] == source["producer"]
                and (_COLLECTED_WAVES[old_source["jobName"]], _COLLECTED_WAVES[source["jobName"]]) in _NATIVE_CHECKPOINT_EDGES)
            if ((not native_edge and (pins["run_id"], pins["run_attempt"]) >= (arguments["run_id"], arguments["run_attempt"]))
                    or pins["artifact_id"] in (arguments["artifact_id"], source["artifactId"])
                    or old_source["jobId"] == source["jobId"]):
                raise ValueError("Historical predecessor changes its registered edge or chronology")
        elif (any(pins[name] != arguments[name] for name in
                  ("signer_commit", "source_commit", "run_id"))
                or pins["run_attempt"] > source["producer"]["runAttempt"]
                or pins["artifact_id"] in (arguments["artifact_id"], source["artifactId"])):
            raise ValueError("Native checkpoint changes its approved preceding campaign")
    split = identity["producer"] != source["producer"]
    source_checkpoint = require_exact_keys(envelope["sourceCheckpoint"],
        {"source", "controlArtifact"} | ({"issuerAttempt"} if split else set()), "Native collector checkpoint")
    if split and require_integer(source_checkpoint["issuerAttempt"], "Signed checkpoint attempt", 1) != arguments["run_attempt"]:
        raise ValueError("Native checkpoint changes its signed issuer attempt")
    control = require_exact_keys(source_checkpoint["controlArtifact"], {"artifactId", "artifactSha256"},
                                 "Native collector control upload")
    require_integer(control["artifactId"], "Native collector control ID", 1)
    require_sha256(control["artifactSha256"], "Native collector control digest")
    spec, proof = envelope["recipe"], envelope["completion"]
    if (type(spec) is not dict or type(proof) is not dict
            or spec.get("schemaVersion") != 4 or spec.get("source") != source
            or source_checkpoint["source"] != source
            or spec.get("parent") != policy["parent"]
            or spec.get("parentProofSha256") != policy["parentProofSha256"]
            or bootstrap and (spec.get("reuseCompletion") != preceding["native"]
                              or spec.get("reuseCompletionProofSha256") != preceding["subjectSha256"])
            or not bootstrap and ("reuseCompletion" in spec or "reuseCompletionProofSha256" in spec)
            or proof.get("schemaVersion") != 4 or type(proof.get("schemaVersion")) is not int
            or proof.get("kind") != "completed-sdk-reuse"
            or proof.get("issuerCommit") != policy["issuerCommit"]
            or proof.get("specSha256") != sha256_bytes(canonical_json_bytes(spec))):
        raise ValueError("Native checkpoint changes its complete recipe/proof/source join")
    _spec(spec)  # Preserve the existing strict earlier-run gate, without a bypass.
    state, observed, locator = observe_source(source, token, _fresh_observation=observation)
    artifact = products._contract_ci_upload_metadata(control["artifactId"], control["artifactSha256"],
        collector_control_artifact_name(source), source["producer"], observed[0]["run"], token)
    products._require_artifact_job_window(observed[0], source["jobName"], artifact)
    source_job = products._matching_ci_jobs(observed[0]["jobs"], source["jobName"])[0]
    def when(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    if (proof.get("source") != locator or artifact["id"] == state["id"]
            or artifact["size_in_bytes"] > 2 * LIMIT
            or when(artifact["created_at"]) < when(state["created_at"])
            or when(source_job["completed_at"]) > when(report["checkpointIssuerJob"]["started_at"])):
        raise ValueError("Native checkpoint source/control upload does not precede its issuer")
    # Timing supplements exact approved roles; it grants no needs-edge capability.
    return {"envelope": envelope, "subjectSha256": sha256_bytes(captured["completion.json"]),
        "issuer": identity, "transport": report, "sourceArtifact": state, "semanticAuthority": False}


def _checkpoint_workflow_control(raw):
    """Read bounded literal workflow jobs; this data grants no authority.

    Unsupported structural/scalar forms fail rather than approximating YAML.
    Block scalar content cannot contribute job or dependency fields.
    """
    import re
    if type(raw) is not bytes or len(raw) > 1024 * 1024:
        raise ValueError("Checkpoint workflow exceeds its fixed control bound")
    identifier = r"[A-Za-z_][A-Za-z0-9_-]*"
    roots, jobs, fields = set(), {}, None
    in_jobs, scalar_indent, section = False, None, None
    in_on, event, call_section, output = False, None, None, None
    events, call_fields, call_outputs = set(), set(), {}
    for line in raw.decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if scalar_indent is not None and indent > scalar_indent:
            continue
        scalar_indent = None
        if line[indent:indent + 1] == "\t":
            raise ValueError("Checkpoint workflow cannot use structural tabs")
        value_match = re.match(r"(?:- )?[^:\s][^:]*:[ \t]*(.*)$", line[indent:])
        value = value_match[1] if value_match else None
        if value is not None:
            if value.startswith(("|", ">")):
                if not re.fullmatch(r"[|>](?:[+-][1-9]?|[1-9][+-]?)?(?:[ \t]+#.*)?[ \t]*", value):
                    raise ValueError("Unsupported checkpoint workflow block scalar")
                scalar_indent = indent + (2 if line[indent:].startswith("- ") else 0)
            elif value.startswith(("'", '"')):
                quoted = r"'(?:[^']|'')*'" if value[0] == "'" else r'"(?:[^"\\]|\\.)*"'
                if not re.fullmatch(quoted + r"(?:[ \t]+#.*)?[ \t]*", value):
                    raise ValueError("Checkpoint workflow multiline quoted scalars are unsupported")
            elif value.startswith(("!", "&", "*")):
                key = line[indent:].split(":", 1)[0]
                if (indent <= 2 or key in {"needs", "uses"}
                        or not re.fullmatch(r"[&*][A-Za-z_][A-Za-z0-9_-]*", value)):
                    raise ValueError("Checkpoint workflow structural tags or aliases are unsupported")
            elif value.startswith(("[", "{")):
                if value != "{}" and not re.fullmatch(r"\[[ \t]*(?:" + identifier +
                        r"(?:[ \t]*,[ \t]*" + identifier + r")*)?[ \t]*\]", value):
                    raise ValueError("Checkpoint workflow flow values must be literal single-line lists")
        if indent == 0:
            root = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line)
            if root is None or root[1] in roots:
                raise ValueError("Checkpoint workflow requires unique literal root keys")
            roots.add(root[1]); in_jobs = root[1] == "jobs"; in_on = root[1] == "on"; fields = None
            if (in_jobs or in_on) and root[2]:
                raise ValueError("Checkpoint requires literal jobs and event mappings")
        elif in_on and indent == 2:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line[2:])
            if field is None or field[1] in events:
                raise ValueError("Checkpoint workflow events require unique literal keys")
            event = field[1]; events.add(event)
            if event == "workflow_call" and field[2]:
                raise ValueError("Checkpoint reusable workflow requires a literal call mapping")
        elif in_on and event == "workflow_call" and indent == 4:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line[4:])
            if field is None or field[1] in call_fields:
                raise ValueError("Checkpoint workflow call fields must be unique")
            call_section = field[1]; call_fields.add(call_section)
            if call_section == "outputs" and field[2]:
                raise ValueError("Checkpoint reusable outputs require a literal mapping")
        elif in_on and event == "workflow_call" and call_section == "outputs" and indent == 6:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*", line[6:])
            if field is None or field[1] in call_outputs:
                raise ValueError("Checkpoint reusable outputs require unique literal names")
            output = call_outputs[field[1]] = {}
        elif in_on and event == "workflow_call" and call_section == "outputs" and indent == 8:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line[8:])
            if output is None or field is None or field[1] in output:
                raise ValueError("Checkpoint reusable output fields must be unique")
            output[field[1]] = field[2]
        elif in_on and event == "workflow_call" and call_section == "outputs" and indent < 8:
            raise ValueError("Checkpoint reusable output indentation is unsupported")
        elif in_jobs and indent == 2:
            job = re.fullmatch(r"(" + identifier + r"):[ \t]*", line[2:])
            if job is None or job[1] in jobs:
                raise ValueError("Checkpoint jobs require unique literal mapping keys")
            fields = jobs[job[1]] = {}
            section = None
        elif in_jobs and indent == 4:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line[4:])
            if fields is None or field is None or field[1] in fields:
                raise ValueError("Checkpoint job fields require unique literal keys")
            section = field[1]
            literal_mapping = not field[2] or (section == "outputs" and re.fullmatch(r"&" + identifier, field[2]))
            fields[section] = {} if section in {"with", "env", "outputs"} and literal_mapping else field[2]
        elif in_jobs and indent == 6 and fields is not None and type(fields.get(section)) is dict:
            field = re.fullmatch(r"(" + identifier + r"):[ \t]*(.*)", line[6:])
            if field is None or field[1] in fields[section]:
                raise ValueError("Checkpoint job inputs/environment require unique literal keys")
            fields[section][field[1]] = field[2]
        elif in_jobs and (indent < 4 or fields is None):
            raise ValueError("Checkpoint workflow job indentation is unsupported")
    if "jobs" not in roots:
        raise ValueError("Checkpoint workflow has no literal jobs mapping")
    return jobs, call_outputs


def _checkpoint_workflow_jobs(raw):
    return _checkpoint_workflow_control(raw)[0]


def _checkpoint_needs(jobs, name):
    import re
    identifier = r"[A-Za-z_][A-Za-z0-9_-]*"
    value = jobs[name].get("needs", "")
    if type(value) is not str or not re.fullmatch(r"\[" + identifier + r"(?:, " + identifier + r")*\]", value):
        raise ValueError("Selected checkpoint edges require canonical literal needs arrays")
    result = value[1:-1].split(", ")
    if len(set(result)) != len(result) or name in result:
        raise ValueError("Checkpoint needs repeats a dependency or itself")
    return result


def _checkpoint_edges(jobs, collector, issuer, consumer, *, next_collector=None):
    if len({collector, issuer, consumer}) != 3 or any(
            name not in jobs for name in (collector, issuer, consumer)):
        raise ValueError("Checkpoint selected workflow jobs are missing or conflicting")
    preceding, following = _checkpoint_needs(jobs, issuer), _checkpoint_needs(jobs, consumer)
    if collector not in preceding or issuer not in following or consumer in preceding:
        raise ValueError("Checkpoint lacks its actual collector-to-issuer-to-consumer needs edges")
    expected = "codex-agent-labs/codex-agent/.github/workflows/reuse-qualification.yml@reuse-authority"
    if jobs[issuer].get("uses") != expected:
        raise ValueError("Checkpoint edge must invoke its existing protected native issuer")
    if next_collector is not None and (next_collector not in jobs or next_collector not in following
            or next_collector in {collector, issuer, consumer} or jobs[consumer].get("uses") != expected):
        raise ValueError("Next checkpoint must depend on its own collector and prior protected issuer")



def _checkpoint_workflow_edges(raw, collector, issuer, consumer, *, next_collector=None):
    _checkpoint_edges(_checkpoint_workflow_jobs(raw), collector, issuer, consumer, next_collector=next_collector)
    return sha256_bytes(raw)


# A request GitHub never gave a machine is repeated at most twice, by name and in this order.
_CORE_BINARY_REPEATS = {"sdk-core-binary-retry-1": "sdk-core-binary-lost-1",
                        "sdk-core-binary-retry-2": "sdk-core-binary-lost-2"}

# Each repeat is its first request's job again: same display name, selector and consumer role.
_CHECKPOINT_REPEATS = {"sdk-ios-metadata-retry-1": "sdk-ios-metadata", "sdk-ios-metadata-retry-2": "sdk-ios-metadata",
                       **{repeat: "sdk-core-binary" for repeat in _CORE_BINARY_REPEATS}}

# GitHub reports a recovered child as "cancelled", or "abandoned" when the lost worker never got a machine;
# only its own uploaded result makes it a success. Originals made before "abandoned" was known keep their form.
_CORE_BINARY_WAVE, _EARLIER_CORE_BINARY_WAVE = (
    "${{ " + lost + " && needs.sdk-core-binary-wave.outputs.artifact_id != '' && "
    "format('{{\"result\":\"success\",\"outputs\":{0}}}', toJSON(needs.sdk-core-binary-wave.outputs)) || "
    "toJSON(needs.sdk-core-binary-wave) }}"
    for lost in ("(needs.sdk-core-binary-wave.result == 'cancelled' || needs.sdk-core-binary-wave.result == 'abandoned')",
                 "needs.sdk-core-binary-wave.result == 'cancelled'"))


def _checkpoint_core_binary_workers(child):
    """Require the worker and both repeats to share one job name, plan and checkpoint selector."""
    for worker, needs in (("sdk-core-binary", ["sdk-core-binary-plan"]),
            *((name, ["sdk-core-binary-plan", selector]) for name, selector in _CORE_BINARY_REPEATS.items())):
        display = "sdk-core-binary-${{ matrix.target }}" if worker in _CORE_BINARY_REPEATS else "sdk-core-binary-common"
        if (child.get(worker, {}).get("name") != display
                or _checkpoint_needs(child, worker) != needs
                or any(name not in child for name in needs)
                or type(child[worker].get("env")) is not dict
                or child[worker]["env"].get("CODEX_AGENT_SDK_CHECKPOINT") != "${{ inputs.sdkCheckpoint }}"):
            raise ValueError("Core checkpoint changes its exact child selector path")


def _checkpoint_core_workflow_edges(raw, child_raw, collector, issuer, *, consumer="sdk-core-binary"):
    jobs, child = _checkpoint_workflow_jobs(raw), _checkpoint_workflow_jobs(child_raw)
    caller = "sdk-core-binary-wave"
    if issuer == "sdk-checkpoint-9":
        _checkpoint_edges(jobs, collector, issuer, "sdk-checkpoint-10", next_collector="sdk-collect-10")
    elif (collector, issuer) != ("sdk-collect-10", "sdk-checkpoint-10"):
        raise ValueError("Core checkpoint is outside its registered signing or forwarding route")
    _checkpoint_edges(jobs, "sdk-collect-10", "sdk-checkpoint-10", caller)
    if (jobs[caller].get("uses") != "./.github/workflows/sdk-core-binary-validation.yml"
            or type(jobs[caller].get("with")) is not dict
            or jobs[caller]["with"].get("sdkCheckpoint") != "${{ needs.sdk-checkpoint-10.outputs.checkpoint }}"):
        raise ValueError("Core checkpoint changes its exact caller selector path")
    _checkpoint_core_binary_workers(child)
    if consumer == "sdk-core-binary":
        pass  # Its complete wiring is the worker check above.
    elif consumer == "sdk-collect-11":
        if (consumer not in child or child[consumer].get("name", consumer) != consumer
                or _checkpoint_needs(child, consumer) != [
                    "sdk-core-binary-plan", "sdk-core-binary", *_CORE_BINARY_REPEATS]
                or type(child[consumer].get("env")) is not dict
                or child[consumer]["env"].get("CODEX_AGENT_SDK_CHECKPOINT") != "${{ inputs.sdkCheckpoint }}"):
            raise ValueError("Core collector changes its exact child selector or worker needs")
    elif consumer == "sdk-checkpoint-11":
        _checkpoint_edges(child, "sdk-collect-11", consumer, "sdk-core-binary-result")
        if (type(child[consumer].get("with")) is not dict
                or child[consumer]["with"].get("sdk-preceding-checkpoint") != "${{ inputs.sdkCheckpoint }}"
                or child[consumer]["with"].get("sdk-checkpoint") != "${{ needs.sdk-collect-11.outputs.checkpoint_inputs || '{}' }}"
                or _checkpoint_needs(child, "sdk-core-binary-result") !=
                   ["sdk-core-binary-plan", "sdk-core-binary", "sdk-collect-11", "sdk-checkpoint-11", *_CORE_BINARY_REPEATS]):
            raise ValueError("Nested checkpoint changes its exact collector or preceding selector")
    else:
        raise ValueError("Unregistered Core checkpoint consumer")
    return sha256_bytes(raw), sha256_bytes(child_raw)


def _checkpoint_core_package_edges(raw, binary_raw, package_raw, source_job, *, consumer="sdk-core-package"):
    if source_job not in {"product-validation / sdk-collect-9", "product-validation / sdk-collect-10",
                         "product-validation / sdk-core-binary-wave / sdk-collect-11"}:
        raise ValueError("Core package checkpoint is outside its registered preceding routes")
    collector = "sdk-collect-9" if source_job == "product-validation / sdk-collect-9" else "sdk-collect-10"
    issuer = "sdk-checkpoint-9" if collector == "sdk-collect-9" else "sdk-checkpoint-10"
    parent_sha, binary_sha = _checkpoint_core_workflow_edges(raw, binary_raw, collector, issuer,
                                                            consumer="sdk-checkpoint-11")
    jobs = _checkpoint_workflow_jobs(raw)
    binary, outputs = _checkpoint_workflow_control(binary_raw)
    package = _checkpoint_workflow_jobs(package_raw)
    caller, result = "sdk-core-package-wave", "sdk-core-binary-result"
    if (caller not in jobs or "sdk-core-binary-wave" not in _checkpoint_needs(jobs, caller)
            or jobs[caller].get("uses") != "./.github/workflows/sdk-core-package-validation.yml"
            or type(jobs[caller].get("with")) is not dict
            or jobs[caller]["with"].get("binaryWave") not in (_CORE_BINARY_WAVE, _EARLIER_CORE_BINARY_WAVE)
            or outputs.get("checkpoint", {}).get("value") != "${{ jobs.sdk-core-binary-result.outputs.checkpoint }}"
            or type(binary[result].get("outputs")) is not dict
            or binary[result]["outputs"].get("checkpoint") != "${{ steps.result.outputs.checkpoint }}"
            or package.get("sdk-core-package", {}).get("name") != "sdk-core-package-common"
            or type(package["sdk-core-package"].get("env")) is not dict
            or package["sdk-core-package"]["env"].get("CODEX_AGENT_SDK_CHECKPOINT") !=
               "${{ fromJSON(inputs.binaryWave).outputs.checkpoint }}"):
        raise ValueError("Core package changes its exact reusable result/consumer selector path")
    if consumer == "sdk-collect-12":
        fields = package.get(consumer, {})
        if (fields.get("name", consumer) != consumer
                or consumer not in package or _checkpoint_needs(package, consumer) != ["sdk-core-package"]
                or type(fields.get("env")) is not dict
                or fields["env"].get("CODEX_AGENT_SDK_CHECKPOINT") !=
                   "${{ fromJSON(inputs.binaryWave).outputs.checkpoint }}"):
            raise ValueError("Core package collector changes its exact child selector or worker needs")
    elif consumer != "sdk-core-package":
        raise ValueError("Unregistered Core package checkpoint consumer")
    return parent_sha, binary_sha, sha256_bytes(package_raw)


_CORE14_COLLECTOR = "product-validation / sdk-core-metadata-wave / sdk-collect-14"
_CORE14_WORKFLOW = CHECKPOINT_ROUTES[_CORE14_COLLECTOR].workflow_path
_CORE14_JOBS = {
    name: route
    for route in CHECKPOINT_ROUTES.values()
    if route.wave in {15, 16, 17}
    for name in ((route.workers, route.collector) if route.wave != 17 else (route.collector,))
}


def _checkpoint_core14_edges(raw, metadata_raw, android_raw, job):
    """One direct result selector from the approved metadata child to each downstream job."""
    parent = _checkpoint_workflow_jobs(raw)
    metadata, outputs = _checkpoint_workflow_control(metadata_raw)
    android = _checkpoint_workflow_jobs(android_raw)
    route = _CORE14_JOBS[job]
    result, collector, signer = "sdk-core-metadata-result", "sdk-collect-14", "sdk-checkpoint-14"
    _checkpoint_edges(metadata, collector, signer, result)
    if (
        parent.get("sdk-core-metadata-wave", {}).get("uses") != "./" + _CORE14_WORKFLOW
        or _checkpoint_needs(metadata, signer) != [collector]
        or _checkpoint_needs(metadata, result)
        != ["sdk-core-metadata-plan", "sdk-core-metadata", collector, signer]
        or metadata[signer].get("with")
        != {"sdk-checkpoint": "${{ needs.sdk-collect-14.outputs.checkpoint_inputs || '{}' }}"}
        or type(metadata[result].get("outputs")) is not dict
        or metadata[result]["outputs"].get("checkpoint") != "${{ steps.result.outputs.checkpoint }}"
        or outputs.get("checkpoint", {}).get("value")
        != "${{ jobs.sdk-core-metadata-result.outputs.checkpoint }}"
    ):
        raise ValueError("Core14 checkpoint changes its protected collector, signer or result")
    caller = parent.get(route.parent, {})
    # The binary key is ready at 14. The package key depends on wave 15,
    # so require a target-expanded display and leave key checks to election.
    display = {
        "sdk-android-binary": "sdk-android-binary-android",
        "sdk-android-package": "sdk-android-package-${{ matrix.target }}",
    }.get(job, job)
    fields = android.get(job, {})
    if (
        caller.get("uses") != "./" + route.workflow_path
        or "sdk-core-metadata-wave" not in _checkpoint_needs(parent, route.parent)
        or type(caller.get("with")) is not dict
        or caller["with"].get("metadataWave") != "${{ toJSON(needs.sdk-core-metadata-wave) }}"
        or fields.get("name", job) != display
        or type(fields.get("env")) is not dict
        or fields["env"].get("CODEX_AGENT_SDK_CHECKPOINT")
        != "${{ vars.SDK_CHECKPOINT_14_UNAVAILABLE != 'true' && fromJSON(inputs.metadataWave).outputs.checkpoint || '' }}"
        or job == route.collector
        and route.workers not in _checkpoint_needs(android, job)
    ):
        raise ValueError("Core14 checkpoint changes its direct Android consumer or selector")
    return tuple(sha256_bytes(value) for value in (raw, metadata_raw, android_raw))


def _require_core14_coverage(custody):
    envelope = custody["envelope"]
    controls = envelope["completion"]["controls"]
    phases = _records(envelope["recipe"]["completedPhases"], "Signed Core14 phases")
    admitted = _records(
        controls["runtime-state/reuse-wave-request.json"]["availableObjects"], "Core14 inputs"
    )
    results = _records(controls["runtime-state/reuse-wave-result.json"]["phases"], "Core14 outputs")
    for key in PHASE_INSTANCE_IDS:
        if key.product != "sdk" or key.component != "sdk-core":
            continue
        if (
            key not in phases
            or key not in admitted
            or key not in results
            or results[key].get("state") not in {"retained", "reused"}
            or any(
                require_sha256(phases[key].get(name), "Signed Core14 " + name) != other[key].get(name)
                for name in OBJECT
                for other in (admitted, results)
            )
        ):
            raise ValueError("Core14 checkpoint lacks the exact full Core closure")


_ANDROID_VALIDATION_COLLECTOR = "product-validation / sdk-android-validation-result / sdk-collect-17"
_ANDROID_METADATA_COLLECTOR = "product-validation / sdk-android-metadata-result / sdk-collect-18"
_ANDROID_CHECKPOINT_WORKFLOWS = (".github/workflows/sdk-android-validation.yml",
                                 ".github/workflows/sdk-android-metadata-validation.yml")


def _checkpoint_android_workflow_edges(raw, validation_raw, metadata_raw):
    """The literal nested 17 -> result -> worker/collector -> 18 route only."""
    parent = _checkpoint_workflow_jobs(raw)
    validation, validation_outputs = _checkpoint_workflow_control(validation_raw)
    metadata, metadata_outputs = _checkpoint_workflow_control(metadata_raw)
    for jobs, outputs, wave, stage in ((validation, validation_outputs, 17, "validation"),
                                       (metadata, metadata_outputs, 18, "metadata")):
        worker, collector, issuer, result = (f"sdk-android-{stage}", f"sdk-collect-{wave}",
                                            f"sdk-checkpoint-{wave}", f"sdk-android-{stage}-result")
        _checkpoint_edges(jobs, collector, issuer, result)
        if (jobs.get(worker, {}).get("name") != worker + "-android"
                or jobs[collector].get("name", collector) != collector
                or _checkpoint_needs(jobs, collector) != [worker]
                or _checkpoint_needs(jobs, result) != [worker, collector, issuer]
                or type(jobs[issuer].get("with")) is not dict
                or jobs[issuer]["with"].get("sdk-checkpoint") !=
                   "${{ needs." + collector + ".outputs.checkpoint_inputs || '{}' }}"
                or type(jobs[result].get("outputs")) is not dict
                or jobs[result]["outputs"].get("checkpoint") != "${{ steps.result.outputs.checkpoint }}"
                or outputs.get("checkpoint", {}).get("value") !=
                   "${{ jobs." + result + ".outputs.checkpoint }}"):
            raise ValueError("Android checkpoint changes its exact worker/collector/result route")
    # The metadata child's established filename includes '-validation'.
    caller = "sdk-android-metadata-result"
    selector = "${{ fromJSON(inputs.validationWave).outputs.checkpoint }}"
    if (parent.get("sdk-android-validation-result", {}).get("uses") != "./" + _ANDROID_CHECKPOINT_WORKFLOWS[0]
            or parent.get(caller, {}).get("uses") != "./" + _ANDROID_CHECKPOINT_WORKFLOWS[1]
            or "sdk-android-validation-result" not in _checkpoint_needs(parent, caller)
            or type(parent[caller].get("with")) is not dict
            or parent[caller]["with"].get("validationWave") != "${{ toJSON(needs.sdk-android-validation-result) }}"
            or metadata["sdk-checkpoint-18"]["with"].get("sdk-preceding-checkpoint") != selector
            or any(type(metadata[name].get("env")) is not dict
                   or metadata[name]["env"].get("CODEX_AGENT_SDK_CHECKPOINT") != selector
                   for name in ("sdk-android-metadata", "sdk-collect-18"))):
        raise ValueError("Android checkpoint changes its exact parent/child forwarding selector")
    return tuple(sha256_bytes(value) for value in (raw, validation_raw, metadata_raw))


def _checkpoint_final_workflow_edges(raw, validation_raw, metadata_raw, *, job, parity_raw=None):
    """Only the wired C18 -> result -> completion -> parity/catalog edges."""
    _checkpoint_android_workflow_edges(raw, validation_raw, metadata_raw)
    jobs = _checkpoint_workflow_jobs(raw)
    completion = jobs.get("sdk-completion", {})
    if ("sdk-android-metadata-result" not in _checkpoint_needs(jobs, "sdk-completion")
            or completion.get("name", "sdk-completion") != "sdk-completion"
            or type(completion.get("env")) is not dict
            or completion["env"].get("SDK_CHECKPOINT") != "${{ needs.sdk-android-metadata-result.outputs.checkpoint }}"
            or type(completion.get("outputs")) is not dict
            or completion["outputs"].get("checkpoint") != "${{ steps.parent.outputs.checkpoint }}"):
        raise ValueError("Final checkpoint changes its exact completion forwarding edge")
    if job == "sdk-catalog":
        catalog = jobs.get(job, {})
        if ("sdk-completion" not in _checkpoint_needs(jobs, job)
                or catalog.get("name", job) != job or type(catalog.get("env")) is not dict
                or catalog["env"].get("SDK_CHECKPOINT") != "${{ needs.sdk-completion.outputs.checkpoint }}"):
            raise ValueError("Final checkpoint changes its exact catalog forwarding edge")
    elif job == "sdk-parity":
        caller = jobs.get(job, {})
        child = _checkpoint_workflow_jobs(parity_raw).get(job, {})
        if ("sdk-completion" not in _checkpoint_needs(jobs, job)
                or caller.get("uses") != "./.github/workflows/sdk-binding-parity.yml"
                or type(caller.get("with")) is not dict
                or caller["with"].get("sdkOutputs") != "${{ toJSON(fromJSON(inputs.fullReuseAcceptanceOnly && toJSON(needs.sdk-completion-full-reuse) || toJSON(needs.sdk-completion)).outputs) }}"
                or child.get("name", job) != job or type(child.get("env")) is not dict
                or child["env"].get("SDK_CHECKPOINT") != "${{ fromJSON(inputs.sdkOutputs).checkpoint }}"):
            raise ValueError("Final checkpoint changes its exact parity forwarding edge")
    elif job != "sdk-completion":
        raise ValueError("Unregistered final checkpoint consumer")
    return tuple(sha256_bytes(value) for value in (raw, validation_raw, metadata_raw,
                                                  *((parity_raw,) if parity_raw is not None else ())))


def _checkpoint_ready_key(custody, instance, *, required=True):
    """The signed state's key of the one worker it elected; GitHub appends it to a literal matrix job name."""
    phases = _records(custody["envelope"]["completion"]["controls"]
                      ["runtime-state/reuse-wave-result.json"]["phases"], "Signed checkpoint result")
    row = phases.get(instance)
    if (row is None or row.get("state") != "build"
            or row.get("receiptSha256") is not None or row.get("objectSha256") is not None):
        if not required:
            return None  # Only the plain name can then match; an absent job still fails below.
        raise ValueError("Checkpoint lacks its unique ready worker key: " + "-".join(
            (instance.component, instance.phase, instance.target)))
    return require_sha256(row.get("buildKey"), "Signed checkpoint worker build key")


def _android_checkpoint_metadata_key(custody):
    return _checkpoint_ready_key(custody, PhaseInstanceId("sdk", "sdk-android", "metadata", "android"))


def _android_checkpoint_forwarders(custody, observation, current, policy, token, *, metadata_worker, live_producer):
    """Observe exact successful child jobs between the signer and current role."""
    import product_reuse as products
    from datetime import datetime
    from products.inventory import require_integer
    source = custody["envelope"]["recipe"]["source"]
    previous = custody["transport"]["checkpointIssuerJob"]
    used = {previous["id"], source["jobId"], current["id"]}
    roles = [("product-validation / sdk-android-validation-result / sdk-android-validation-result",
              _ANDROID_CHECKPOINT_WORKFLOWS[0], None)]
    if metadata_worker:
        roles.append(("product-validation / sdk-android-metadata-result / sdk-android-metadata-android",
                      _ANDROID_CHECKPOINT_WORKFLOWS[1], _android_checkpoint_metadata_key(custody)))
    def when(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    for name, path, key in roles:
        observed = products._observe_ci_producer_jobs({"forwarder": live_producer},
            jobs_by_phase={"forwarder": name}, token=token, _fresh_observation=observation,
            **({"build_keys_by_phase": {"forwarder": key}} if key is not None else {}),
            trusted_workflows_by_phase={"forwarder": {"path": path, "sha": policy["collectorWorkflowSha"]}})[0]
        jobs = products._matching_ci_jobs(observed["jobs"], name, expected_build_key=key)
        if len(jobs) != 1:
            raise ValueError("Android checkpoint forwarder is missing or ambiguous")
        forwarder = jobs[0]
        require_integer(forwarder.get("id"), "Android checkpoint forwarder ID", 1)
        if (forwarder["id"] in used or when(forwarder["started_at"]) < when(previous["completed_at"])
                or when(current["started_at"]) < when(forwarder["completed_at"])):
            raise ValueError("Android checkpoint forwarder does not precede its exact current consumer")
        used.add(forwarder["id"])
        previous = forwarder
    return previous, used


_CHECKPOINT_CONSUMER = object()


class _CheckpointConsumer:
    """One authenticated subject and actual next-job witness, scoped to this CLI."""
    __slots__ = ("_active", "_consumer", "_subject", "_source_artifact", "observation", "_token", "_originals",
                 "_workflow", "_bootstrap", "_next_source", "_validated")

    def __init__(self, consumer, custody, observation, token, workflow, seal, *, bootstrap=None, next_source=None):
        if seal is not _CHECKPOINT_CONSUMER:
            raise ValueError("Checkpoint consumer requires private native and needs authentication")
        self._active, self._consumer = True, canonical_json_bytes(consumer)
        self._subject = canonical_json_bytes(custody["envelope"])
        self._source_artifact = canonical_json_bytes(custody["sourceArtifact"])
        self.observation, self._token, self._originals = observation, token, {}
        self._workflow = workflow
        self._bootstrap, self._next_source = canonical_json_bytes(bootstrap), canonical_json_bytes(next_source)
        self._validated = None

    def check(self, *, consumer=None, token=None):
        if not self._active or self.observation._raw is None:
            raise ValueError("Checkpoint consumer witness is closed")
        if consumer is not None and canonical_json_bytes(consumer) != self._consumer:
            raise ValueError("Checkpoint witness belongs to another consumer")
        if token is not None and token != self._token:
            raise ValueError("Checkpoint witness belongs to another observation token")

    def match(self, spec, proof, arguments, consumer_revision, token):
        self.check(token=token)
        envelope = load_canonical_json_bytes(self._subject)
        consumer = load_canonical_json_bytes(self._consumer)
        if (spec != envelope["recipe"] or proof != envelope["completion"]
                or arguments["signer_commit"] != envelope["issuerCommit"]
                or consumer_revision != consumer["producer"]["commit"]):
            raise ValueError("Checkpoint semantics differ from its exact authenticated subject/consumer")

    def bootstrap(self):
        self.check()
        return load_canonical_json_bytes(self._bootstrap)

    def inherit(self, spec, prior):
        self.check()
        envelope = load_canonical_json_bytes(self._subject)
        source = load_canonical_json_bytes(self._next_source)
        if (self._validated != sha256_bytes(canonical_json_bytes(prior))
                or source is None or spec["source"] != source or "reuseCompletion" in spec
                or "reuseCompletionProofSha256" in spec
                or spec["parent"] != envelope["recipe"]["parent"]
                or spec["parentProofSha256"] != envelope["recipe"]["parentProofSha256"]
                or prior.get("extension") != {"spec": envelope["recipe"], "proof": envelope["completion"]}):
            raise ValueError("Checkpoint inheritance changes its authenticated inner proof or next source")

    def validate(self, *, root, revision, frozen, consumer_revision, token, requalification_baseline=None):
        self.check(token=token)
        envelope = load_canonical_json_bytes(self._subject)
        result = validate_extension(envelope["recipe"], envelope["completion"],
            {"signer_commit": envelope["issuerCommit"]}, root=root, revision=revision,
            frozen=frozen, consumer_revision=consumer_revision, token=token, _checkpoint=self,
            **({"requalification_baseline": requalification_baseline}
               if requalification_baseline is not None else {}))
        self._validated = sha256_bytes(canonical_json_bytes(result))
        return result

    def source(self):
        self.check()
        envelope = load_canonical_json_bytes(self._subject)
        return load_canonical_json_bytes(self._source_artifact), [], envelope["completion"]["source"]

    def original(self, original, receipt, locator, token):
        self.check(token=token)
        key = canonical_json_bytes([original, receipt, locator])
        if key not in self._originals:
            consumer = load_canonical_json_bytes(self._consumer)
            source = load_canonical_json_bytes(self._subject)["recipe"]["source"]["producer"]
            # Only same-run CI consumers may share a collector observation.
            # Portable issuers and other runs use their authenticated locator.
            fresh = (consumer["kind"] == "ci" and receipt["producer"] == source
                     and dict(source, runAttempt=consumer["producer"]["runAttempt"]) == consumer["producer"])
            result = observe_original(original, receipt, token,
                **({"_fresh_observation": self.observation} if fresh else {"native_locator": locator}))
            if result[2] != locator:
                raise ValueError("Checkpoint original differs from its exact native locator")
            self._originals[key] = canonical_json_bytes(list(result))
        return load_canonical_json_bytes(self._originals[key])


def checkpoint_selection(policy, output):
    """A no-op may name only the exact declared bootstrap; every other value fails."""
    import reuse_qualification as native
    validate_checkpoint_owner(policy)
    if type(output) is not dict:
        raise ValueError("Checkpoint output must be an explicit selector")
    if output.get("kind") == "existing-sdk-completion":
        if output != {"kind": "existing-sdk-completion", "native": policy["bootstrap"],
                      "subjectSha256": policy["bootstrapProofSha256"]}:
            raise ValueError("Unchanged checkpoint selector changes its approved bootstrap")
        return None
    require_exact_keys(output, {"kind", "source", "native", "subjectSha256"}, "Checkpoint consumer selector")
    if output["kind"] != "sdk-checkpoint":
        raise ValueError("Unsupported explicit checkpoint selector")
    require_sha256(output["subjectSha256"], "Expected native checkpoint subject")
    arguments = native._native_pin_arguments(output["native"])
    identity = checkpoint_archive_identity(policy, output["source"], **{name: arguments[name]
        for name in ("signer_commit", "source_commit", "run_id", "run_attempt")})
    return arguments, identity


def _require_retained_job(observation, original):
    """The current projection must preserve the successful execution, not its numeric ID."""
    import product_reuse as products
    copies = products._matching_ci_jobs(observation["jobs"], original["name"])
    if (len(copies) != 1 or copies[0].get("run_attempt") != observation["run"]["run_attempt"]
            or any(copies[0].get(field) != original[field] for field in (
                "run_id", "head_sha", "status", "conclusion", "started_at", "completed_at"))):
        raise ValueError("A retained checkpoint job changed or failed")


@contextmanager
def checkpoint_consumer(policy, output, work, *, root, consumer, job, token, _next_source=None, _observation=None):
    """Native custody plus actual approved workflow edges; semantic gates follow."""
    import product_reuse as products
    import reuse_qualification as native
    from contextlib import ExitStack
    import producer_scope
    from datetime import datetime
    from products.inventory import git_regular_blob_bytes, require_integer
    policy, output, consumer = (load_canonical_json_bytes(canonical_json_bytes(value))
                               for value in (policy, output, consumer))
    selection = checkpoint_selection(policy, output)
    c14 = _CORE14_JOBS.get(job) if _next_source is None else None
    if selection is None:
        if c14 is not None:
            raise ValueError('Core14 selector must be a live signed checkpoint')
        yield None
        return
    arguments, identity = selection
    source = output["source"]
    require_exact_keys(consumer, {"kind", "producer"}, "Checkpoint consumer")
    live = validate_producer(consumer["producer"])
    products._same_run_state_consumer(consumer, identity["producer"])
    if live != source["producer"]:
        if (live["runAttempt"] > 51 or producer_scope.current_pull_request(os.environ) != live["pullRequest"]
                or any(os.environ.get(key) != str(live[field]) for key, field in (
                    ("GITHUB_RUN_ID", "runId"), ("GITHUB_RUN_ATTEMPT", "runAttempt"),
                    ("GITHUB_REPOSITORY", "repository"), ("GITHUB_SHA", "commit")))):
            raise ValueError("Checkpoint current consumer edge differs from the live CI attempt")
    wired_job = job  # The workflow edge is checked for the job that really runs.
    if _next_source is None:
        job = _CHECKPOINT_REPEATS.get(job, job)
    # ponytail: register actual wired edges only; cross-workflow forwarding follows
    # its own literal caller/child evidence, never numeric wave ordering.
    next_collector = None
    android = job in {"sdk-android-metadata", "sdk-collect-18", "sdk-checkpoint-18"}
    final = job in {"sdk-completion", "sdk-parity", "sdk-catalog"} and _next_source is None
    current_name = "product-validation / sdk-sdk-ios-metadata-ios"
    package = job in {"sdk-core-package", "sdk-collect-12"} and _next_source is None
    nested = job == "sdk-checkpoint-11" and _next_source is not None
    collecting = job in {"sdk-collect-10", "sdk-collect-11", "sdk-collect-12"} and _next_source is None
    core = job in {"sdk-core-binary", "sdk-collect-11"} and _next_source is None or nested or package
    binary_collector = "product-validation / sdk-core-binary-wave / sdk-collect-11"
    if c14:
        if source["jobName"] != _CORE14_COLLECTOR or _CORE14_COLLECTOR not in policy["collectors"]:
            raise ValueError("Core14 checkpoint requires its approved metadata collector")
        current_name = (c14.collector_job if job == c14.collector else
                        f"product-validation / {c14.parent} / {job}-android")
    elif final:
        if (source["jobName"] != _ANDROID_METADATA_COLLECTOR
                or _ANDROID_METADATA_COLLECTOR not in policy["collectors"]):
            raise ValueError("Final checkpoint requires its exact approved Android18 collector")
        current_name = "product-validation / " + ("sdk-parity / sdk-parity" if job == "sdk-parity" else job)
    elif android:
        if (source["jobName"] != _ANDROID_VALIDATION_COLLECTOR
                or not {_ANDROID_VALIDATION_COLLECTOR, _ANDROID_METADATA_COLLECTOR} <= set(policy["collectors"])
                or (job == "sdk-checkpoint-18") != (_next_source is not None)):
            raise ValueError("Android checkpoint is outside its registered 17 to 18 edge")
        current_name = (_ANDROID_METADATA_COLLECTOR if job == "sdk-collect-18" else
                        "product-validation / sdk-android-metadata-result / sdk-android-metadata-android")
    elif core:
        allowed = {"product-validation / sdk-collect-9", "product-validation / sdk-collect-10"}
        if package:
            allowed.add(binary_collector)
        if (source["jobName"] not in allowed
                or "product-validation / sdk-collect-10" not in policy["collectors"]
                or (nested or package or collecting) and binary_collector not in policy["collectors"]
                or package and collecting and _CORE_PACKAGE_COLLECTOR not in policy["collectors"]):
            raise ValueError("Core checkpoint requires its registered signer/forwarder")
        current_name = ("product-validation / sdk-core-package-wave / sdk-core-package-common" if package
                        else "product-validation / sdk-core-binary-wave / sdk-core-binary-common")
        if collecting:
            current_name = _CORE_PACKAGE_COLLECTOR if package else binary_collector
    elif collecting:
        if "product-validation / sdk-collect-10" not in policy["collectors"]:
            raise ValueError("Checkpoint requires its registered following collector")
        current_name = "product-validation / sdk-collect-10"
    if _next_source is not None:
        _next_source = load_canonical_json_bytes(canonical_json_bytes(_next_source))
        next_identity = checkpoint_archive_identity(policy, _next_source,
            signer_commit=policy["issuerCommit"], source_commit=source["producer"]["commit"],
            run_id=source["producer"]["runId"], run_attempt=live["runAttempt"])
        products._same_run_state_consumer(consumer, _next_source["producer"])
        expected_source = (_ANDROID_METADATA_COLLECTOR if android else
                           binary_collector if nested else "product-validation / sdk-collect-10")
        if (job not in {"sdk-checkpoint-10", "sdk-checkpoint-11", "sdk-checkpoint-18"} or _next_source["jobName"] != expected_source
                or _next_source["producer"]["runAttempt"] < identity["producer"]["runAttempt"]):
            raise ValueError("Checkpoint predecessor is outside its registered next issuer edge")
        next_collector, current_name = expected_source.rsplit(" / ", 1)[1], next_identity["jobName"]
    if (not c14 and not core and not android and not final and (source["jobName"] != "product-validation / sdk-collect-9"
            or next_collector is None and job not in {"sdk-ios-metadata", "sdk-collect-10"})
            or consumer["kind"] != "ci"):
        raise ValueError("Checkpoint is outside its registered current consumer edge")
    native._ensure_native_issuer_commit(root, policy["collectorWorkflowSha"], token)
    workflow = git_regular_blob_bytes(root, policy["collectorWorkflowSha"],
        ".github/workflows/product-validation.yml", max_bytes=1024 * 1024)
    child_paths = []
    if c14:
        child_paths.extend((_CORE14_WORKFLOW, c14.workflow_path))
        child_bytes = [git_regular_blob_bytes(root, policy["collectorWorkflowSha"], path,
                       max_bytes=1024 * 1024) for path in child_paths]
        workflow_sha = _checkpoint_core14_edges(workflow, *child_bytes, job)
    elif final:
        child_paths.extend(_ANDROID_CHECKPOINT_WORKFLOWS)
        child_bytes = [git_regular_blob_bytes(root, policy["collectorWorkflowSha"], path,
                       max_bytes=1024 * 1024) for path in child_paths]
        parity_raw = None
        if job == "sdk-parity":
            child_paths.append(".github/workflows/sdk-binding-parity.yml")
            parity_raw = git_regular_blob_bytes(root, policy["collectorWorkflowSha"], child_paths[-1],
                                                max_bytes=1024 * 1024)
        workflow_sha = _checkpoint_final_workflow_edges(workflow, *child_bytes, job=job, parity_raw=parity_raw)
    elif android:
        child_paths.extend(_ANDROID_CHECKPOINT_WORKFLOWS)
        child_bytes = [git_regular_blob_bytes(root, policy["collectorWorkflowSha"], path,
                       max_bytes=1024 * 1024) for path in child_paths]
        workflow_sha = _checkpoint_android_workflow_edges(workflow, *child_bytes)
    elif core:
        child_path = ".github/workflows/sdk-core-binary-validation.yml"
        child = git_regular_blob_bytes(root, policy["collectorWorkflowSha"], child_path, max_bytes=1024 * 1024)
        child_paths.append(child_path)
        if package:
            package_path = ".github/workflows/sdk-core-package-validation.yml"
            package_child = git_regular_blob_bytes(root, policy["collectorWorkflowSha"], package_path, max_bytes=1024 * 1024)
            child_paths.append(package_path)
            workflow_sha = _checkpoint_core_package_edges(workflow, child, package_child, source["jobName"], consumer=job)
        else:
            collector_job = source["jobName"].rsplit(" / ", 1)[1]
            workflow_sha = _checkpoint_core_workflow_edges(workflow, child, collector_job,
                "sdk-checkpoint-" + str(_COLLECTED_WAVES[source["jobName"]]), consumer=job)
    else:
        workflow_sha = _checkpoint_workflow_edges(workflow, "sdk-collect-9", "sdk-checkpoint-9", wired_job,
                                                   next_collector=next_collector)
        if collecting:
            fields = _checkpoint_workflow_jobs(workflow)[job]
            if (fields.get("name", job) != job or type(fields.get("env")) is not dict
                    or fields["env"].get("CODEX_AGENT_SDK_CHECKPOINT") != "${{ needs.sdk-checkpoint-9.outputs.checkpoint }}"):
                raise ValueError("Collector checkpoint changes its exact preceding selector")
    # Keep the collector, protected issuer and active job in their own attempts.
    with ExitStack() as stack:
        snapshots = {}
        if _observation is not None:
            supplied = (_next_source or source)["producer"]
            products._fresh_ci_observation_values(_observation, supplied, token)
            snapshots[supplied["runAttempt"]] = _observation

        def observe(producer):
            key = producer["runAttempt"]
            if key not in snapshots:
                snapshots[key] = stack.enter_context(products._fresh_ci_observation(producer, token))
            return snapshots[key]

        observation = observe(source["producer"])
        custody = _fetch_checkpoint_envelope(policy, source, arguments, identity, work, token, observation)
        if custody["subjectSha256"] != output["subjectSha256"]:
            raise ValueError("Checkpoint selector changes its exact native subject")
        if c14:
            _require_core14_coverage(custody)
        if final:
            controls = custody["envelope"]["completion"]["controls"]
            products._validate_reuse_result(controls["runtime-state/reuse-wave-result.json"],
                                            tuple(PHASE_INSTANCE_IDS), require_complete=True)
            available = _records(controls["runtime-state/reuse-wave-request.json"]["availableObjects"],
                                 "Final checkpoint objects")
            if set(available) != set(PHASE_INSTANCE_IDS):
                raise ValueError("Final checkpoint lacks its complete current phase closure")
        active = observe(live)
        fresh = products._fresh_ci_observation_values(active, live, token)
        if live != source["producer"]:
            run = fresh["run"]
            if (run.get("id") != live["runId"] or run.get("run_attempt") != live["runAttempt"]
                    or run.get("path") != live["workflowPath"] or run.get("event") != live["event"]
                    or run.get("status") != "in_progress" or not run.get("run_started_at")
                    or not products.run_matches_pr(run, live["pullRequest"])
                    or any(run.get(key, {}).get("full_name") != live["repository"]
                           or run[key].get("fork") is not False for key in ("repository", "head_repository"))):
                raise ValueError("Checkpoint retry differs from the live run")
            for name, sha in ((native.ISSUER_WORKFLOW, policy["issuerCommit"]),
                              (".github/workflows/product-validation.yml", policy["collectorWorkflowSha"])):
                products._require_ci_workflow_reference(run, f"{native.REPOSITORY}/{name}@{sha}", sha)
            original = products._fresh_ci_observation_values(observation, source["producer"], token)
            collector, = products._matching_ci_jobs(original["jobs"], source["jobName"])
            issuer = custody["transport"]["checkpointIssuerJob"]
            collector_path = identity["collectorWorkflow"].split("@")[0].removeprefix(native.REPOSITORY + "/")
            for role, origin, path, sha in (
                    (collector, source["producer"], collector_path, policy["collectorWorkflowSha"]),
                    (issuer, identity["producer"], native.ISSUER_WORKFLOW, policy["issuerCommit"])):
                _require_retained_job(fresh, role)
                verified = _carried_job(live, origin, role["name"], path, sha, token, observation=active)
                actual, = products._matching_ci_jobs(verified["jobs"], role["name"])
                if actual["id"] != role["id"]:
                    raise ValueError("Retained checkpoint job is not the authenticated execution")
        for child_path in child_paths:
            products._require_ci_workflow_reference(fresh["run"],
                f"{native.REPOSITORY}/{child_path}@{policy['collectorWorkflowSha']}", policy["collectorWorkflowSha"])
        # These four matrix jobs have a literal name, so GitHub lists each as "<name> (<build key>...".
        worker = {"sdk-core-binary": ("sdk-core", "binary", "common"),
                  "sdk-core-package": ("sdk-core", "package", "common"),
                  "sdk-android-binary": ("sdk-android", "binary", "android"),
                  "sdk-android-metadata": ("sdk-android", "metadata", "android")}.get(job)
        expected_key = (None if worker is None or _next_source is not None
                        else _checkpoint_ready_key(custody, PhaseInstanceId("sdk", *worker),
                                                   required=android or bool(c14)))
        matches = products._matching_ci_jobs(fresh["jobs"], current_name, expected_build_key=expected_key)
        if len(matches) != 1:
            raise ValueError("Checkpoint consumer job is missing or ambiguous")
        current, issuer = matches[0], custody["transport"]["checkpointIssuerJob"]
        require_integer(current.get("id"), "Checkpoint consumer job ID", 1)
        if live != source["producer"] and (current.get("run_attempt") != live["runAttempt"]
                or datetime.fromisoformat(current["started_at"].replace("Z", "+00:00"))
                   < datetime.fromisoformat(run["run_started_at"].replace("Z", "+00:00"))):
            raise ValueError("Projected job cannot consume a checkpoint as a live execution")
        if (current["id"] in (issuer["id"], source["jobId"])
                or current.get("run_id") != source["producer"]["runId"]
                or current.get("head_sha") != fresh["run"]["head_sha"]
                or (current.get("status"), current.get("conclusion")) != ("in_progress", None)
                or datetime.fromisoformat(current["started_at"].replace("Z", "+00:00"))
                   < datetime.fromisoformat(issuer["completed_at"].replace("Z", "+00:00"))):
            raise ValueError("Checkpoint consumer is not the actual later current job")
        def when(value):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))

        used_ids = {issuer["id"], current["id"], source["jobId"]}
        previous = issuer

        def successful(name, workflow_path, workflow_commit):
            observed = products._observe_ci_producer_jobs({"forwarder": live},
                jobs_by_phase={"forwarder": name}, token=token, _fresh_observation=active,
                trusted_workflows_by_phase={"forwarder": {"path": workflow_path, "sha": workflow_commit}})
            matches = products._matching_ci_jobs(observed[0]["jobs"], name)
            if len(matches) != 1:
                raise ValueError("Core checkpoint forwarder is missing or ambiguous")
            result = matches[0]
            require_integer(result.get("id"), "Checkpoint forwarder ID", 1)
            if (result["id"] in used_ids or when(result["started_at"]) < when(previous["completed_at"])
                    or when(current["started_at"]) < when(result["completed_at"])):
                raise ValueError("Core checkpoint forwarder does not join the actual signer and consumer")
            used_ids.add(result["id"])
            return result

        if c14:
            previous = successful("product-validation / sdk-core-metadata-wave / sdk-core-metadata-result",
                                  _CORE14_WORKFLOW, policy["collectorWorkflowSha"])
        if final:
            previous = successful("product-validation / sdk-android-metadata-result / sdk-android-metadata-result",
                _ANDROID_CHECKPOINT_WORKFLOWS[1], policy["collectorWorkflowSha"])
            if job != "sdk-completion":
                previous = successful("product-validation / sdk-completion",
                    ".github/workflows/product-validation.yml", policy["collectorWorkflowSha"])
        if android:
            previous, android_ids = _android_checkpoint_forwarders(custody, active, current, policy, token, live_producer=live,
                metadata_worker=job != "sdk-android-metadata")
            used_ids.update(android_ids)
        if core and source["jobName"] == "product-validation / sdk-collect-9":
            name = "product-validation / sdk-checkpoint-10 / completed-sdk-checkpoint"
            previous = successful(name, native.ISSUER_WORKFLOW, policy["issuerCommit"])
        if package:
            if source["jobName"] != binary_collector:
                matches = products._matching_ci_jobs(fresh["jobs"], binary_collector)
                if len(matches) != 1:
                    raise ValueError("Core checkpoint collection is missing or ambiguous")
                collected = matches[0]
                if (collected.get("status"), collected.get("conclusion")) == ("completed", "skipped"):
                    # The approved result step also checks the exact no-work needs
                    # and forwards its input unchanged; absence alone grants nothing.
                    for name in (binary_collector, "product-validation / sdk-core-binary-wave / sdk-core-binary-common"):
                        matches = products._matching_ci_jobs(fresh["jobs"], name)
                        if len(matches) != 1:
                            raise ValueError("Core no-work role is missing or ambiguous")
                        skipped = matches[0]
                        require_integer(skipped.get("id"), "Core skipped job ID", 1)
                        if (skipped["id"] in used_ids or skipped.get("run_id") != source["producer"]["runId"]
                                or skipped.get("head_sha") != fresh["run"]["head_sha"]
                                or (skipped.get("status"), skipped.get("conclusion")) != ("completed", "skipped")):
                            raise ValueError("Core no-work branch requires its exact skipped roles")
                        used_ids.add(skipped["id"])
                    previous = successful("product-validation / sdk-core-binary-wave / sdk-core-binary-plan",
                        ".github/workflows/sdk-core-binary-validation.yml", policy["collectorWorkflowSha"])
                else:
                    previous = successful(binary_collector, ".github/workflows/sdk-core-binary-validation.yml",
                                          policy["collectorWorkflowSha"])
                    previous = successful("product-validation / sdk-core-binary-wave / sdk-checkpoint-11 / completed-sdk-checkpoint",
                                          native.ISSUER_WORKFLOW, policy["issuerCommit"])
            successful("product-validation / sdk-core-binary-wave / sdk-core-binary-result",
                       ".github/workflows/sdk-core-binary-validation.yml", policy["collectorWorkflowSha"])
        if _next_source is not None:
            _, _, next_locator = observe_source(_next_source, token, _fresh_observation=observe(_next_source["producer"]))
            if (next_locator["job"]["id"] in used_ids
                    or android and datetime.fromisoformat(next_locator["job"]["started_at"].replace("Z", "+00:00"))
                       < datetime.fromisoformat(previous["completed_at"].replace("Z", "+00:00"))
                    or datetime.fromisoformat(next_locator["job"]["completed_at"].replace("Z", "+00:00"))
                       > datetime.fromisoformat(current["started_at"].replace("Z", "+00:00"))):
                raise ValueError("Next checkpoint collector must finish before its actual issuer")
        witness = _CheckpointConsumer(consumer, custody, observation, token,
            (policy["collectorWorkflowSha"], ".github/workflows/product-validation.yml", workflow_sha),
            _CHECKPOINT_CONSUMER, bootstrap=policy["bootstrap"], next_source=_next_source)
        try:
            yield witness
        finally:
            witness._active = False
            witness._originals.clear()



def validate_checkpoint_history(value):
    """Independent current-owner policy, never authority from an artifact."""
    import reuse_qualification as native
    value = load_canonical_json_bytes(canonical_json_bytes(value))
    require_exact_keys(value, {"schemaVersion", "kind", "consumerCommit", "currentOwner", "historicalPolicies"},
                       "Protected checkpoint history")
    if (type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["kind"] != "sdk-checkpoint-history"
            or len(canonical_json_bytes(value)) > LIMIT):
        raise ValueError("Unsupported or excessive protected checkpoint history")
    native._commit(value["consumerCommit"])
    current = validate_checkpoint_owner(value["currentOwner"])
    records = value["historicalPolicies"]
    if type(records) is not list:
        raise ValueError("Checkpoint history must be an explicit policy list")
    seen = set()
    for record in records:
        require_exact_keys(record, {"sha256", "policy"}, "Approved historical checkpoint owner")
        policy = validate_checkpoint_owner(record["policy"])
        digest = require_sha256(record["sha256"], "Historical checkpoint owner digest")
        if (len(canonical_json_bytes(policy)) > 16 * 1024
                or digest != sha256_bytes(canonical_json_bytes(policy)) or digest in seen):
            raise ValueError("Historical checkpoint owner is changed, repeated or excessive")
        seen.add(digest)
        # The original owner can have another bootstrap, issuer and publisher.
        # This consumer still needs the same independently admitted root parent.
        if any(policy[field] != current[field] for field in ("parent", "parentProofSha256")):
            raise ValueError("Historical checkpoint changes the independently admitted root parent")
    return value



def _current_checkpoint_baseline(spec, root, revision, token):
    """Current-key discovery hints only; native admission remains mandatory."""
    import reuse_qualification as native
    from products.inventory import tree_entries
    from products.registry import phase_instance_dependencies
    from products.selection import phase_inventory_paths
    _spec(spec)
    original = _inventory_revision(spec, root, token=token)
    before, after = (dict(tree_entries(root, commit)) for commit in (original, revision))
    changed = native._changed_inventory_paths(before, after)
    invalid = {instance for instance in PHASE_INSTANCE_IDS if phase_inventory_paths(changed, instance)}
    while True:
        extra = {instance for instance in PHASE_INSTANCE_IDS
                 if any(parent in invalid for parent in phase_instance_dependencies(instance))}
        if extra <= invalid:
            break
        invalid.update(extra)
    return {instance: {field: row[field] for field in IDENTITY + OBJECT}
            for instance, row in _records(spec["completedPhases"], "Baseline SDK tuples").items()
            if instance not in invalid}


def checkpoint_bootstrap_phases(pins, root, revision, token):
    """Tuples the independently pinned bootstrap still qualifies at this revision."""
    import reuse_qualification as native
    from products.inventory import git_regular_blob_bytes
    signer = pins["signerCommit"]
    native._ensure_native_issuer_commit(root, signer, token)
    spec = load_canonical_json_bytes(git_regular_blob_bytes(root, signer,
        native._sdk_completed_spec_path(root, signer), max_bytes=LIMIT))
    return _current_checkpoint_baseline(spec, root, revision, token)


def discover_historical_checkpoint(history, current_policy, *, root, consumer, token, _issuer_source=None,
                                   _artifact_listing=None):
    """Return untrusted locators plus one held ZIP; this never grants admission.

    The independent baseline determines which exact tuples must be preserved.
    The caller still enters historical_checkpoint_consumer and the normal
    current-key native factory, including all original-owner/job/window checks.
    """
    import io
    import re
    import stat
    import tempfile
    import zipfile
    import product_reuse as products
    import reuse_qualification as native
    from products.inventory import read_regular_file_bytes, require_integer
    history = validate_checkpoint_history(history)
    native.validate_completed_reuse_policy(current_policy)
    require_exact_keys(consumer, {"kind", "producer"}, "Historical discovery consumer")
    producer = validate_producer(consumer["producer"])
    if (consumer["kind"] != "ci" or producer["repository"] != native.REPOSITORY
            or producer["event"] != "pull_request" or producer["pullRequest"] not in OWNER_PULL_REQUESTS
            or producer["workflowPath"] != ".github/workflows/ci.yml"
            or history["consumerCommit"] != current_policy["consumerCommit"]
            or history["currentOwner"]["bootstrap"] != current_policy.get("sdkCompletion")):
        raise ValueError("Historical discovery differs from its approved current source")
    issuer_wave = None
    if _issuer_source is not None:
        _issuer_source = _collector_control_source(_issuer_source)
        issuer_wave = _COLLECTED_WAVES[_issuer_source["jobName"]]
        if _issuer_source["producer"] != producer or issuer_wave not in {4, 6, 7, 8, 17, 18}:
            raise ValueError("Checkpoint discovery changes its exact current issuer source")
        checkpoint_archive_identity(history["currentOwner"], _issuer_source,
            signer_commit=history["currentOwner"]["issuerCommit"], source_commit=producer["commit"],
            run_id=producer["runId"], run_attempt=producer["runAttempt"])
    retained = checkpoint_bootstrap_phases(current_policy["sdkCompletion"], root, producer["commit"], token)
    # The schema1 iOS parent is composed separately by the existing native reader.
    if len(retained) == sum(instance.product == "sdk" for instance in PHASE_INSTANCE_IDS) - 1:
        return None, None
    policies = {row["sha256"]: row["policy"] for row in history["historicalPolicies"]}
    policies[sha256_bytes(canonical_json_bytes(history["currentOwner"]))] = history["currentOwner"]
    api = f"https://api.github.com/repos/{native.REPOSITORY}/actions/artifacts"
    listing = products._catalog_artifacts if _artifact_listing is None else _artifact_listing
    artifacts = listing(api, token)
    candidates = []
    for artifact in artifacts:
        name = artifact.get("name") if type(artifact) is dict else None
        match = re.fullmatch(r"sdk-completed-checkpoint-([0-9]+)-([0-9]+)-([0-9]+)-state-([0-9]+)", name or "")
        if match is None or artifact.get("expired") is not False:
            continue
        wave, run, attempt, state = map(int, match.groups())
        same_attempt = (run, attempt) == (producer["runId"], producer["runAttempt"])
        if ((run, attempt) > (producer["runId"], producer["runAttempt"])
                or same_attempt and (wave, issuer_wave) not in _NATIVE_CHECKPOINT_EDGES
                or wave not in {4, 6, 7, 8, 17, 18}):
            continue
        artifact_id = require_integer(artifact.get("id"), "Discovered checkpoint artifact", 1)
        digest = require_sha256(artifact.get("digest"), "Discovered checkpoint digest")
        size = require_integer(artifact.get("size_in_bytes"), "Discovered checkpoint bytes", 1)
        if (size > 2 * LIMIT or artifact.get("archive_download_url") != f"{api}/{artifact_id}/zip"
                or type(artifact.get("workflow_run")) is not dict
                or artifact["workflow_run"].get("id") != run):
            raise ValueError("Discovered checkpoint transport is malformed")
        candidates.append(((run, attempt, state, artifact_id), artifact, digest, size))
    same_attempt_jobs = None
    for key, artifact, digest, size in sorted(candidates, reverse=True):
        if key[:2] == (producer["runId"], producer["runAttempt"]):
            if same_attempt_jobs is None:
                with products._fresh_ci_observation(producer, token) as observation:
                    same_attempt_jobs = products._fresh_ci_observation_values(observation, producer, token)["jobs"]
            wave = int(artifact["name"].split("-")[3])
            prefix = (_ANDROID_VALIDATION_COLLECTOR.rsplit(" / ", 1)[0] if wave == 17 else
                      _ANDROID_METADATA_COLLECTOR.rsplit(" / ", 1)[0] if wave == 18 else "product-validation")
            jobs = products._matching_ci_jobs(same_attempt_jobs,
                f"{prefix} / sdk-checkpoint-{wave} / completed-sdk-checkpoint")
            if len(jobs) > 1:
                raise ValueError("Current checkpoint discovery has ambiguous issuer jobs")
            if not jobs or (jobs[0].get("status"), jobs[0].get("conclusion")) != ("completed", "success"):
                continue  # No wait or authority from an unfinished/failed sibling issuer.
        with tempfile.TemporaryDirectory(prefix="sdk-checkpoint-discovery-") as temporary:
            archive_path = Path(temporary).resolve(strict=True) / "checkpoint.zip"
            products._download_contract_ci_upload_bytes(artifact, token, archive_path, 2 * LIMIT, digest, size)
            raw = read_regular_file_bytes(archive_path, max_bytes=2 * LIMIT, reject_symlink_parents=True)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = archive.infolist()
            if (len(members) != 2 or {row.filename for row in members} != {"completion.json", "bundle.jsonl"}
                    or sum(row.file_size for row in members) > 2 * LIMIT
                    or any(row.file_size > LIMIT or stat.S_IFMT(row.external_attr >> 16) not in (0, stat.S_IFREG)
                           for row in members)):
                raise ValueError("Discovered checkpoint is not bounded native evidence")
            subject = archive.read("completion.json")
        envelope = load_canonical_json_bytes(subject)
        owner_digest = envelope.get("ownerPolicySha256") if type(envelope) is dict else None
        if owner_digest not in policies:
            continue  # Discovery cannot add an owner to independent protected policy.
        owner = policies[owner_digest]
        source = _collector_control_source(envelope["sourceCheckpoint"]["source"])
        output = {"kind": "sdk-checkpoint", "source": source, "subjectSha256": sha256_bytes(subject),
            "native": {"artifactId": artifact["id"], "artifactSha256": digest,
                "runId": key[0], "runAttempt": key[1],
                "signerCommit": owner["issuerCommit"], "sourceCommit": source["producer"]["commit"]}}
        _, identity = checkpoint_selection(owner, output)
        if identity["artifactName"] != artifact["name"]:
            raise ValueError("Discovered checkpoint name differs from its exact source")
        if envelope["recipe"]["source"] != source:
            raise ValueError("Discovered checkpoint recipe changes its original source")
        if key[:2] == (producer["runId"], producer["runAttempt"]):
            if (identity["producer"] != producer or owner != history["currentOwner"]
                    or (_COLLECTED_WAVES[source["jobName"]], issuer_wave) not in _NATIVE_CHECKPOINT_EDGES):
                raise ValueError("Current checkpoint discovery changes its registered native issuer edge")
        # Git/source metadata is only an untrusted selection hint here. A stale
        # full proof must not hide an older proof with genuinely current keys.
        # The native factory still authenticates all selected bytes and performs
        # its own typed current-input projection before exporting any capability.
        eligible = _current_checkpoint_baseline(envelope["recipe"], root, producer["commit"], token)
        if not set(retained) <= set(eligible):
            continue
        if any(eligible[key] != row for key, row in retained.items()):
            raise ValueError("Discovered checkpoint conflicts with current baseline tuples")
        if eligible == retained:
            continue
        return {"ownerPolicySha256": owner_digest, "checkpoint": output}, raw
    return None, None


class _HistoricalCheckpointConsumer(_CheckpointConsumer):
    """Original native custody and a distinct, live current-consumer observation."""
    __slots__ = ("_current_observation",)

    def __init__(self, consumer, custody, observation, current_observation, token, bootstrap, seal):
        if seal is not _CHECKPOINT_CONSUMER:
            raise ValueError("Historical checkpoint requires private native/current authentication")
        super().__init__(consumer, custody, observation, token, (), seal, bootstrap=bootstrap)
        self._current_observation = current_observation

    def check(self, *, consumer=None, token=None):
        super().check(consumer=consumer, token=token)
        if self._current_observation._raw is None:
            raise ValueError("Historical checkpoint current observation is closed")

    def inherit(self, spec, prior):
        raise ValueError("Historical checkpoint issuance requires its separate current-source admission")

    def validate(self, *, root, revision, frozen, consumer_revision, token, requalification_baseline=None):
        self.check(token=token)
        envelope = load_canonical_json_bytes(self._subject)
        # The signed source authenticates historical semantics. The native
        # caller must restrict this proof to current keys before export.
        original_revision = _inventory_revision(envelope["recipe"], root, token=token)
        return super().validate(root=root, revision=original_revision, frozen=frozen,
            consumer_revision=consumer_revision, token=token,
            requalification_baseline=original_revision)


# These are actual native collection dependencies, never numeric wave ordering.
_NATIVE_CHECKPOINT_EDGES = {(4, 7), (4, 8), (7, 8), (17, 18)}


class _HistoricalCheckpointIssuer(_HistoricalCheckpointConsumer):
    """One approved historical predecessor, never a union or public capability."""
    __slots__ = ()

    def inherit(self, spec, prior):
        _CheckpointConsumer.inherit(self, spec, prior)


@contextmanager
def historical_checkpoint_consumer(history, selection, work, *, root, current_policy, consumer, job, token,
                                   _archive_bytes=None):
    with _historical_checkpoint_scope(history, selection, work, root=root, current_policy=current_policy,
            consumer=consumer, job=job, token=token, _archive_bytes=_archive_bytes) as witness:
        yield witness


@contextmanager
def _historical_checkpoint_issuer(history, selection, work, *, root, current_policy, source, token,
                                  _archive_bytes=None, issuer=None):
    with _historical_checkpoint_scope(history, selection, work, root=root, current_policy=current_policy,
            consumer={"kind": "ci", "producer": source["producer"] if issuer is None else issuer},
            job="sdk-checkpoint-" + str(_COLLECTED_WAVES[source["jobName"]]), token=token,
            _archive_bytes=_archive_bytes, _next_source=source) as witness:
        yield witness


@contextmanager
def _historical_checkpoint_scope(history, selection, work, *, root, current_policy, consumer, job, token,
                                _archive_bytes=None, _next_source=None):
    """An approved old owner and current source remain independent authorities.

    This factory grants only a private native witness. fetch_completed_frozen still
    authenticates its current approved verifier, parent and exact current inputs
    before any CompletedFrozenReuse capability can exist.
    """
    import product_reuse as products
    import reuse_qualification as native
    from datetime import datetime
    from contextlib import nullcontext
    from products.inventory import require_integer
    history = validate_checkpoint_history(history)
    selection, current_policy, consumer = (load_canonical_json_bytes(canonical_json_bytes(value))
                                          for value in (selection, current_policy, consumer))
    native.validate_completed_reuse_policy(current_policy)
    current_owner = history["currentOwner"]
    if (history["consumerCommit"] != current_policy["consumerCommit"]
            or current_owner["bootstrap"] != current_policy.get("sdkCompletion")):
        raise ValueError("Checkpoint history differs from the current approved caller policy")
    require_exact_keys(selection, {"ownerPolicySha256", "checkpoint"}, "Historical checkpoint selector")
    digest = require_sha256(selection["ownerPolicySha256"], "Selected original owner digest")
    policies = {row["sha256"]: row["policy"] for row in history["historicalPolicies"]}
    policies[sha256_bytes(canonical_json_bytes(current_owner))] = current_owner
    if digest not in policies:
        raise ValueError("Historical checkpoint owner is not independently approved")
    original_owner = policies[digest]
    output = selection["checkpoint"]
    selected = checkpoint_selection(original_owner, output)
    if selected is None:
        raise ValueError("Historical selection must name a real issued checkpoint")
    arguments, identity = selected
    require_exact_keys(consumer, {"kind", "producer"}, "Historical checkpoint current consumer")
    producer = validate_producer(consumer["producer"])
    source = output["source"]
    if source["jobName"] == _CORE14_COLLECTOR:
        raise ValueError("Core14 checkpoint requires its direct same-run Android consumers")
    current_name = "product-validation / " + job
    if _next_source is not None:
        _next_source = load_canonical_json_bytes(canonical_json_bytes(_next_source))
        products._same_run_state_consumer(consumer, _next_source["producer"])
        if (_COLLECTED_WAVES.get(_next_source["jobName"]) not in {4, 6, 7, 8, 17, 18}
                or job != "sdk-checkpoint-" + str(_COLLECTED_WAVES[_next_source["jobName"]])):
            raise ValueError("Historical predecessor requires its registered current native/JavaScript issuer")
        current_name = checkpoint_archive_identity(current_owner, _next_source,
            signer_commit=current_owner["issuerCommit"], source_commit=producer["commit"],
            run_id=producer["runId"], run_attempt=producer["runAttempt"])["jobName"]
    native_edge = (_next_source is not None and source["producer"] == producer
        and original_owner == current_owner
        and (_COLLECTED_WAVES[source["jobName"]], _COLLECTED_WAVES[_next_source["jobName"]]) in _NATIVE_CHECKPOINT_EDGES)
    if (consumer["kind"] != "ci" or _next_source is None and job not in {"plan", "product-resume"}
            or any(producer[field] != source["producer"][field] for field in
                   ("repository", "event", "pullRequest", "workflowPath"))
            or not native_edge and (source["producer"]["runId"], source["producer"]["runAttempt"])
               >= (producer["runId"], producer["runAttempt"])):
        raise ValueError("Historical checkpoint requires its distinct later registered CI consumer")
    with products._fresh_ci_observation(source["producer"], token) as original_observation:
        custody = _fetch_checkpoint_envelope(original_owner, source, arguments, identity, work,
            token, original_observation,
            **({"_archive_bytes": _archive_bytes} if _archive_bytes is not None else {}), _history=history)
        if custody["subjectSha256"] != output["subjectSha256"]:
            raise ValueError("Historical checkpoint changes its exact native subject")
        with (nullcontext(original_observation) if native_edge else
              products._fresh_ci_observation(producer, token)) as current_observation:
            current = products._fresh_ci_observation_values(current_observation, producer, token)
            run = current["run"]
            if (run.get("id") != producer["runId"] or run.get("run_attempt") != producer["runAttempt"]
                    or run.get("event") != producer["event"] or run.get("path") != producer["workflowPath"]
                    or (run.get("status"), run.get("conclusion")) != ("in_progress", None)
                    or any(type(run.get(field)) is not dict
                           or run[field].get("full_name") != producer["repository"]
                           or run[field].get("fork") is not False
                           for field in ("repository", "head_repository"))):
                raise ValueError("Historical checkpoint current run differs from its exact trusted producer")
            products._require_ci_workflow_reference(current["run"],
                f"{native.REPOSITORY}/.github/workflows/product-validation.yml@"
                + current_owner["collectorWorkflowSha"], current_owner["collectorWorkflowSha"])
            if _next_source is not None:
                products._require_ci_workflow_reference(current["run"],
                    f"{native.REPOSITORY}/{native.ISSUER_WORKFLOW}@" + current_owner["issuerCommit"],
                    current_owner["issuerCommit"])
            matches = products._matching_ci_jobs(current["jobs"], current_name)
            if len(matches) != 1:
                raise ValueError("Historical checkpoint current job is missing or ambiguous")
            current_job, issuer = matches[0], custody["transport"]["checkpointIssuerJob"]
            require_integer(current_job.get("id"), "Historical checkpoint current job ID", 1)
            if (current_job["id"] in (source["jobId"], issuer["id"])
                    or current_job.get("run_id") != producer["runId"]
                    or current_job.get("head_sha") != current["run"]["head_sha"]
                    or (current_job.get("status"), current_job.get("conclusion")) != ("in_progress", None)
                    or datetime.fromisoformat(current_job["started_at"].replace("Z", "+00:00"))
                       < datetime.fromisoformat(issuer["completed_at"].replace("Z", "+00:00"))):
                raise ValueError("Historical checkpoint is not bound to its actual later current job")
            android_previous, android_ids = None, set()
            if native_edge and source["jobName"] == _ANDROID_VALIDATION_COLLECTOR:
                from products.inventory import git_regular_blob_bytes
                paths = (".github/workflows/product-validation.yml", *_ANDROID_CHECKPOINT_WORKFLOWS)
                _checkpoint_android_workflow_edges(*(git_regular_blob_bytes(root,
                    current_owner["collectorWorkflowSha"], path, max_bytes=1024 * 1024) for path in paths))
                android_previous, android_ids = _android_checkpoint_forwarders(custody, current_observation, current_job,
                    current_owner, token, metadata_worker=True, live_producer=producer)
            if _next_source is not None:
                if _next_source["producer"] == producer:
                    _, _, locator = observe_source(_next_source, token, _fresh_observation=current_observation)
                else:
                    _, _, locator = observe_source(_next_source, token)
                    _require_retained_job(current, locator["job"])
                    if (current_job.get("run_attempt") != producer["runAttempt"]
                            or current_job["started_at"] < run["run_started_at"]):
                        raise ValueError("Historical issuer is not running in its claimed attempt")
                collected = locator["job"]
                if (collected["id"] in (current_job["id"], issuer["id"], source["jobId"])
                        or collected["id"] in android_ids
                        or android_previous is not None and datetime.fromisoformat(collected["started_at"].replace("Z", "+00:00"))
                           < datetime.fromisoformat(android_previous["completed_at"].replace("Z", "+00:00"))
                        or native_edge and datetime.fromisoformat(custody["envelope"]["completion"]["source"]["job"]["completed_at"].replace("Z", "+00:00"))
                           > datetime.fromisoformat(collected["started_at"].replace("Z", "+00:00"))
                        or datetime.fromisoformat(collected["completed_at"].replace("Z", "+00:00"))
                           > datetime.fromisoformat(current_job["started_at"].replace("Z", "+00:00"))):
                    raise ValueError("Historical issuer requires its exact successful preceding collector")
            cls = _HistoricalCheckpointIssuer if _next_source is not None else _HistoricalCheckpointConsumer
            witness = cls(consumer, custody, original_observation,
                current_observation, token, current_policy["sdkCompletion"], _CHECKPOINT_CONSUMER)
            if _next_source is not None:
                witness._next_source = canonical_json_bytes(_next_source)
            try:
                yield witness
            finally:
                witness._active = False
                witness._originals.clear()



def _collector_control_source(source):
    """Validate selectors only; official source/upload observations grant custody."""
    import reuse_qualification as native
    from products.inventory import require_integer
    require_exact_keys(source, {"producer", "workflowSha", "jobName", "jobId", "artifactId",
        "artifactSha256", "artifactBytes", "inventoryCommit", "referenceControlSha256"}, "Collector control source")
    producer = validate_producer(source["producer"])
    if (producer["repository"] != native.REPOSITORY or producer["event"] != "pull_request"
            or producer["pullRequest"] not in OWNER_PULL_REQUESTS or producer["workflowPath"] != ".github/workflows/ci.yml"
            or type(source["jobName"]) is not str or source["jobName"] not in _COLLECTED_WAVES
            or source["inventoryCommit"] != producer["commit"]):
        raise ValueError("Collector controls require their exact registered source")
    native._commit(source["workflowSha"])
    for field in ("artifactSha256", "referenceControlSha256"):
        require_sha256(source[field], "Collector control " + field)
    for field in ("jobId", "artifactId", "artifactBytes"):
        require_integer(source[field], "Collector control " + field, 1)
    if source["artifactBytes"] > 16 * 1024**3:
        raise ValueError("Collector state exceeds its existing upload bound")
    return source


def collector_control_artifact_name(source):
    source = _collector_control_source(source)
    producer = source["producer"]
    return (f"codex-agent-sdk-wave-{_COLLECTED_WAVES[source['jobName']]}-controls-{producer['tree']}"
            f"-run-{producer['runId']}-attempt-{producer['runAttempt']}-state-{source['artifactId']}")


SUBSET_FAILURES = "runtime-state/wave-failures.json"


def _successful_subset_controls(source, controls):
    """Failure diagnostics restrict claims; they never establish worker success."""
    wave = _COLLECTED_WAVES.get(source.get("jobName"))
    families = {4: "native-package", 7: "native-validation", 8: "native-metadata", 13: "core-validation"}
    if wave not in families or SUBSET_FAILURES not in controls:
        raise ValueError("Successful subset requires its exact native wave and failure partition")
    failure = require_exact_keys(controls[SUBSET_FAILURES], {"schemaVersion", "producer", "failedPhases"},
                                 "Original collector failure partition")
    if (type(failure["schemaVersion"]) is not int or failure["schemaVersion"] != 1
            or failure["producer"] != source["producer"]):
        raise ValueError("Successful subset changes its original failure producer")
    failed = _records(failure["failedPhases"], "Original failed SDK phases")
    family = SDK_FAMILY_INSTANCES[families[wave]]
    if not failed or not failed.keys() <= family:
        raise ValueError("Successful subset changes its failed native family")
    request = controls["runtime-state/reuse-wave-request.json"]
    available = _records(request["availableObjects"], "Successful subset objects")
    phases = _records(controls["runtime-state/reuse-wave-result.json"]["phases"], "Successful subset result")
    for instance, row in failed.items():
        require_exact_keys(row, set(IDENTITY) | {"buildKey"}, "Original failed SDK phase")
        require_sha256(row["buildKey"], "Original failed build key")
        if (instance in available or phases.get(instance, {}).get("state") != "build"
                or phases[instance].get("buildKey") != row["buildKey"]):
            raise ValueError("Successful subset includes or changes an originally failed phase")
    return failure


def prepare_collector_controls(source, reference_bytes, controls, *, successful_subset=False):
    """Project staged controls only. This is neither object nor native admission.

    The separate upload binds the actual state upload to its reference manifest;
    its consumer authenticates the whole small ZIP before using these pins.
    """
    from products.restore import object_relative_path
    from product_reuse import _same_run_state_consumer
    from runtime_reference_transport import REFERENCE_NAME, validate_references
    source = _collector_control_source(source)
    if (type(reference_bytes) is not bytes or len(reference_bytes) > LIMIT
            or sha256_bytes(reference_bytes) != source["referenceControlSha256"]):
        raise ValueError("Collector reference bytes differ from their declared control")
    references = validate_references(load_canonical_json_bytes(reference_bytes), 0,
        sdk_state_wave=_COLLECTED_WAVES[source["jobName"]])
    inventory = {row["relativePath"]: row for row in references["inventory"]}
    prefix = "runtime-state/"
    required = {SOURCE_PLAN, *(prefix + name for name in
        ("producer.json", "reuse-wave-request.json", "reuse-wave-result.json"))}
    if type(controls) is not dict or not required <= controls.keys() or not 4 <= len(controls) <= 128:
        raise ValueError("Collector controls lack their bounded source plan and state")
    if type(successful_subset) is not bool:
        raise ValueError("Collector subset choice must be explicit")
    if successful_subset:
        _successful_subset_controls(source, controls)
        required.add(SUBSET_FAILURES)
    elif SUBSET_FAILURES in controls or SUBSET_FAILURES in inventory:
        raise ValueError("Full-wave controls cannot hide an original failed partition")
    producer = source["producer"]
    if type(controls[SOURCE_PLAN]) is not str:
        raise ValueError("Collector controls must preserve the exact source plan text")
    plan = load_json_bytes(controls[SOURCE_PLAN].encode("utf-8"))
    _same_run_state_consumer({"producer": producer}, controls[prefix + "producer.json"])
    if (type(plan) is not dict or plan.get("remoteBuildAuthorized") is not True
            or any(plan.get(key) != producer[key] for key in ("repository", "event", "pullRequest"))
            or plan.get("validationCommit") != producer["commit"] or plan.get("validationTree") != producer["tree"]):
        raise ValueError("Collector control plan or state changes its original producer")
    request = controls[prefix + "reuse-wave-request.json"]
    if (type(request) is not dict or request.get("repositoryRevision") != producer["commit"]
            or any(request.get(key) != producer[key] for key in ("repository", "pullRequest"))):
        raise ValueError("Collector control request changes its original source")
    available = _records(request.get("availableObjects"), "Collected control objects")
    pins, seen = [], set()
    for path, value in sorted(controls.items()):
        require_relative_path(path, "Collector control path")
        raw = value.encode("utf-8") if path == SOURCE_PLAN else canonical_json_bytes(value)
        pin = {"relativePath": path, "bytes": len(raw), "sha256": sha256_bytes(raw)}
        if not 0 < len(raw) <= LIMIT:
            raise ValueError("Collector control exceeds its existing member bound")
        if path in required:
            if inventory.get(path) != pin:
                raise ValueError("Collector control differs from its exact state inventory")
        else:
            receipt = validate_phase_receipt(value)
            instance = _identity(receipt)
            phase = available.get(instance)
            if (instance not in PHASE_INSTANCE_IDS or instance.product != "sdk" or instance in seen
                    or phase is None or receipt["buildKey"] != phase.get("buildKey")
                    or pin["sha256"] != phase.get("receiptSha256")
                    or any(receipt["producer"][key] != producer[key] for key in ("repository", "event", "pullRequest"))
                    or (receipt["producer"]["runId"], receipt["producer"]["runAttempt"])
                    > (producer["runId"], producer["runAttempt"])):
                raise ValueError("Collector receipt changes its exact available SDK original")
            seen.add(instance)
            if inventory.get(path) != pin:
                obj = prefix + "original-objects/" + object_relative_path(phase["buildKey"], phase["receiptSha256"])
                record = inventory.get(obj)
                if (path != obj + "/phase-receipt.json" or record is None
                        or record["sha256"] != phase.get("objectSha256")
                        or not 0 < record["bytes"] <= _object_limit(instance)):
                    raise ValueError("Collector receipt lacks its exact inventoried object")
        pins.append(pin)
    # Missing receipt scope and semantic admission remain the existing recipe
    # validators' responsibility; this projection grants only source custody.
    envelope = canonical_json_bytes({"schemaVersion": 1, "kind": ("sdk-collector-successful-subset-controls"
        if successful_subset else "sdk-collector-controls"),
        "source": source, "controlPins": pins, "controls": controls})
    if len(envelope) > LIMIT or len(envelope) + len(reference_bytes) > 2 * LIMIT:
        raise ValueError("Collector controls exceed the existing compact archive bounds")
    return {COLLECTOR_CONTROL_NAME: envelope, REFERENCE_NAME: reference_bytes}


def stage_collector_controls(source, reference_path, controls, destination, *, successful_subset=False):
    """Publish two small files from staged bytes, without walking product roots."""
    import tempfile
    from products.inventory import publish_regular_tree, read_regular_file_bytes
    reference = read_regular_file_bytes(reference_path, max_bytes=LIMIT, reject_symlink_parents=True)
    files = prepare_collector_controls(source, reference, controls, successful_subset=successful_subset)
    with tempfile.TemporaryDirectory(prefix="sdk-collector-controls-") as temporary:
        prepared = Path(temporary).resolve() / "controls"
        prepared.mkdir()
        for name, raw in files.items():
            (prepared / name).write_bytes(raw)
        publish_regular_tree(prepared, destination)


def fetch_collector_controls(source, selector, work, *, producer, job_name, workflow_sha, token,
                             _fresh_observation=None):
    """Authenticate whole small control upload before exposing any manifest pins.

    Producer, registered role and workflow SHA come from the independently
    approved caller policy/plan, never from this artifact or its selector.
    Returned controls still require all existing recipe and new-object gates.
    """
    from datetime import datetime
    import product_reuse as products
    from products.inventory import require_integer, verified_zip_contents
    from runtime_reference_transport import REFERENCE_NAME
    source = _collector_control_source(source)
    if (source["producer"] != producer or source["jobName"] != job_name
            or source["workflowSha"] != workflow_sha):
        raise ValueError("Collector selectors differ from the independent caller policy")
    require_exact_keys(selector, {"artifactId", "artifactSha256"}, "Collector control selector")
    require_integer(selector["artifactId"], "Collector control upload", 1)
    require_sha256(selector["artifactSha256"], "Collector control upload digest")
    state, observed, locator = observe_source(source, token,
        **({"_fresh_observation": _fresh_observation} if _fresh_observation is not None else {}))
    name = collector_control_artifact_name(source)
    artifact = products._contract_ci_upload_metadata(selector["artifactId"], selector["artifactSha256"],
        name, producer, observed[0]["run"], token)
    products._require_artifact_job_window(observed[0], job_name, artifact)
    if (artifact["size_in_bytes"] > 2 * LIMIT or artifact["id"] == state["id"]
            or datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00"))
            < datetime.fromisoformat(state["created_at"].replace("Z", "+00:00"))):
        raise ValueError("Collector control upload must be small and follow its exact state upload")
    work = Path(work)
    work.mkdir(parents=True, exist_ok=False)
    archive = work / "collector-controls.zip"
    downloaded, _ = products._reuse_contract_ci_upload(artifact, producer, observed[0]["run"], token,
        destination=archive, limit=2 * LIMIT, artifact_sha256=selector["artifactSha256"],
        size=artifact["size_in_bytes"])
    if downloaded != artifact:
        raise ValueError("Collector control upload changed during acquisition")
    _, retained, identity = verified_zip_contents(archive, max_archive_bytes=2 * LIMIT,
        max_central_directory_bytes=64 * 1024, max_members=2, max_entry_bytes=LIMIT,
        max_total_bytes=2 * LIMIT, max_retained_bytes=2 * LIMIT, require_sorted=False)
    if (identity != {"bytes": artifact["size_in_bytes"], "sha256": artifact["digest"]}
            or set(retained) != {COLLECTOR_CONTROL_NAME, REFERENCE_NAME}):
        raise ValueError("Collector control ZIP differs from its whole authenticated upload")
    envelope = require_exact_keys(load_canonical_json_bytes(retained[COLLECTOR_CONTROL_NAME]),
        {"schemaVersion", "kind", "source", "controlPins", "controls"}, "Collector control envelope")
    if (type(envelope["schemaVersion"]) is not int or envelope["schemaVersion"] != 1
            or envelope["kind"] not in {"sdk-collector-controls", "sdk-collector-successful-subset-controls"}
            or envelope["source"] != source
            or prepare_collector_controls(source, retained[REFERENCE_NAME], envelope["controls"],
                successful_subset=envelope["kind"] == "sdk-collector-successful-subset-controls") != retained):
        raise ValueError("Collector control envelope changes its source or exact pins")
    return {"source": source, "references": load_canonical_json_bytes(retained[REFERENCE_NAME]),
        "controls": envelope["controls"], "controlPins": envelope["controlPins"],
        "stateLocator": locator, "controlArtifact": artifact, "controlArchive": identity}


COLLECTOR_RECEIPTS = "collector-receipts"


def write_collector_receipts(carrier, result, destination):
    """Retain receipts already returned by write_carrier, never reopen objects.

    These are transport controls. Native admission still requires independently
    authenticated source custody, complete receipt joins and object verification.
    """
    import tempfile
    from products.inventory import publish_regular_tree
    selected = {identity: row for identity, row in _records(result["phases"], "Collector result").items()
                if identity.product == "sdk" and row["state"] in {"reused", "retained"}}
    objects = {identity: row for identity, row in _records(carrier["objects"], "Verified carrier objects").items()
               if identity.product == "sdk"}
    if set(objects) != set(selected) or len(objects) > len(PHASE_INSTANCE_IDS):
        raise ValueError("Collector receipt controls change the exact successful SDK scope")
    if not selected:
        return
    files = {}
    for identity, phase in selected.items():
        original = objects[identity]
        receipt = validate_phase_receipt(original["receipt"])
        raw = canonical_json_bytes(receipt)
        if (identity not in PHASE_INSTANCE_IDS or _identity(receipt) != identity
                or receipt["buildKey"] != phase["buildKey"] or original["receiptBytes"] != raw
                or sha256_bytes(raw) != phase["receiptSha256"] or len(raw) > LIMIT
                or any(original[field] != phase[field] for field in OBJECT)):
            raise ValueError("Collector receipt differs from the verified original tuple")
        files[phase["receiptSha256"][7:] + ".json"] = raw
    if sum(map(len, files.values())) > LIMIT:
        raise ValueError("Collector receipt controls exceed the compact member budget")
    with tempfile.TemporaryDirectory(prefix="sdk-collector-receipts-") as temporary:
        prepared = Path(temporary).resolve() / "receipts"
        prepared.mkdir()
        for name, raw in files.items():
            (prepared / name).write_bytes(raw)
        publish_regular_tree(prepared, destination)


def collected_control_inputs(handoff, references, *, successful_subset=False):
    """Read fixed controls and receipt files from the existing reference inventory.

    The caller supplies the just-staged inventory, not authority. Publication
    binds these bytes through prepare_collector_controls and the actual upload.
    """
    from products.inventory import read_regular_file_bytes
    prefix = "runtime-state/"
    required = {SOURCE_PLAN, *(prefix + name for name in
        ("producer.json", "reuse-wave-request.json", "reuse-wave-result.json"))}
    inventory = {row["relativePath"]: row for row in references["inventory"]}
    receipts = {path for path in inventory if path.startswith(prefix + COLLECTOR_RECEIPTS + "/")}
    if successful_subset:
        required.add(SUBSET_FAILURES)
    elif SUBSET_FAILURES in inventory:
        raise ValueError("Full-wave controls cannot omit an inventoried failure partition")
    names = required | receipts
    if not required <= inventory.keys() or not 4 <= len(names) <= 128:
        raise ValueError("Collector input controls are missing or exceed their fixed bound")
    controls = {}
    for path in sorted(names):
        require_relative_path(path, "Collector staged control")
        raw = read_regular_file_bytes(Path(handoff) / path, max_bytes=LIMIT, reject_symlink_parents=True)
        if inventory[path] != {"relativePath": path, "bytes": len(raw), "sha256": sha256_bytes(raw)}:
            raise ValueError("Collector staged control changed after reference export")
        controls[path] = raw.decode("utf-8") if path == SOURCE_PLAN else load_canonical_json_bytes(raw)
        if path in receipts and path != prefix + COLLECTOR_RECEIPTS + "/" + sha256_bytes(raw)[7:] + ".json":
            raise ValueError("Collector receipt control path differs from its original digest")
    available = _records(controls[prefix + "reuse-wave-request.json"]["availableObjects"], "Collector available SDK objects")
    selected = {identity: row for identity, row in available.items() if identity.product == "sdk"}
    captured = _records([controls[path] for path in receipts], "Collector staged receipts")
    if set(captured) != set(selected):
        raise ValueError("Collector receipt controls omit or add an available SDK original")
    for identity, receipt in captured.items():
        validate_phase_receipt(receipt)
        if (receipt["buildKey"] != selected[identity]["buildKey"]
                or sha256_bytes(canonical_json_bytes(receipt)) != selected[identity]["receiptSha256"]):
            raise ValueError("Collector receipt controls change an available SDK original")
    return controls


def publish_current_collector_controls(handoff, reference_path, destination, *, wave,
        artifact_id, artifact_sha256, workflow_sha, token, environ, github_output_path=None, successful_subset=False):
    """Stage selectors after the actual upload; the next job authenticates custody.

    This job is still running. Its own output cannot establish successful CI or
    native authority; fetch_collector_controls requires that later, independently.
    """
    import product_reuse as products
    from products.inventory import read_regular_file_bytes, require_integer
    from runtime_reference_transport import validate_references
    from reuse import github_output
    require_integer(wave, "Collector control wave", 1)
    roles = [job for job, number in _COLLECTED_WAVES.items() if number == wave]
    if len(roles) != 1:
        raise ValueError("Collector controls require one registered role for their wave")
    job_name = roles[0]
    reference = read_regular_file_bytes(reference_path, max_bytes=LIMIT, reject_symlink_parents=True)
    references = validate_references(load_canonical_json_bytes(reference), 0, sdk_state_wave=wave)
    controls = collected_control_inputs(handoff, references, successful_subset=successful_subset)
    plan = load_json_bytes(controls[SOURCE_PLAN].encode("utf-8"))
    # Upload identity belongs to this collector; retained replay context and
    # original receipt producers keep their exact earlier-attempt identities.
    consumer = products._consumer(plan, environ)
    products._same_run_state_consumer(consumer, controls["runtime-state/producer.json"])
    producer = consumer["producer"]
    run = products._original_ci_run(producer, token)
    if run.get("id") != producer["runId"] or run.get("run_attempt") != producer["runAttempt"]:
        raise ValueError("Collector control output run differs from its current attempt")
    jobs = products.paginated_items(f"https://api.github.com/repos/{producer['repository']}/actions/runs/"
        f"{producer['runId']}/attempts/{producer['runAttempt']}/jobs", "jobs", token)
    selected = products._matching_ci_jobs(jobs, job_name)
    if (len(selected) != 1 or selected[0].get("run_id") != producer["runId"]
            or selected[0].get("head_sha") != run.get("head_sha")
            or (selected[0].get("status"), selected[0].get("conclusion"))
            not in (("in_progress", None), ("completed", "success"))):
        raise ValueError("Collector control output lacks its unique current job")
    artifact = products._contract_ci_upload_metadata(artifact_id, artifact_sha256,
        _SOURCE_UPLOADS[job_name] + producer["tree"] + f"-attempt-{producer['runAttempt']}",
        producer, run, token)
    source = _collector_control_source({"producer": producer, "workflowSha": workflow_sha,
        "jobName": job_name, "jobId": selected[0]["id"], "artifactId": artifact_id,
        "artifactSha256": artifact_sha256, "artifactBytes": artifact["size_in_bytes"],
        "inventoryCommit": producer["commit"], "referenceControlSha256": sha256_bytes(reference)})
    # Re-read through the existing guarded publisher. A changed reference cannot
    # pass its original hash; only bounded JSON controls are touched here.
    stage_collector_controls(source, reference_path, controls, destination, successful_subset=successful_subset)
    github_output(github_output_path, {"artifact_name": collector_control_artifact_name(source),
        "source": canonical_json_bytes(source).decode("utf-8").rstrip("\n")})
    return source


def _publish_main():
    import argparse
    import os
    parser = argparse.ArgumentParser(description="Stage current collector control output", allow_abbrev=False)
    for name in ("handoff", "reference-path", "destination"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--github-output", dest="github_output_path", type=Path, required=True)
    parser.add_argument("--wave", type=int, required=True)
    parser.add_argument("--successful-subset", action="store_true")
    parser.add_argument("--artifact-id", type=int, required=True)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--workflow-sha", required=True)
    args = parser.parse_args()
    publish_current_collector_controls(**vars(args), token=os.environ.get("GITHUB_TOKEN"), environ=os.environ)


def _prepare_main():
    import argparse
    from products.inventory import read_regular_file_bytes, write_canonical_json
    import json
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    values = load_canonical_json_bytes(read_regular_file_bytes(args.inputs,
        reject_symlink_parents=True, max_bytes=LIMIT))
    require_exact_keys(values, {"policy", "source", "references", "controls", "originals",
                               "frozen", "parent_sdk", "previous_sdk"}, "Held recipe inputs")
    spec, controls, report = prepare_collected_extension(**values, root=args.repository_root.resolve(strict=True))
    if args.output is not None:
        args.output.mkdir(exist_ok=False)
        for name, value in (("recipe.json", spec), ("controls.json", controls), ("prepared.json", report)):
            write_canonical_json(args.output / name, value)
    print(json.dumps(report, sort_keys=True))


class _CompletedCheckpointIssuer(_CheckpointConsumer):
    """One complete checkpoint, bound to a distinct ordinary proof issuer."""
    __slots__ = ("_flat_spec",)

    def __init__(self, *args, spec, **kwargs):
        super().__init__(*args, **kwargs)
        self._flat_spec = canonical_json_bytes(spec)

    def inherit(self, spec, prior):
        super().inherit(spec, prior)
        if canonical_json_bytes(spec) != self._flat_spec:
            raise ValueError("Completed checkpoint changes its fixed flat recipe")


def issue_completed_checkpoint(spec, work, *, root, revision, frozen, token, history, current_policy):
    """Reissue a complete signed checkpoint through the ordinary SDK proof role.

    The checkpoint envelope is authenticated intact. Its inner proof supplies
    qualified predicates only inside this issuer's live private witness.
    """
    import product_reuse as products
    import reuse_qualification as native
    from datetime import datetime
    spec, history, current_policy = (load_canonical_json_bytes(canonical_json_bytes(value))
                                    for value in (spec, history, current_policy))
    _spec(spec)
    history = validate_checkpoint_history(history)
    native.validate_completed_reuse_policy(current_policy)
    if (history["consumerCommit"] != current_policy["consumerCommit"]
            or history["currentOwner"]["bootstrap"] != current_policy.get("sdkCompletion")):
        raise ValueError("Completed checkpoint changes its independently approved current policy")
    if not native._compatible_verifier(current_policy["consumerCommit"]):
        raise ValueError("Completed checkpoint differs from its approved consumer source")
    current = native._observe_current_completed_issuer(root, revision, token)
    selection = spec["reuseCheckpoint"]
    policies = {row["sha256"]: row["policy"] for row in history["historicalPolicies"]}
    owner = history["currentOwner"]
    policies[sha256_bytes(canonical_json_bytes(owner))] = owner
    owner = policies.get(selection["ownerPolicySha256"])
    if owner is None:
        raise ValueError("Completed checkpoint owner is not independently approved")
    output = selection["checkpoint"]
    selected = checkpoint_selection(owner, output)
    if selected is None:
        raise ValueError("Completed checkpoint requires a genuine checkpoint envelope")
    arguments, identity = selected
    if ((arguments["run_id"], arguments["run_attempt"]) >=
            (current["producer"]["runId"], current["producer"]["runAttempt"])):
        raise ValueError("Completed checkpoint must precede its actual ordinary issuer")
    with products._fresh_ci_observation(output["source"]["producer"], token) as observation:
        custody = _fetch_checkpoint_envelope(owner, output["source"], arguments, identity,
            Path(work) / "checkpoint", token, observation, _history=history)
        if custody["subjectSha256"] != output["subjectSha256"]:
            raise ValueError("Completed checkpoint changes its exact native subject")
        envelope = custody["envelope"]
        expected = {key: value for key, value in envelope["recipe"].items()
                    if key not in ("reuseCompletion", "reuseCompletionProofSha256")}
        expected["reuseCheckpoint"] = selection
        if spec != expected:
            raise ValueError("Completed checkpoint differs from its complete original recipe")
        issuer = custody["transport"]["checkpointIssuerJob"]
        if (current["job"]["id"] in (issuer["id"], output["source"]["jobId"])
                or datetime.fromisoformat(current["job"]["started_at"].replace("Z", "+00:00")) <
                   datetime.fromisoformat(issuer["completed_at"].replace("Z", "+00:00"))):
            raise ValueError("Completed checkpoint must finish before the ordinary issuer")
        parent_frozen = native._sdk_parent_frozen_spec(root, owner["bootstrap"], frozen, token)
        witness = _CompletedCheckpointIssuer(
            {"kind": "completed-sdk-issuer", "producer": current["producer"]}, custody,
            observation, token, (), _CHECKPOINT_CONSUMER, bootstrap=current_policy["sdkCompletion"],
            next_source=spec["source"], spec=spec)
        try:
            prior = witness.validate(root=root, revision=None, frozen=parent_frozen,
                                     consumer_revision=revision, token=token)
            sdk = {key: value for key, value in prior.items() if key != "extension"}
            controls = envelope["completion"]["controls"]
            request, phases, receipts = validate_controls(spec, controls, _base(parent_frozen, sdk))
            available = _records(request["availableObjects"], "Complete checkpoint objects")
            if set(available) != set(PHASE_INSTANCE_IDS):
                raise ValueError("Completed checkpoint must cover every current phase")
            qualified = _qualified_members(spec, prior, phases, receipts, root=root, _checkpoint=witness)
            if len(qualified) != len(phases):
                raise ValueError("Completed checkpoint cannot inherit a partial or changed phase")
            inputs = _CheckpointIssueInputs(spec, revision, controls, envelope["completion"]["source"],
                parent_frozen, sdk, prior, observation, token, _CHECKPOINT_INPUTS, previous=witness)
            report = issue_extension(spec, work, root=root, revision=revision, frozen=frozen,
                                     token=token, _checkpoint=inputs)
            inputs.check(spec, revision, token)
        finally:
            witness._active = False
            witness._originals.clear()
    return {**report, "inheritedCheckpointSubjectSha256": output["subjectSha256"],
            "inheritedCheckpointObjects": len(qualified), "currentCompletedIssuerJobId": current["job"]["id"]}


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "stage-collector-controls":
        del sys.argv[1]
        _publish_main()
    else:
        _prepare_main()
