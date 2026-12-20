"""Select SDK transports and replay an isolated parallel join inside its verification scope."""

from .sdk_native_continuation import _job, _locator
from .products.inventory import load_json_bytes, require_object, require_sha256


_JOBS = (
    "product-resume", "runtime-continuation", "runtime-aggregate-continuation",
    "sdk-ios-binary-plan", "sdk-ios-binary", "sdk-collect-3", "sdk-plan", "sdk-native-result",
    "sdk-ios-validation-result", "sdk-ios-metadata-result", "sdk-core-binary-wave",
    "sdk-core-package-wave", "sdk-core-validation-wave", "sdk-core-metadata-wave",
    "sdk-android-binary-result", "sdk-android-package-result",
    "sdk-android-validation-result", "sdk-android-metadata-result",
)


def _state(outputs, *, runtime_wave=None, sdk_wave=None):
    values = dict(outputs)
    for field, fixed in (("state_wave", runtime_wave), ("sdk_state_wave", sdk_wave)):
        if fixed is not None:
            if field in values and values[field] != fixed:
                raise ValueError("Final SDK state contradicts its original collection wave")
            values[field] = fixed
    result = _locator(values)
    if not result["artifact_id"]:
        raise ValueError("Final SDK state requires a complete original upload locator")
    return result


# Independent records. Two records extend a real predecessor, never a
# sibling chosen by wall time or by comparing wave numbers.
FAMILIES = {
    "javascript": (None, (("sdk-javascript", (1, 2)), ("sdk-javascript-metadata-result", (6,)))),
    "csharp": (None, (("sdk-csharp-binary-result", (19,)),)),
    "native": ("csharp", (("sdk-native-packages", (4,)), ("sdk-native-validation-result", (7,)),
                          ("sdk-native-result", (8,)))),
    "core": (None, (("sdk-core-binary-wave", (11,)), ("sdk-core-package-wave", (12,)),
                    ("sdk-core-validation-wave", (13,)), ("sdk-core-metadata-wave", (14,)))),
    "android": ("core", (("sdk-android-binary-result", (15,)), ("sdk-android-package-result", (16,)),
                         ("sdk-android-validation-result", (17,)), ("sdk-android-metadata-result", (18,)))),
    "ios": (None, (("sdk-ios-packages", (5,)), ("sdk-ios-validation-result", (9,)),
                   ("sdk-ios-metadata-result", (10,)))),
}
MERGE_JOBS = ("sdk-plan", *(name for _, stages in FAMILIES.values() for name, _ in stages))
DIRECT_SKIPS = ("sdk-native-metadata-plan", "sdk-native-metadata", "sdk-collect-8")


