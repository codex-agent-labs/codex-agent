"""Pure native workflow routing, not state authentication or product admission.

Ready plans must come from the existing authenticated replay. Needs are workflow
job results; consumers must still recapture and authenticate returned locators.
This final gate never schedules or suppresses sibling-failure collection.
"""

from pathlib import Path
import re
import json
import os
import tempfile
import sys

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from products.inventory import (
    require_array, require_exact_keys, require_integer, require_object,
    require_sha256, require_string,
)
from products.receipt import compute_build_key, validate_receipt_inputs
from products.registry import NATIVE_BINDINGS, PHASE_INSTANCE_IDS, PhaseInstanceId
from products.inventory import canonical_json_bytes
from products.receipt import validate_producer
from reuse import github_output
from products.restore import PHASE_PLAN_KEYS
from sdk_native_prepare import validate_anchor


_IDENTITY = ("product", "component", "phase", "target")
_LOCATOR = ("artifact_id", "artifact_digest", "state_wave", "sdk_state_wave")
from sdk_phase import SDK_FAMILY_INSTANCES, SDK_FAMILY_ROUTES

_STAGES = {row.stage: (row.predecessor, row.election, row.workers, row.collector, str(row.wave))
           for row in SDK_FAMILY_ROUTES}

# These jobs ordinarily just forward sdk-plan when no earlier SDK family is ready.
_IOS_PREFIX_RESULTS = (
    "sdk-javascript", "sdk-javascript-metadata-result", "sdk-csharp-binary-result",
    "sdk-native-packages", "sdk-ios-packages", "sdk-native-validation-result",
)


def select_ios_ready_prefix(needs):
    """Collapse an elected no-work prefix; the iOS consumer still authenticates it."""
    planned = _job(needs, "sdk-plan")
    if planned["outputs"].get("ios_validation_direct") != "true":
        return select_native_state(needs, stage="metadata")
    if planned["result"] != "success" or planned["outputs"].get("sdk_workers_required") != "false":
        raise ValueError("Direct iOS validation requires a successful no-work SDK prefix election")
    for name in (*_IOS_PREFIX_RESULTS, "sdk-native-metadata-plan", "sdk-native-metadata", "sdk-collect-8"):
        job = _job(needs, name)
        if job["result"] != "skipped" or any(_locator(job["outputs"]).values()):
            raise ValueError("Direct iOS validation cannot bypass an executed prefix job: " + name)
    state = forward_routing(planned["outputs"], planned["outputs"])
    if not state["artifact_id"] or not state.get("routing"):
        raise ValueError("Direct iOS validation requires the unchanged planned state and routing")
    return state


def select_preparation_anchor(ready_plans):
    """Choose one unchanged native diagnostic anchor from verified ready plans."""
    seen, candidates = set(), []
    for plan in require_array(ready_plans, "Native continuation ready plans"):
        require_exact_keys(plan, PHASE_PLAN_KEYS, "Native continuation ready plan")
        if require_integer(plan["schemaVersion"], "Ready plan schema", 1) != 1:
            raise ValueError("Unsupported ready plan schema")
        identity = PhaseInstanceId(*(require_string(plan[name], "Ready plan " + name) for name in _IDENTITY))
        if identity not in PHASE_INSTANCE_IDS or identity in seen:
            raise ValueError("Unknown or duplicate ready plan identity")
        seen.add(identity)
        key = require_sha256(plan["buildKey"], "Ready plan build key")
        validate_receipt_inputs(plan["inputs"])
        if identity.product == "sdk" and identity.component in NATIVE_BINDINGS:
            validate_anchor(plan)
            candidates.append(plan)
        elif compute_build_key(**{name: plan[name] for name in (*_IDENTITY, "inputs")}) != key:
            raise ValueError("Ready plan identity or inputs differ from its build key")
    if not candidates:
        return dict(preparation_required=False, component="", phase="", target="", build_key="")
    priority = {"package": 0, "validation": 1, "metadata": 2}
    plan = min(candidates, key=lambda row: (priority[row["phase"]], *(row[name] for name in _IDENTITY)))
    return dict(preparation_required=True, component=plan["component"], phase=plan["phase"],
                target=plan["target"], build_key=plan["buildKey"])