def family_paths(needs):
    """Select the parallel join's transport. Every changed locator is recaptured before use."""
    plan = _job(needs, "sdk-plan")
    outputs = plan["outputs"]
    direct = outputs.get("ios_validation_direct", "false")
    workers = outputs.get("sdk_workers_required")
    if (plan["result"] != "success" or workers not in ("true", "false") or direct not in ("true", "false")
            or direct == "true" and workers != "false"):
        raise ValueError("Invalid SDK plan or direct election")
    parent = _state(outputs)
    if parent["sdk_state_wave"] not in ("", "3"):
        raise ValueError("Unexpected SDK plan parent wave")
    jobs = {name: _job(needs, name) for name in (*MERGE_JOBS[1:], "sdk-collect-1")}
    if direct == "true":
        jobs.update((name, _job(needs, name)) for name in DIRECT_SKIPS)
    failed = [name for name, job in jobs.items() if job["result"] in ("failure", "cancelled")
              or job["outputs"].get("wave_failed", "false") != "false"]
    if failed:
        raise ValueError("SDK family failures: " + ", ".join(failed))

    def skipped(name):
        job = jobs[name]
        if job["result"] != "skipped" or any(_locator(job["outputs"]).values()):
            raise ValueError("Unexpected SDK prefix result: " + name)

    if direct == "true":
        for name in DIRECT_SKIPS:
            skipped(name)
    seen = {parent["artifact_id"]}
    paths = {}
    for family, (previous, stages) in FAMILIES.items():
        path = list(paths[previous]) if previous else [parent]
        for name, waves in stages:
            if direct == "true" and family in {"javascript", "csharp", "native"}:
                skipped(name)
                continue
            if jobs[name]["result"] != "success":
                raise ValueError("Missing SDK family result: " + name)
            current = _state(jobs[name]["outputs"])
            if current == path[-1]:
                continue
            if current["sdk_state_wave"] not in tuple(map(str, waves)) or current["artifact_id"] in seen:
                raise ValueError("Duplicate or foreign SDK family state: " + name)
            seen.add(current["artifact_id"])
            path.append(current)
        paths[family] = path

    # The JavaScript result exposes only its last wave. Recover the exact first locator too.
    js = paths["javascript"]
    if workers == "false":
        skipped("sdk-collect-1")
        if any(row["sdk_state_wave"] in ("1", "2") for row in js):
            raise ValueError("Unelected JavaScript collection")
    else:
        first = jobs["sdk-collect-1"]
        out = first["outputs"]
        if (first["result"] != "success" or out.get("wave_failed") != "false"
                or out.get("sdk_workers_required") not in ("true", "false") or len(js) < 2):
            raise ValueError("Incomplete JavaScript package collection")
        package = _state(out, runtime_wave="0", sdk_wave="1")
        if out["sdk_workers_required"] == "true":
            if js[1]["sdk_state_wave"] != "2" or package["artifact_id"] in seen:
                raise ValueError("Missing validation or duplicate JavaScript package")
            js.insert(1, package)
        elif js[1] != package:
            raise ValueError("Changed JavaScript package locator")
    return paths


def select_sdk_completion_state(needs):
    """Choose one exact successful original state, never fall back past failure.

    Caller supplies these terminal workflow jobs. Their outputs select
    transport only: the caller must recapture the upload and run sdk_completion
    against its full authenticated requested SDK closure before acceptance.
    """
    require_object(needs, "SDK completion workflow needs")
    jobs = {name: _job(needs, name) for name in _JOBS}
    for name, job in jobs.items():
        if job["result"] in {"failure", "cancelled"}:
            raise ValueError("SDK completion cannot bypass failed branch: " + name)
        if job["result"] == "skipped" and any(_locator(job["outputs"]).values()):
            raise ValueError("Skipped SDK completion branch contains a state locator: " + name)
    resume = jobs["product-resume"]
    if (resume["result"] != "success" or resume["outputs"].get("wave_failed") != "false"
            or resume["outputs"].get("full_reuse") not in ("true", "false")):
        raise ValueError("SDK completion requires successful original product resume")
    initial = _state(resume["outputs"], runtime_wave="0", sdk_wave="")
    if all(jobs[name]["result"] == "skipped" for name in _JOBS[1:]):
        if resume["outputs"]["full_reuse"] != "true":
            raise ValueError("Skipped continuations require explicit original full reuse")
        return initial

    direct = resume["outputs"].get("native_sdk_direct", "false")
    if direct not in ("true", "false"):
        raise ValueError("SDK completion native prefix election is malformed")
    if direct == "true":
        outputs = resume["outputs"]
        planned = jobs["sdk-plan"]
        skipped_prefix = ("runtime-continuation", "runtime-aggregate-continuation",
                          "sdk-ios-binary-plan", "sdk-ios-binary", "sdk-collect-3")
        if (any(jobs[name]["result"] != "skipped" for name in skipped_prefix)
                or outputs.get("runtime_workers_required") != "false"
                or outputs.get("runtime_matrix") != '{"include":[]}'
                or outputs.get("aggregate_payload_complete") != "true"
                or outputs["full_reuse"] != "false"
                or planned["result"] != "success"
                or planned["outputs"].get("ios_validation_direct") != "true"
                or planned["outputs"].get("sdk_workers_required") != "false"
                or _state(planned["outputs"]) != initial
                or _state(jobs["sdk-native-result"]["outputs"]) != initial):
            raise ValueError("SDK completion direct prefix contradicts its completed election")
        for field in ("aggregate_key", "aggregate_receipt_sha256"):
            require_sha256(outputs.get(field), "Completed native " + field)
        # Routing only: final capture/replay still authenticates the exact original state.
        parent, handoff = initial, "true"
    else:
        runtime, aggregate = jobs["runtime-continuation"], jobs["runtime-aggregate-continuation"]
        if runtime["result"] != "success":
            raise ValueError("SDK completion Runtime continuation did not succeed")
        parent = _state(runtime["outputs"], sdk_wave="")
        if parent["state_wave"] == "5" or (parent["state_wave"] == "0" and parent != initial):
            raise ValueError("SDK completion Runtime continuation differs from its original wave")
        handoff = runtime["outputs"].get("sdk_handoff_required")
        aggregate_state = runtime["outputs"].get("aggregate_state")
        if handoff not in ("true", "false") or aggregate_state not in ("not-selected", "ready", "completed"):
            raise ValueError("SDK completion Runtime election is incomplete")
        expected_required = "true" if aggregate_state == "ready" else "false"
        if runtime["outputs"].get("aggregate_required") != expected_required:
            raise ValueError("Runtime aggregate election contradicts its state")
        if aggregate_state == "not-selected":
            if aggregate["result"] != "skipped":
                raise ValueError("Unelected Runtime aggregate continuation executed")
        else:
            if (aggregate["result"] != "success"
                    or aggregate["outputs"].get("aggregate_payload_complete") != "true"):
                raise ValueError("Selected Runtime aggregate continuation is incomplete")
            aggregate_parent = _state(aggregate["outputs"], sdk_wave="")
            if (aggregate_state == "ready" and aggregate_parent["state_wave"] != "5"
                    or aggregate_state == "completed" and aggregate_parent != parent):
                raise ValueError("Runtime aggregate continuation differs from its elected parent")
            parent = aggregate_parent

        binary_plan, binary, collected = (jobs[name] for name in
            ("sdk-ios-binary-plan", "sdk-ios-binary", "sdk-collect-3"))
        required = binary_plan["outputs"].get("sdk_workers_required")
        if binary_plan["result"] != "success" or required not in ("true", "false"):
            raise ValueError("SDK completion iOS binary election is incomplete")
        expected = "success" if required == "true" else "skipped"
        if binary["result"] != expected or collected["result"] != expected:
            raise ValueError("SDK completion iOS binary work differs from its election")
        if required == "true":
            if collected["outputs"].get("wave_failed") != "false":
                raise ValueError("SDK completion iOS binary collection retained failures")
            parent = _state(collected["outputs"], runtime_wave="0", sdk_wave="3")

    planned, native, validation, final, core_binary, core_package, core_validation, core_metadata = (jobs[name] for name in
        ("sdk-plan", "sdk-native-result", "sdk-ios-validation-result", "sdk-ios-metadata-result",
         "sdk-core-binary-wave", "sdk-core-package-wave", "sdk-core-validation-wave",
         "sdk-core-metadata-wave"))
    if native["result"] != "success":
        raise ValueError("SDK completion final native gate did not succeed")
    if validation["result"] != "success":
        raise ValueError("SDK completion final iOS validation gate did not succeed")
    if final["result"] != "success":
        raise ValueError("SDK completion final iOS metadata gate did not succeed")
    if handoff == "true":
        if (planned["result"] != "success"
                or planned["outputs"].get("sdk_workers_required") not in ("true", "false")):
            raise ValueError("Required SDK handoff planning did not succeed")
        _state(planned["outputs"])
        native_state = _state(native["outputs"])
        validation_state = _state(validation["outputs"])
        final_state = _state(final["outputs"])
        if (native_state["sdk_state_wave"] in ("9", "10")
                or validation_state["sdk_state_wave"] == "10"
                or (validation_state != native_state and validation_state["sdk_state_wave"] != "9")):
            raise ValueError("Final iOS validation state differs from its original native parent or wave")
        if final_state != validation_state and final_state["sdk_state_wave"] != "10":
            raise ValueError("Final iOS metadata state differs from its original validation parent or wave")
        if core_binary["result"] != "success":
            raise ValueError("SDK completion Core binary gate did not succeed")
        core_state = _state(core_binary["outputs"])
        if core_state != final_state and core_state["sdk_state_wave"] != "11":
            raise ValueError("Core binary state differs from its original iOS metadata parent or wave")
        if core_package["result"] != "success":
            raise ValueError("SDK completion Core package gate did not succeed")
        package_state = _state(core_package["outputs"])
        if package_state != core_state and package_state["sdk_state_wave"] != "12":
            raise ValueError("Core package state differs from its original binary parent or wave")
        if core_validation["result"] != "success":
            raise ValueError("SDK completion Core validation gate did not succeed")
        validation_state = _state(core_validation["outputs"])
        if validation_state != package_state and validation_state["sdk_state_wave"] != "13":
            raise ValueError("Core validation state differs from its original package parent or wave")
        if core_metadata["result"] != "success":
            raise ValueError("SDK completion Core metadata gate did not succeed")
        metadata_state = _state(core_metadata["outputs"])
        if metadata_state != validation_state and metadata_state["sdk_state_wave"] != "14":
            raise ValueError("Core metadata state differs from its original validation parent or wave")
        parent = metadata_state
        for name, wave in (("sdk-android-binary-result", "15"),
                           ("sdk-android-package-result", "16"),
                           ("sdk-android-validation-result", "17"),
                           ("sdk-android-metadata-result", "18")):
            android = jobs[name]
            if android["result"] != "success":
                raise ValueError("SDK completion Android gate did not succeed: " + name)
            current = _state(android["outputs"])
            if current != parent and current["sdk_state_wave"] != wave:
                raise ValueError("Android state differs from its original predecessor or wave: " + name)
            parent = current
        checkpoint = jobs["sdk-android-metadata-result"]["outputs"].get("checkpoint", "")
        if type(checkpoint) is not str or len(checkpoint.encode("utf-8")) > 16 * 1024 or "\n" in checkpoint or "\r" in checkpoint:
            raise ValueError("Final SDK checkpoint must be a bounded single-line selector")
        if checkpoint:
            selected = load_json_bytes(checkpoint.encode("utf-8"))
            source = selected.get("source") if type(selected) is dict else None
            if (parent["state_wave"], parent["sdk_state_wave"]) != ("0", "18"):
                # No-work Android results preserve earlier checkpoint hints.
                # This final edge authenticates none of them; keep the prior
                # flat-state behavior, but never attach C18 to an older state.
                if type(source) is dict and source.get("jobName") == "product-validation / sdk-android-metadata-result / sdk-collect-18":
                    raise ValueError("Final SDK checkpoint differs from its selected collector state")
                return parent
            if (type(selected) is not dict or selected.get("kind") != "sdk-checkpoint" or type(source) is not dict
                    or source.get("jobName") != "product-validation / sdk-android-metadata-result / sdk-collect-18"
                    or (parent["state_wave"], parent["sdk_state_wave"]) != ("0", "18")
                    or type(source.get("artifactId")) is not int
                    or str(source["artifactId"]) != parent["artifact_id"]
                    or source.get("artifactSha256") != parent["artifact_digest"]):
                raise ValueError("Final SDK checkpoint differs from its selected collector state")
            parent = {**parent, "checkpoint": checkpoint}
        return parent
    if (planned["result"] != "skipped" or any(_locator(native["outputs"]).values())
            or any(_locator(validation["outputs"]).values())
            or any(_locator(final["outputs"]).values())
            or core_binary["result"] != "skipped" or any(_locator(core_binary["outputs"]).values())
            or core_package["result"] != "skipped" or any(_locator(core_package["outputs"]).values())
            or core_validation["result"] != "skipped" or any(_locator(core_validation["outputs"]).values())
            or core_metadata["result"] != "skipped" or any(_locator(core_metadata["outputs"]).values())
            or any(jobs[name]["result"] != "skipped" or any(_locator(jobs[name]["outputs"]).values())
                   for name in ("sdk-android-binary-result", "sdk-android-package-result",
                                "sdk-android-validation-result", "sdk-android-metadata-result"))):
        raise ValueError("Unexpected SDK handoff state without its election")
    return parent