def _job(needs, name):
    job = require_object(needs.get(name), "Native continuation job " + name)
    if job.get("result") == "abandoned":  # GitHub never gave the job a machine; the jobs API says "cancelled"
        job = {**job, "result": "cancelled"}
    if job.get("result") not in ("success", "failure", "cancelled", "skipped"):
        raise ValueError("Native continuation job is missing or still running: " + name)
    require_object(job.get("outputs"), "Native continuation job outputs " + name)
    return job


def _locator(outputs):
    result = {name: outputs.get(name, "") for name in _LOCATOR}
    if any(type(value) is not str for value in result.values()):
        raise ValueError("Native state locator fields must be strings")
    if not any(result.values()):
        return result
    if (not re.fullmatch(r"[1-9][0-9]*", result["artifact_id"])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", result["artifact_digest"])
            or result["state_wave"] not in ("0", "1", "2", "3", "4", "5")
            or result["sdk_state_wave"] not in ("", *(str(wave) for wave in range(1, 20)))
            or (result["sdk_state_wave"] and result["state_wave"] != "0")):
        raise ValueError("Invalid native state artifact identity or wave")
    return result


def forward_routing(locator, outputs):
    """Forward a job hint only with its exact immutable state locator."""
    state = _locator(locator)
    routing = outputs.get("routing")
    if routing:
        import json
        if type(routing) is not str or len(routing.encode()) > 128 * 1024 or "\n" in routing or "\r" in routing:
            raise ValueError("Invalid routing control")
        value = json.loads(routing)
        if type(value) is not dict or value.get("locator") != state:
            raise ValueError("Routing control differs from the selected state")
        state["routing"] = routing
    return state


def never_acquired(job):
    """True only for a completed job that no runner ever picked up."""
    return (type(job) is dict and job.get("status") == "completed" and job.get("conclusion") == "cancelled"
            and job.get("runner_id") in (0, None) and not job.get("runner_name") and job.get("steps") == [])


def acquired_requests(jobs):
    """Drop unacquired requests beside another request of the same job; keep one if all were lost."""
    started = [job for job in jobs if not never_acquired(job)]
    return started or jobs[-1:]


def _worker_name(component, phase, target):
    # Core workers live in their own child workflow, without the extra "sdk-".
    return ("" if component == "sdk-core" else "sdk-") + f"{component}-{phase}-{target}"


def lost_rows(matrix, jobs, *, prefix="product-validation / "):
    """Return the elected rows whose every request so far was never acquired."""
    import product_reuse as products
    rows = matrix.get("include") if type(matrix) is dict and set(matrix) == {"include"} else None
    if type(rows) is not list or not rows or any(type(row) is not dict for row in rows):
        raise ValueError("Lost-runner election requires its original worker matrix")
    lost = []
    for row in rows:
        key = require_sha256(row.get("buildKey"), "Lost-runner worker key")
        name = _worker_name(row["component"], row["phase"], row["target"])
        matches = products._matching_ci_jobs(jobs, prefix + name, expected_build_key=key)
        if len(matches) != 1:
            raise ValueError("Lost-runner worker is missing or ambiguous")
        if never_acquired(matches[0]):
            lost.append(row)
    return {"include": lost}


def request_lost_workers():
    """Elect a second request for workers GitHub never gave a machine.

    GitHub cancels a hosted job after about 15 minutes when none is free. This
    routes work only; the collector still authenticates every upload.
    """
    import product_reuse as products
    run = require_integer(int(os.environ["GITHUB_RUN_ID"]), "Lost-runner run", 1)
    attempt = require_integer(int(os.environ["GITHUB_RUN_ATTEMPT"]), "Lost-runner attempt", 1)
    jobs = products.paginated_items(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}/attempts/{attempt}/jobs",
        "jobs", os.environ["GITHUB_TOKEN"])
    lost = lost_rows(json.loads(os.environ["WORKER_MATRIX"]), jobs,
                     prefix=os.environ.get("WORKER_PREFIX", "product-validation / "))
    for row in lost["include"]:
        print(f"::warning::[lost-runner] requesting {row['component']} {row['phase']} {row['target']} again on {row['runner']}")
    github_output(Path(os.environ["GITHUB_OUTPUT"]), {
        "sdk_matrix": canonical_json_bytes(lost).decode().strip() if lost["include"] else ""})