def _join_owner(instance):
    from products.registry import NATIVE_BINDINGS

    if instance.product != "sdk" or (instance.component, instance.phase) == ("sdk-ios", "binary"):
        return None
    if instance.component == "csharp" and instance.phase == "binary":
        return "csharp"
    if instance.component in NATIVE_BINDINGS:
        return "native"
    return instance.component.removeprefix("sdk-")


def _join_lineage(transport, path):
    # The observed parent chain includes every newly elected collector, including JS wave 1.
    current = transport
    for expected in reversed(path):
        if (not current or str(current["artifact"]["id"]) != expected["artifact_id"]
                or current["artifact"]["digest"] != expected["artifact_digest"]
                or str(current.get("stateWave", 0)) != expected["state_wave"]
                or str(current.get("sdkStateWave", "")) != expected["sdk_state_wave"]):
            raise ValueError("SDK family has a foreign or missing parent upload")
        current = current.get("referenceBase")


def _join_delta(family, parent, state, inherited):
    if (state.producer != parent.producer or state.plan != parent.plan
            or state.requested != parent.requested or state.closure != parent.closure
            or state.prior_by_instance.keys() != parent.prior_by_instance.keys()):
        raise ValueError("SDK family belongs to a foreign campaign or selection")
    carrier = state.prior_carrier_phases
    if state.sources.keys() != carrier.keys():
        raise ValueError("Incomplete SDK family source inventory")
    for instance, row in inherited.items():
        if carrier.get(instance) != row:
            raise ValueError("SDK family changed inherited carrier identity or provenance")
    additions = {i: row for i, row in carrier.items() if i not in inherited}
    if any(_join_owner(i) != family for i in additions):
        raise ValueError("SDK family changed an unrelated phase")
    if not additions or any(_join_owner(i) == family and i not in carrier for i in parent.closure):
        raise ValueError("Incomplete SDK family or unexpected upload")
    return additions


def _join_evidence(source, output, inherited, additions):
    """Preserve inherited bytes, including external carriers which the planner does not decide."""
    from products.inventory import regular_file_inventory, require_regular_directory, snapshot_regular_tree
    from products.sdk_apple_validation_inputs import load_sdk_apple_validation_evidence
    from products.sdk_validation_inputs import load_sdk_validation_evidence
    from sdk_maven_evidence import load_sdk_maven_evidence
    from sdk_metadata_evidence import load_sdk_metadata_evidence

    def files(directory):
        return regular_file_inventory(directory, allow_empty=True)

    def transfer(directory, target, before):
        snapshot_regular_tree(directory, target, allow_empty=True)
        if files(target) != before or files(directory) != before:
            raise ValueError("SDK family evidence changed during retention")

    carried = {}
    for name in ("native-runtime-evidence", "adapter-runtime-evidence", "runtime-aggregate-release-evidence"):
        directory = source / name
        if directory.exists() or directory.is_symlink():
            carried[name] = files(directory)
            if inherited is None:
                transfer(directory, output / name, carried[name])
            elif inherited.get(name) != carried[name]:
                raise ValueError("SDK family changed inherited evidence")
    eligible = {row["receiptSha256"] for row in additions.values()}
    for name, load in (("sdk-validation-evidence", load_sdk_validation_evidence),
                       ("sdk-apple-validation-evidence", load_sdk_apple_validation_evidence),
                       ("sdk-maven-evidence", load_sdk_maven_evidence),
                       ("sdk-metadata-evidence", load_sdk_metadata_evidence)):
        directory = source / name
        if not directory.exists() and not directory.is_symlink():
            continue
        require_regular_directory(directory, "SDK evidence carriers")
        target = output / name
        index = len(list(target.iterdir())) if target.exists() else 0
        for child in sorted(directory.iterdir()):
            before = files(child)
            identities = {(name, row["receiptSha256"]) for row in load(child)}
            if not identities or identities & carried.keys():
                raise ValueError("Missing or repeated SDK evidence receipt")
            carried.update(dict.fromkeys(identities, before))
            if inherited is not None:
                if identities <= inherited.keys():
                    continue
                if any(digest not in eligible for _, digest in identities):
                    raise ValueError("Unrelated SDK evidence receipt")
            transfer(child, target / str(index), before)
            index += 1
    if inherited is not None and any(carried.get(k) != before for k, before in inherited.items()):
        raise ValueError("SDK family omitted or changed inherited evidence")
    return carried