def recovered_workers():
    """Permit parity after cancellations only for proven replacements in this attempt.

    A successful repeat does not remove the cancelled ancestor from the Actions
    job-level wildcard. The normal completion and parity evidence is still required.
    """
    import product_reuse as products
    from datetime import datetime
    run = require_integer(int(os.environ["GITHUB_RUN_ID"]), "Recovery run", 1)
    attempt = require_integer(int(os.environ["GITHUB_RUN_ATTEMPT"]), "Recovery attempt", 1)
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}/attempts/{attempt}/jobs"
    by_name, seen, count = {}, set(), None
    while count is None or len(seen) < count:
        page = products.api_json(f"{url}?per_page=100&page={1 + len(seen) // 100}", os.environ["GITHUB_TOKEN"])
        total = require_integer(page.get("total_count"), "Attempt job count", 1)
        jobs = require_array(page.get("jobs"), "Attempt jobs")
        if count not in (None, total) or len(jobs) != min(100, total - len(seen)):
            raise ValueError("Incomplete or changing attempt jobs")
        count = total
        for job in jobs:
            require_object(job, "Attempt job")
            identity = require_integer(job.get("id"), "Attempt job ID", 1)
            if identity in seen or job.get("run_id") != run or job.get("run_attempt") != attempt:
                raise ValueError("Duplicate job or wrong recovery attempt")
            seen.add(identity)
            name = require_string(job.get("name"), "Attempt job name")
            # Only the original Core binary uses a literal matrix name. Its
            # replacement is plain. Keep other and malformed cancellations fatal.
            base, _, suffix = name.partition(" (sha256:")
            if (base == "product-validation / sdk-core-binary-wave / sdk-core-binary-common"
                    and re.fullmatch(r"(?:[0-9a-f]{32,63}|[0-9a-f]{64}(?:, ?)?)\.\.\.", suffix)):
                name = base
            by_name.setdefault(name, []).append(job)
    allowed = {
        route.collector_job.removesuffix(route.collector) + _worker_name(item.component, item.phase, item.target)
        for route in SDK_FAMILY_ROUTES
        if route.family in {"ios-validation", "ios-metadata", "core-binary", "core-validation"}
        for item in SDK_FAMILY_INSTANCES[route.family]
    }
    losses = {name for name, rows in by_name.items() if any(row.get("conclusion") == "cancelled" for row in rows)}
    if not losses <= allowed:
        raise ValueError("Recovery requires only supported lost-worker cancellations")
    for name in losses:
        rows = by_name[name]
        lost = [row for row in rows if never_acquired(row)]
        started = [row for row in rows if not never_acquired(row)]
        if len(lost) not in (1, 2) or len(started) != 1:
            raise ValueError("Missing or ambiguous lost-worker replacement: " + name)
        worker = started[0]
        require_integer(worker.get("runner_id"), "Replacement runner ID", 1)
        require_string(worker.get("runner_name"), "Replacement runner name")
        if (worker.get("status") != "completed" or worker.get("conclusion") != "success"
                or not require_array(worker.get("steps"), "Replacement steps")):
            raise ValueError("Unsuccessful lost-worker replacement: " + name)
        start = datetime.strptime(require_string(worker.get("started_at"), "Replacement start"), "%Y-%m-%dT%H:%M:%SZ")
        for row in lost:
            end = datetime.strptime(require_string(row.get("completed_at"), "Cancellation time"), "%Y-%m-%dT%H:%M:%SZ")
            if start < end:
                raise ValueError("Worker started before the lost request was cancelled: " + name)
    return bool(losses)


def _after_lost_runners(needs, name, workers):
    """Use the last repeated request when GitHub gave the first ones no machine.

    A worker that ran and failed makes the result "failure", which no repeat can
    replace. The collector still requires every elected upload to be complete.
    """
    for number in ("1", "2"):
        repeated = needs.get(f"{name}-retry-{number}")
        if repeated is None:
            continue
        repeated = _job(needs, f"{name}-retry-{number}")
        if repeated["result"] == "skipped":
            break
        if workers["result"] not in ("cancelled", "failure"):
            raise ValueError("Workers were requested again without a lost runner")
        if workers["result"] == "cancelled":
            workers = repeated
    return workers


# Only these serial edges cross otherwise independent SDK families. The parallel
# caller must join and verify all families before completion. Serial is the default.
_PARALLEL_PARENT = {
    "csharp-binary": "sdk-plan", "ios-package": "sdk-plan", "core-binary": "sdk-plan",
    "validation": "sdk-native-packages", "ios-validation": "sdk-ios-packages",
}