def _join_objects(state, phases, output):
    import product_reuse as products
    from runtime_reference_transport import _copy_exact

    if state.completed_frozen is not None:
        return products._stage_completed_objects(phases.values(), state.sources, output, state.completed_frozen)
    staged = {}
    for instance, phase in phases.items():
        source = state.sources[instance]
        target = output / "original-objects" / products.object_relative_path(
            phase["buildKey"], phase["receiptSha256"])
        _copy_exact(source, target, {"bytes": source.stat().st_size, "sha256": phase["objectSha256"]})
        staged[instance] = target
    return staged


def _join_replay(parent, phases, sources, output, root, replay):
    import product_reuse as products
    from products.inventory import write_canonical_json
    from products.restore import write_carrier

    if any(i.product == "sdk" and i not in phases for i in parent.closure):
        raise ValueError("Incomplete SDK family closure")
    selected = tuple(sorted(phases))
    resolution = dict(schemaVersion=1, result="complete", fullReuse=True,
                      phases=[phases[key] for key in selected], matrices=dict(contract=[], runtime=[], sdk=[]))
    result = products._scoped_reuse_result(parent.prior, {i for i in parent.closure if i.product != "sdk"})
    result["phases"] = [
        {**phases[key], "state": "retained", "source": None, "transportSource": None, "misses": []}
        if key in phases else parent.prior_by_instance[key] for key in parent.closure]
    products._validate_reuse_result(result, parent.requested, require_complete=False,
        sdk_runtime_external=parent.rebased_request.get("sdkRuntimeSource") == "released-default")
    write_carrier(output / ("carrier" if result["fullReuse"] else "reused-carrier"),
                  resolution, selected, sources, parent.consumer, object_root=output,
                  completed_frozen=parent.completed_frozen)
    write_canonical_json(output / "producer.json", parent.producer)
    write_canonical_json(output / "reuse-wave-result.json", result)
    combined = replay(output.parent, output)
    if combined.prior_carrier_phases != phases or combined.prior != result:
        raise ValueError("Replayed SDK join differs from its verified records")
    request = dict(combined.rebased_request)
    request["availableObjects"] = products._available_object_records(phases, sources, root)
    request["runtimeValidationEvidence"] = products._materialize_runtime_validation_handoffs(
        parent.closure, phases, sources, output / "runtime-validation-handoffs", root,
        completed_frozen=parent.completed_frozen, capture_deferred_object=parent.capture_deferred_object)
    for key, records in (
        ("nativeRuntimeComparisonEvidence", products._retained_native_handoffs(output, root)),
        (products._ADAPTER_REQUEST_KEY, products._retained_native_handoffs(output, root, adapter=True)),
        (products._AGGREGATE_REQUEST_KEY, products._retained_aggregate_handoffs(output, root)),
        ("sdkValidationEvidence", products._retained_sdk_handoffs(output, root)),
        ("sdkAppleValidationEvidence", products._retained_apple_handoffs(output, root)),
    ):
        products._merge_native_comparison_records(request, records, key=key)
    write_canonical_json(output / "reuse-wave-request.json", request)
    products._write_ready_plans(output, combined.prior_ready_plans)
    return combined