def select_native_state(needs, *, stage, parallel=False):
    """Return a collected locator or the exact unchanged parent after final gates.

    Preparation is independent of package misses. Its original locator tuple is
    forwarded separately by the workflow and is never reconstructed here.
    """
    if type(parallel) is not bool or type(stage) is not str or stage not in _STAGES:
        raise ValueError("Unknown native continuation stage")
    require_object(needs, "Native continuation needs")
    parent_name, election_name, workers_name, collector_name, wave = _STAGES[stage]
    if parallel and stage in _PARALLEL_PARENT:
        if parent_name == election_name:
            election_name = _PARALLEL_PARENT[stage]
        parent_name = _PARALLEL_PARENT[stage]
    parent, election, workers, collector = (_job(needs, name) for name in
        (parent_name, election_name, workers_name, collector_name))
    if stage in ("csharp-binary", "ios-package") and (
            "sdk-family-decision" in needs or workers_name + "-early" in needs or "sdk-family-join" in needs):
        decision = _job(needs, "sdk-family-decision")
        joined = _job(needs, "sdk-family-join")
        early = _job(needs, workers_name + "-early")
        mode = decision["outputs"].get("mode")
        if decision["result"] == "skipped" and not mode and not _locator(parent["outputs"])["artifact_id"]:
            # No SDK handoff. The ordinary empty-parent check below still
            # requires every election, worker and collector to be skipped.
            mode = "serial"
        elif decision["result"] != "success" or mode not in ("serial", "parallel"):
            raise ValueError("Missing SDK family decision")
        if mode == "parallel":
            prefix = "native" if stage == "csharp-binary" else "ios"
            if (joined["result"] != "success" or workers["result"] != "skipped"
                    or not election["outputs"].get("sdk_matrix")
                    or election["outputs"]["sdk_matrix"] != joined["outputs"].get(prefix + "_matrix")
                    or election["outputs"].get("sdk_workers_required") != joined["outputs"].get(prefix + "_required")):
                raise ValueError("SDK family result differs from the original early election")
            workers = early
        elif early["result"] != "skipped" or joined["result"] != "skipped":
            raise ValueError("Unexpected SDK family result during serial execution")
    if parent["result"] != "success":
        raise ValueError("Native predecessor gate failed")
    state = _locator(parent["outputs"])
    if stage == "ios-validation":
        planned = _job(needs, "plan")
        native = _job(needs, "sdk-ios-validation-native")
        direct = planned["outputs"].get("native_ios_worker_ready", "")
        if direct not in ("", "true", "false"):
            raise ValueError("Native iOS worker election is malformed")
        if direct == "true":
            outputs = planned["outputs"]
            original = _locator(dict(artifact_id=outputs.get("native_resume_artifact_id", ""),
                artifact_digest=outputs.get("native_resume_artifact_digest", ""),
                state_wave="0", sdk_state_wave=""))
            if (planned["result"] != "success" or workers["result"] != "skipped"
                    or not original["artifact_id"] or state != original
                    or election["outputs"].get("sdk_workers_required") != "true"
                    or not outputs.get("native_ios_matrix")
                    or election["outputs"].get("sdk_matrix") != outputs["native_ios_matrix"]):
                raise ValueError("Native iOS worker differs from its exclusive planned election")
            workers = native
        elif native["result"] != "skipped":
            raise ValueError("Unexpected native iOS worker without its planned election")
    workers = _after_lost_runners(needs, workers_name, workers)
    preparation = _job(needs, "sdk-native-prepare") if stage == "package" else None
    apple_signing = tuple(_job(needs, name) for name in
        ("sdk-apple-signing-prepare", "sdk-apple-validation-attestation")) if stage == "ios-validation" else ()
    if not state["artifact_id"]:
        # The iOS prefix gate and its election share one successful job; an absent
        # parent must still skip its route step and every downstream operation.
        if parent_name == election_name and election["outputs"].get("sdk_workers_required", "") != "":
            raise ValueError("Unexpected native election without parent state")
        if any(job["result"] != "skipped" for job in
               (*((election,) if parent_name != election_name else ()), workers, collector,
                *apple_signing, *((preparation,) if preparation is not None else ()))):
            raise ValueError("Unexpected native jobs without parent state")
        return state
    if election["result"] != "success":
        raise ValueError("Native election did not complete")
    required = election["outputs"].get("sdk_workers_required")
    if required not in ("true", "false"):
        raise ValueError("Native worker election is incomplete")
    if preparation is not None:
        prepare = election["outputs"].get("preparation_required")
        if prepare not in ("true", "false") or (required == "true" and prepare != "true"):
            raise ValueError("Native preparation election is incomplete or inconsistent")
        if preparation["result"] != ("success" if prepare == "true" else "skipped"):
            raise ValueError("Native preparation did not match its election")
    expected = "success" if required == "true" else "skipped"
    signing_expected = expected
    if apple_signing and required == "true" and "sdk-ios-validation-outcome" in needs:
        outcome = _job(needs, "sdk-ios-validation-outcome")
        signing = outcome["outputs"].get("signing_required")
        if (outcome["result"] != "success" or signing not in ("true", "false")
                or outcome["outputs"].get("all_failed") != "false"):
            raise ValueError("Apple signing outcome failed or is incomplete")
        signing_expected = "success" if signing == "true" else "skipped"
    if any(job["result"] != signing_expected for job in apple_signing):
        raise ValueError("Apple preparation or attestation failed or differed from election")
    if workers["result"] != expected or collector["result"] != expected:
        raise ValueError("Native workers or collection failed or differed from election")
    if required == "false":
        return forward_routing(state, parent["outputs"])
    if collector["outputs"].get("wave_failed") != "false":
        raise ValueError("Native collection retained failed or incomplete siblings")
    return forward_routing({**collector["outputs"], "state_wave": "0", "sdk_state_wave": wave}, collector["outputs"])


def select_checkpoint_output(needs, previous, *, stage, enabled):
    """Route an untrusted selector after the existing state gate; never grant reuse."""
    if type(enabled) is not bool or stage not in _STAGES:
        raise ValueError("Checkpoint routing requires an explicit registered stage and mode")
    _, _, _, collector, wave = _STAGES[stage]
    issuer = _job(needs, "sdk-checkpoint-" + wave)

    def selector(value):
        if type(value) is not str or len(value.encode("utf-8")) > 16 * 1024 or "\n" in value or "\r" in value:
            raise ValueError("Checkpoint routing requires a bounded single-line selector")
        return value

    output, previous = selector(issuer["outputs"].get("checkpoint", "")), selector(previous)
    if not enabled:
        if issuer["result"] != "skipped" or output or previous:
            raise ValueError("Disabled checkpoints cannot execute or expose a selector")
        return ""
    select_native_state(needs, stage=stage)  # Includes exact no-worker/collector and sibling-failure gates.
    if _job(needs, collector)["result"] == "success":
        if issuer["result"] != "success" or not output:
            raise ValueError("Collected state requires its successful nonempty checkpoint result")
        return output
    if issuer["result"] != "skipped" or output:
        raise ValueError("Unchanged state must skip checkpoint issuance")
    return previous


def emit(plan, result, ready_plans, sources, request, root, environment, workflow_sha, output, *, runtime_wave=None,
         completed_frozen=None):
    """Called inside an authenticated transition, before its successful job gate."""
    import product_reuse as products
    from runtime_workflow import continuation_from_inspection
    ready = list(ready_plans)
    sdk_ready = [row for row in ready if row['product'] == 'sdk']
    runtime = products._runtime_matrix_from_plans(ready)
    if runtime_wave is not None:
        if type(runtime_wave) is not int or runtime_wave not in range(1, 6):
            raise ValueError('Runtime routing wave must be one through five')
        if runtime_wave == 4 and runtime['include']:
            raise ValueError('Runtime workers remain after four dependency-ordered waves')
    github_output(output, {
        'runtime_matrix': canonical_json_bytes(runtime).decode().strip(),
        'runtime_workers_required': bool(runtime['include']),
        'supervisor_key': next((row['buildKey'] for row in runtime['include']
            if (row['component'], row['phase'], row['target']) == ('linux-arm64', 'binary', 'linux-arm64')), ''),
    })
    continuation = None
    aggregate = PhaseInstanceId('runtime', 'runtime-aggregate', 'metadata', 'aggregate')
    phases = {products._identity(row): row for row in result['phases']}
    if (aggregate not in phases or all(phases.get(identity, {}).get('state') in {'retained', 'reused'}
            for identity in products._dependency_closure((aggregate,)) if identity != aggregate)):
        selection = products._sdk_input_selection_from_transition(plan, result, sources,
            request['versions'], request, root, completed_frozen=completed_frozen)
        inspected = {'result': result, 'readyPlans': ready, 'sdkInputSelection': selection,
            products._AGGREGATE_REQUEST_KEY: request.get(products._AGGREGATE_REQUEST_KEY, [])}
        with tempfile.TemporaryDirectory(prefix='product-routing-') as temporary:
            path = Path(temporary) / 'outputs'
            continuation_from_inspection(inspected, path, if_selected=True,
                **({"completed_frozen": completed_frozen} if completed_frozen is not None else {}))
            continuation = dict(line.split('=', 1) for line in path.read_text().splitlines())
    if runtime_wave == 5:
        if continuation is None or continuation['aggregate_state'] != 'completed':
            raise ValueError('Runtime aggregate payload remains incomplete after collection')
        github_output(output, continuation)
    decisions = dict(schemaVersion=1, producer=products._consumer(plan, environment)['producer'],
        workflowSha=workflow_sha, ready=[{key: row[key] for key in
            ('product', 'component', 'phase', 'target', 'buildKey')} for row in sdk_ready],
        preparation=select_preparation_anchor([row for row in sdk_ready if row["phase"] != "binary"]), runtime=continuation)
    validation = phases.get(PhaseInstanceId("sdk", "sdk-android", "validation", "android"))
    if (completed_frozen is not None and validation is not None
            and any(products._identity(row) == PhaseInstanceId("sdk", "sdk-android", "metadata", "android")
                    for row in sdk_ready)):
        from sdk_android_upload_locator import completed_validation_origin, completed_android_authority, retained_android_evidence_origin
        token = environment.get("GITHUB_TOKEN", "")
        origin = completed_validation_origin(completed_frozen, validation, decisions["producer"], token)
        if origin is not None and retained_android_evidence_origin(validation["buildKey"], origin["producer"]) is None:
            decisions["androidValidation"] = dict(receiptSha256=origin["receiptSha256"],
                authority=completed_android_authority(origin, token))
    github_output(output, {'routing_decisions': canonical_json_bytes(decisions).decode().strip()})