def join_sdk_families(needs, plan, *, repository_root, environ, trusted_workflow_sha, consume,
                      sdk_validation_tooling=None, completed_frozen=None, sdk_apple_validation_policy=None,
                      sdk_facade_metadata_admission=None, sdk_android_metadata_admission=None):
    """Private, full-scope replay. No workflow entry point, upload or new checkpoint authority."""
    from contextlib import contextmanager
    from pathlib import Path
    from tempfile import TemporaryDirectory
    import product_reuse as products
    from products.inventory import regular_file_inventory
    from products.signing_isolation import require_no_signing_secret
    from runtime_reference_transport import _exceeds_expanded_bounds

    require_no_signing_secret(environ)
    paths = family_paths(needs)
    if needs["sdk-android-metadata-result"]["outputs"].get("checkpoint"):
        raise ValueError("A final checkpoint must be verified by the original completion route")
    root = repository_root.resolve(strict=True)

    def replay(original, state):
        return products._verified_product_state(original / "product-resume-inputs/plan/impact-plan.json",
            original / "product-resume-state", state, root, environ, sdk_validation_tooling,
            sdk_original_workflow_sha=trusted_workflow_sha, completed_frozen=completed_frozen,
            sdk_apple_validation_policy=sdk_apple_validation_policy,
            sdk_facade_metadata_admission=sdk_facade_metadata_admission,
            sdk_android_metadata_admission=sdk_android_metadata_admission)

    @contextmanager
    def capture(path):
        with TemporaryDirectory(dir=root) as temporary:
            target = Path(temporary) / "capture"
            locator = path[-1]
            sdk = locator["sdk_state_wave"]
            transport = products.capture_runtime_resume_upload(plan, target,
                artifact_id=int(locator["artifact_id"]), artifact_sha256=locator["artifact_digest"],
                state_wave=int(locator["state_wave"]), sdk_state_wave=int(sdk) if sdk else None,
                trusted_workflow_sha=trusted_workflow_sha, repository_root=root, environ=environ,
                token=environ["GITHUB_TOKEN"], allow_earlier_attempt=True, completed_frozen=completed_frozen)
            _join_lineage(transport, path)
            original = target / "original"
            state = original / ("runtime-state" if sdk or locator["state_wave"] != "0" else "product-resume-state")
            if (state / "wave-failures.json").exists():
                raise ValueError("Failed SDK collection cannot enter the join")
            yield replay(original, state), original, state

    @products.collection_admission_scope
    def join(handoff):
        output = handoff / "runtime-state"
        output.mkdir()
        with capture(paths["ios"][:1]) as (parent, base, state_root):
            for name in ("product-resume-inputs", "product-resume-state"):
                products.snapshot_reuse_inputs(base / name, handoff / name, completed_frozen=completed_frozen)
            phases = dict(parent.prior_carrier_phases)
            sources = _join_objects(parent, phases, output)
            evidence = _join_evidence(state_root, output, None, phases)
        # Each successor authenticates the exact predecessor plus only its own additions.
        rows = {None: parent.prior_carrier_phases}
        carriers = {None: evidence}
        for family, (previous, _) in FAMILIES.items():
            path = paths[family]
            inherited = rows[previous]
            if len(path) == (len(paths[previous]) if previous else 1):
                rows[family], carriers[family] = inherited, carriers[previous]
                continue
            with capture(path) as (state, _, state_root):
                added = _join_delta(family, parent, state, inherited)
                if phases.keys() & added.keys():
                    raise ValueError("Duplicate SDK family phase")
                rows[family] = state.prior_carrier_phases
                carriers[family] = _join_evidence(state_root, output, carriers[previous], added)
                sources.update(_join_objects(state, added, output))
                phases.update(added)
        combined = _join_replay(parent, phases, sources, output, root, replay)
        inventory = regular_file_inventory(handoff, allow_empty=True)
        if len(inventory) > 16_384 or _exceeds_expanded_bounds(inventory):
            raise ValueError("SDK join exceeds expanded reference bounds")
        return consume(handoff, combined)

    # Own one private verification lifetime, including references in Apple validation carriers.
    # A nested caller may not substitute a different package recapture authority.
    from products.restore import verification_session
    from sdk_ios_original_validation import package_reference_recapture
    with verification_session(), package_reference_recapture(
            trusted_workflow_sha=trusted_workflow_sha, environ=environ, token=environ["GITHUB_TOKEN"]), \
            TemporaryDirectory(dir=root) as directory:
        return join(Path(directory))