def context(environment):
    return {key: environment[name] for key, name in (
        ('commit', 'VALIDATION_COMMIT'), ('tree', 'VALIDATION_TREE'),
        ('workflowSha', 'TRUSTED_WORKFLOW_SHA'), ('planId', 'PLAN_ID'),
        ('repository', 'GITHUB_REPOSITORY'), ('runId', 'GITHUB_RUN_ID'),
        ('runAttempt', 'GITHUB_RUN_ATTEMPT'))}


def _decisions(value, expected, *, retained_sdk=False):
    keys = {'schemaVersion', 'producer', 'workflowSha', 'ready', 'preparation', 'runtime'}
    if type(value) is dict and 'androidValidation' in value:
        keys.add('androidValidation')
        selection = require_exact_keys(value['androidValidation'], {'receiptSha256', 'authority'}, 'Android validation')
        require_sha256(selection['receiptSha256'], 'Android validation receipt')
        authority = require_exact_keys(selection['authority'], {'schemaVersion', 'trustedAndroidWorkflowSha',
            'trustedSourceCommit', 'trustedSourceTree'}, 'Android authority')
        if (require_integer(authority['schemaVersion'], 'Android authority schema') != 1
                or any(not re.fullmatch('[0-9a-f]{40}', require_string(authority[key], key))
                       for key in authority if key != 'schemaVersion')):
            raise ValueError('Invalid routing Android authority')
    require_exact_keys(value, keys, 'Routing decisions')
    producer = validate_producer(value['producer'])
    # Only a needs hint. The exact plan, locator and workflow remain bound.
    # Admission replays state and observes originals independently.
    if retained_sdk and str(producer['runAttempt']) != str(expected['runAttempt']):
        import producer_scope
        attempt = os.environ.get('GITHUB_RUN_ATTEMPT', '')
        if (attempt.isdecimal() and attempt == str(expected['runAttempt'])
                and producer['runAttempt'] < int(attempt) <= 51
                and producer['event'] == 'pull_request'
                and producer_scope.current_pull_request(os.environ) == producer['pullRequest']
                and os.environ.get('GITHUB_RUN_ID') == str(producer['runId'])
                and os.environ.get('GITHUB_SHA') == producer['commit']
                and os.environ.get('GITHUB_REPOSITORY') == producer['repository']):
            expected = dict(expected, runAttempt=producer['runAttempt'])
    if (type(value['schemaVersion']) is not int or value['schemaVersion'] != 1 or value['workflowSha'] != expected['workflowSha']
            or any(str(producer[key]) != str(expected[key]) for key in
                   ('repository', 'commit', 'tree', 'runId', 'runAttempt'))):
        raise ValueError('Routing decisions differ from current plan/run/policy')
    if type(value['ready']) is not list or len(value['ready']) > len(PHASE_INSTANCE_IDS):
        raise ValueError('Routing frontier is oversized or malformed')
    seen = set()
    for row in value['ready']:
        require_exact_keys(row, {'product', 'component', 'phase', 'target', 'buildKey'}, 'Routing phase')
        identity = PhaseInstanceId(*(row[key] for key in ('product', 'component', 'phase', 'target')))
        if identity not in PHASE_INSTANCE_IDS or identity.product != 'sdk' or identity in seen:
            raise ValueError('Unknown or duplicate SDK routing identity')
        seen.add(identity)
        require_sha256(row['buildKey'], 'Routing elected key')
    preparation = require_exact_keys(value['preparation'],
        {'preparation_required', 'component', 'phase', 'target', 'build_key'}, 'Routing preparation')
    from products.registry import NATIVE_BINDINGS
    candidates = [row for row in value['ready'] if row['component'] in NATIVE_BINDINGS and row['phase'] != 'binary']
    if type(preparation['preparation_required']) is not bool:
        raise ValueError('Routing preparation must be boolean')
    if candidates:
        priority = {'package': 0, 'validation': 1, 'metadata': 2}
        candidate = min(candidates, key=lambda row: (priority[row['phase']],
            *(row[key] for key in ('product', 'component', 'phase', 'target'))))
        expected_preparation = dict(preparation_required=True, component=candidate['component'],
            phase=candidate['phase'], target=candidate['target'], build_key=candidate['buildKey'])
    else:
        expected_preparation = dict(preparation_required=False, component='', phase='', target='', build_key='')
    if preparation != expected_preparation:
        raise ValueError('Routing preparation differs from the elected frontier')
    runtime_keys = {'sdk_handoff_required', 'sdk_input_selection', 'native_attestation_matrix',
        'native_receipt_sha256s', 'aggregate_state', 'aggregate_key', 'aggregate_receipt_sha256',
        'aggregate_required', 'aggregate_payload_complete'}
    if value['runtime'] is not None and (type(value['runtime']) is not dict or
            not set(value['runtime']) <= runtime_keys or
            any(type(member) is not str or '\n' in member or '\r' in member for member in value['runtime'].values())):
        raise ValueError('Runtime routing outputs are malformed')
    return value