# Each family evaluates all of its own ready rows in the same authenticated
# SDK plan. These are routing hints only. Never pass them as completed objects.
BRANCHES = {
    "javascript": ("javascript", "javascript-metadata"),
    "native": ("csharp-binary", "native-package", "native-validation", "native-metadata"),
    "ios": ("ios-package", "ios-validation", "ios-metadata"),
    "core": ("core-binary", "core-package", "core-validation", "core-metadata",
             "android-binary", "android-package", "android-validation", "android-metadata"),
}


def family_elections(name, bound, locator, expected):
    import json
    from .sdk_native_continuation import select
    from products.inventory import canonical_json_bytes, sha256_bytes
    from products.registry import PhaseInstanceId

    if name not in BRANCHES:
        raise ValueError("Unknown SDK branch")
    stages = {}
    seen = set()
    for family in BRANCHES[name]:
        election = select(bound, locator, expected, family=family)
        rows = json.loads(election["sdk_matrix"])["include"]
        for row in rows:
            identity = PhaseInstanceId(*(row[key] for key in ("product", "component", "phase", "target")))
            if identity in seen:
                raise ValueError("Duplicated SDK family election")
            seen.add(identity)
        stages[family] = election
    digest = sha256_bytes(canonical_json_bytes(dict(branch=name, parent=bound, stages=stages)))
    return seen, digest, stages


def run_family_projection(name, environment):
    """Observe the four independent elections. No upload, evidence or authority."""
    import json
    from pathlib import Path
    from .sdk_native_continuation import context
    from products.registry import PhaseInstanceId
    from reuse import github_output

    plan = json.loads(environment["SDK_PARENT"])
    locator = _state(plan)
    expected = context(environment)
    bound = json.loads(plan["routing"])
    if name != "join":
        selected, digest, _ = family_elections(name, bound, locator, expected)
        github_output(Path(environment["GITHUB_OUTPUT"]), {"digest": digest})
        print(f"SDK {name} has {len(selected)} ready phases")
        return
    selected = set()
    failed = []
    outputs = {}
    for branch in BRANCHES:
        rows, digest, stages = family_elections(branch, bound, locator, expected)
        if branch in ("native", "ios"):
            worker = stages[BRANCHES[branch][0]]
            outputs[branch + "_required"] = worker["sdk_workers_required"]
            outputs[branch + "_matrix"] = worker["sdk_matrix"]
        if (environment[branch.upper() + "_STATUS"] != "success"
                or environment.get(branch.upper() + "_DIGEST") != digest or selected & rows):
            failed.append(branch)
        selected.update(rows)
    if failed:
        raise ValueError("Failed or inconsistent SDK elections " + ", ".join(failed))
    ready = {PhaseInstanceId(*(row[key] for key in ("product", "component", "phase", "target")))
             for row in bound["decisions"]["ready"]}
    if selected != ready:
        raise ValueError("SDK branches do not cover the exact ready frontier")
    github_output(Path(environment["GITHUB_OUTPUT"]), outputs)
    with Path(environment["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        print(f"Four SDK families checked {len(selected)} ready phases. C# and iOS may start early. "
              "Collectors repeat each election before admission.", file=summary)