def bind(decisions, locator, expected):
    value = {'schemaVersion': 1, 'planId': expected['planId'],
             'locator': _locator(locator), 'decisions': _decisions(decisions, expected)}
    if not value['locator']['artifact_id']:
        raise ValueError('Routing requires its completed state upload')
    if len(canonical_json_bytes(value)) > 128 * 1024:
        raise ValueError('Routing control exceeds its bound')
    return value


def select(value, locator, expected, *, family):
    from sdk_workflow import _matrix_from_plans
    require_exact_keys(value, {'schemaVersion', 'planId', 'locator', 'decisions'}, 'Bound routing')
    if (type(value['schemaVersion']) is not int or value['schemaVersion'] != 1 or value['planId'] != expected['planId']
            or value['locator'] != _locator(locator) or not value['locator']['artifact_id']):
        raise ValueError('Routing plan or immutable state locator changed')
    job = os.environ.get('GITHUB_JOB')
    decisions = _decisions(value['decisions'], expected,
        retained_sdk=family != 'runtime' or job in ('sdk-inputs', 'runtime-continuation'))
    if family == 'runtime':
        runtime = decisions['runtime']
        if type(runtime) is not dict:
            raise ValueError('Runtime transition still needs authenticated continuation')
        producer = decisions['producer']
        if str(producer['runAttempt']) != str(expected['runAttempt']):
            # Only the SDK bridge may follow a carried hint. The live consumer
            # still authenticates the exact aggregate upload and signed content.
            selection = json.loads(require_string(runtime.get('sdk_input_selection'), 'Runtime SDK selection'))
            if (os.environ.get('GITHUB_EVENT_NAME') != 'pull_request'
                    or producer['workflowPath'] != '.github/workflows/ci.yml'
                    or any(key in expected and expected[key] != producer[key]
                           for key in ('workflowPath', 'event', 'pullRequest'))
                    or runtime.get('sdk_handoff_required') != 'true'
                    or not isinstance(selection, dict) or selection.get('source') != 'current-runtime'
                    or job == 'runtime-continuation' and (
                        runtime.get('aggregate_state') != 'completed'
                        or runtime.get('aggregate_required') != 'false'
                        or runtime.get('aggregate_payload_complete') != 'true')):
                raise ValueError('Carried Runtime hint differs from the current SDK handoff')
        return runtime
    matrix = _matrix_from_plans(decisions['ready'], ios_binary=family == 'ios-binary',
        family=None if family in {'javascript', 'ios-binary'} else family)
    result = {'sdk_matrix': canonical_json_bytes(matrix).decode().strip(),
              'sdk_workers_required': bool(matrix['include'])}
    if family == 'javascript':
        # Reuse exactly the ordinary family elections; no new phase-completion authority.
        preceding = ('javascript-metadata', 'csharp-binary', 'native-package',
                     'ios-package', 'native-validation', 'native-metadata')
        result['ios_validation_direct'] = (not matrix['include']
            and not decisions['preparation']['preparation_required']
            and not any(_matrix_from_plans(decisions['ready'], family=name)['include'] for name in preceding)
            and any(_matrix_from_plans(decisions['ready'], family=name)['include']
                    for name in ('ios-validation', 'ios-metadata', 'core-binary', 'core-package',
                                 'core-validation', 'core-metadata', 'android-binary', 'android-package',
                                 'android-validation', 'android-metadata')))
    if family == 'native-package':
        result.update({'native_preparation_' + name.removeprefix('preparation_'): member
                       for name, member in decisions['preparation'].items()})
    return result


def native_sdk_resume(decisions, locator, expected, *, sdk_recovery_only,
                      runtime_workers_required, supervisor_key):
    """Forward a completed native prefix; consumers still authenticate its upload."""
    if type(sdk_recovery_only) is not bool or runtime_workers_required not in ('true', 'false'):
        raise ValueError('Native SDK resume requires exact recovery and Runtime election flags')
    bound = bind(decisions, locator, expected)
    runtime = bound['decisions']['runtime']
    direct = (sdk_recovery_only and runtime_workers_required == 'false' and supervisor_key == ''
        and bound['locator']['state_wave'] == '0' and bound['locator']['sdk_state_wave'] == ''
        and isinstance(runtime, dict)
        and runtime.get('aggregate_state') == 'completed'
        and runtime.get('aggregate_required') == 'false'
        and runtime.get('aggregate_payload_complete') == 'true'
        and runtime.get('sdk_handoff_required') == 'true'
        and select(bound, locator, expected, family='javascript')['ios_validation_direct']
        and not select(bound, locator, expected, family='ios-binary')['sdk_workers_required'])
    if direct:
        source = json.loads(runtime.get('sdk_input_selection', '{}'))
        direct = isinstance(source, dict) and source.get('source') == 'current-runtime'
    if not direct:
        return {'native_sdk_direct': False}
    require_sha256(runtime.get('aggregate_key'), 'Completed native aggregate key')
    require_sha256(runtime.get('aggregate_receipt_sha256'), 'Completed native aggregate receipt')
    validation = select(bound, locator, expected, family='ios-validation')
    return {'native_sdk_direct': True,
        **{name: validation[name] for name in ('sdk_matrix', 'sdk_workers_required')},
        **{name: runtime[name] for name in (
        'sdk_input_selection', 'aggregate_key', 'aggregate_receipt_sha256',
        'aggregate_payload_complete')}}


def main():
    """Inputs are fixed workflow expressions, never artifacts or user dispatch JSON."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('bind', 'select'))
    parser.add_argument('--family', default='javascript')
    arguments = parser.parse_args()
    expected = context(os.environ)
    locator = (json.loads(os.environ['ROUTING_LOCATOR']) if 'ROUTING_LOCATOR' in os.environ else
        {key: os.environ[name] for key, name in (('artifact_id', 'ARTIFACT_ID'),
            ('artifact_digest', 'ARTIFACT_SHA256'), ('state_wave', 'STATE_WAVE'),
            ('sdk_state_wave', 'SDK_STATE_WAVE'))})
    raw = os.environ['ROUTING']
    if len(raw.encode()) > 128 * 1024:
        raise ValueError('Routing control exceeds its bound')
    value = json.loads(raw)
    outputs = ({'routing': canonical_json_bytes(bind(value, locator, expected)).decode().strip()}
               if arguments.command == 'bind' else select(value, locator, expected, family=arguments.family))
    github_output(Path(os.environ['GITHUB_OUTPUT']), outputs)


if __name__ == '__main__':
    main()
