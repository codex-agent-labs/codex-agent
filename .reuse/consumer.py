"""Acquisition plumbing around the unchanged owner-approved production verifier."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import zipfile

import resolve as authority

OVERLAY = frozenset({
    ".github/workflows/portable-reuse-proof.yml",
    ".github/workflows/reuse-qualification.yml",
    ".github/workflows/hosted-reuse-cache-proof.yml",
    ".github/actions/restore-reuse-qualification/action.yml",
    ".github/workflows/product-validation.yml",
    ".github/workflows/sdk-core-validation.yml",
    ".github/workflows/ci.yml",
})
SUFFIXES = {".py", ".json", ".yml", ".yaml", ".sh", ".js", ".mjs"}
IGNORED = {"tests", "__pycache__", "node_modules"}
REPOSITORY_URL = "https://github.com/" + authority.REPOSITORY


def regular(path, maximum=16 * 1024 * 1024):
    path = Path(path).absolute()
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Execution source has a symlink parent or member")
    if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
        raise ValueError("Execution source is not a bounded regular file")
    with path.open("rb") as source:
        raw = source.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("Execution source exceeds bound")
    return raw


# A historical fetch names one fixed remote and SHA, and history() then requires the exact authenticated tree, so a
# retry can never accept anything a first attempt could not. S93 (run 49285326456, macOS arm64 Runtime binary): the
# runner lost github.com for minutes; one 2 s retry was spent and the second error was not a recognized message, so
# a ~20 h campaign died in setup. Permanent answers stay fatal at once; every other fetch failure is retried with
# backoff, and only fixed signal phrases (never stderr) are reported, so an unknown cause can be named next time.
FETCH_BACKOFF_SECONDS = (5, 30, 90)
PERMANENT_FETCH_FAILURES = frozenset({"authentication", "certificate", "object-unavailable", "http-permanent"})
FETCH_SIGNALS = (
    b"operation timed out", b"connection timed out", b"operation too slow", b"connection reset by peer",
    b"connection was reset", b"failed to connect", b"couldn't connect to server", b"could not resolve host",
    b"connection refused", b"network is unreachable", b"early eof", b"rpc failed",
    b"the remote end hung up unexpectedly", b"unexpected disconnect", b"transfer closed", b"empty reply from server",
    b"http/2 stream", b"gnutls", b"ssl_read", b"ssl_error_syscall", b"index-pack failed", b"internal server error",
)


def git(root, *args, data=None):
    attempts = 1 + len(FETCH_BACKOFF_SECONDS) if args[:1] == ("fetch",) else 1
    for attempt in range(attempts):
        try:
            return subprocess.run(["git", "--no-replace-objects", "-C", str(root), *args],
                                  input=data, check=True, capture_output=True, timeout=120).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            if args[:1] != ("fetch",):
                raise
            raw = error.stderr or b""
            text = raw.lower()
            kind = "unknown"
            for category, markers in (
                ("authentication", (b"authentication failed", b"could not read username",
                                    b"permission denied", b"repository not found")),
                ("certificate", (b"certificate", b"ssl peer")),
                ("object-unavailable", (b"not our ref", b"couldn't find remote ref",
                                        b"unadvertised object", b"bad object", b"not a valid object")),
            ):
                if any(marker in text for marker in markers):
                    kind = category
                    break
            status = re.findall(rb"requested url returned error: ([0-9]{3})(?:\D|$)", text)
            if kind == "unknown":
                if status:
                    transient = all(int(code) == 429 or 500 <= int(code) <= 599 for code in status)
                    kind = "http-transient" if transient else "http-permanent"
                elif isinstance(error, subprocess.TimeoutExpired) or any(message in text for message in (
                        b"operation timed out", b"connection timed out", b"operation too slow")):
                    kind = "transport-timeout"
                elif any(message in text for message in (
                        b"connection reset by peer", b"recv failure: connection was reset",
                        b"send failure: connection was reset")):
                    kind = "transport-reset"
                elif any(message in text for message in (
                        b"failed to connect", b"couldn't connect to server", b"could not resolve host",
                        b"connection refused", b"network is unreachable")):
                    kind = "transport-connect"
                elif any(message in text for message in (
                        b"early eof", b"rpc failed", b"the remote end hung up unexpectedly", b"unexpected disconnect",
                        b"transfer closed", b"empty reply from server", b"http/2 stream", b"gnutls", b"ssl_read",
                        b"ssl_error_syscall", b"index-pack failed")):
                    kind = "transport-interrupted"
            retry = attempt + 1 < attempts and kind not in PERMANENT_FETCH_FAILURES
            # Never echo Git's untrusted stderr, URLs, headers or credentials: only fixed phrases it contains.
            print(json.dumps({"gitFetchFailure": kind, "attempt": attempt + 1,
                "exitCode": getattr(error, "returncode", None), "retry": retry,
                "signals": [signal.decode() for signal in FETCH_SIGNALS if signal in text],
                "stderrSha256": "sha256:" + hashlib.sha256(raw).hexdigest()}, sort_keys=True), file=sys.stderr)
            if not retry:
                raise
            time.sleep(FETCH_BACKOFF_SECONDS[attempt])


def blobs(root, objects):
    objects = tuple(dict.fromkeys(objects))
    request = b"".join((authority.commit(oid) + "\n").encode() for oid in objects)
    headers = git(root, "cat-file", "--batch-check", data=request).splitlines()
    if len(headers) != len(objects):
        raise ValueError("Approved Git blob metadata is incomplete")
    sizes = []
    for oid, header in zip(objects, headers):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid.encode(), b"blob"]:
            raise ValueError("Approved Git blob metadata differs")
        size = int(fields[2])
        if not 0 <= size <= 16 * 1024 * 1024:
            raise ValueError("Approved execution source exceeds bound")
        sizes.append(size)
    if sum(sizes) > 64 * 1024 * 1024:
        raise ValueError("Approved execution source exceeds total bound")
    stream = io.BytesIO(git(root, "cat-file", "--batch", data=request))
    result = {}
    for oid, header, size in zip(objects, headers, sizes):
        if stream.readline() != header + b"\n":
            raise ValueError("Approved Git blob response differs")
        raw = stream.read(size)
        if len(raw) != size or stream.read(1) != b"\n":
            raise ValueError("Approved Git blob response is incomplete")
        result[oid] = raw
    if stream.read(1):
        raise ValueError("Approved Git blob response has trailing bytes")
    return result


def history(root, producer):
    if producer.get("repository") != authority.REPOSITORY:
        raise ValueError("Historical source repository differs")
    revision, tree = authority.commit(producer["commit"]), authority.commit(producer["tree"])
    try:
        observed = git(root, "rev-parse", revision + "^{tree}").decode().strip()
    except subprocess.CalledProcessError:
        git(root, "fetch", "--no-tags", REPOSITORY_URL + ".git", revision)
        observed = git(root, "rev-parse", revision + "^{tree}").decode().strip()
    if observed != tree:
        raise ValueError("Historical Git tree differs from authenticated provenance")
    return {"commit": revision, "tree": tree}


def histories(root, producers):
    requests, acquired = [], []
    for producer in producers:
        if producer.get("repository") != authority.REPOSITORY:
            raise ValueError("Historical source repository differs")
        revision, tree = authority.commit(producer["commit"]), authority.commit(producer["tree"])
        requests.append((revision + "^{tree}").encode())
        acquired.append({"commit": revision, "tree": tree})
    if not requests:
        return acquired
    headers = git(root, "--no-lazy-fetch", "cat-file", "--batch-check=%(objectname) %(objecttype)",
                  data=b"\n".join(requests) + b"\n").splitlines()
    if len(headers) != len(requests):
        raise ValueError("Historical Git tree metadata is incomplete")
    for index, (producer, request, header) in enumerate(zip(producers, requests, headers)):
        if header == request + b" missing":
            acquired[index] = history(root, producer)
        elif header != (acquired[index]["tree"] + " tree").encode():
            raise ValueError("Historical Git tree differs from authenticated provenance")
    return acquired


def approved(expected):
    # Composite actions have no job.workflow_sha for their own repository.
    # Their three executing files must match the independently protected ref;
    # reusable jobs additionally bind the native job.workflow_sha directly.
    if expected is None:
        expected = authority.commit(authority.api(f"branches/{authority.BRANCH}")["commit"]["sha"])
    value = authority.resolve(expected)
    root = Path(__file__).resolve().parents[1]
    for name in (".reuse/consumer.py", ".github/actions/restore-reuse-qualification/action.yml"):
        if authority.contents(name, value["authorityCommit"]) != regular(root / name):
            raise ValueError("Executing acquisition source differs from protected approval")
    return value


def snapshot(root, value, work):
    revision = value["activeVerifier"]
    try:
        git(root, "cat-file", "-e", revision + "^{commit}")
    except subprocess.CalledProcessError:
        git(root, "fetch", "--no-tags", REPOSITORY_URL + ".git", revision)
    before = git(root, "rev-parse", "HEAD").decode().strip()
    expected = {}
    for entry in git(root, "ls-tree", "-rz", revision, "--", "ci", ".github").split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        path = Path(name.decode())
        if path.suffix not in SUFFIXES or IGNORED.intersection(path.parts):
            continue
        mode, kind, oid = header.decode().split()
        if mode not in {"100644", "100755"} or kind != "blob":
            raise ValueError("Approved execution source is not a regular Git blob")
        expected[path.as_posix()] = (oid, mode)
    originals = blobs(root, (oid for oid, _ in expected.values()))
    expected = {name: (originals[oid], mode) for name, (oid, mode) in expected.items()}
    observed = {p.relative_to(root).as_posix() for directory in (root / "ci", root / ".github")
                for p in directory.rglob("*") if p.is_file() and p.suffix in SUFFIXES
                and not IGNORED.intersection(p.relative_to(root).parts)}
    if not expected or observed != set(expected) or sum(len(raw) for raw, _ in expected.values()) > 64 * 1024 * 1024:
        raise ValueError("Current production control inventory differs from approved source")
    changed = []
    for name, (raw, mode) in expected.items():
        current = regular(root / name)
        if current != raw:
            if name not in OVERLAY:
                raise ValueError("Current verifier/policy differs; owner approval and cold authentication required")
            changed.append((name, raw, mode, current))
    # All Python modules are already exact approved bytes before importing them.
    sys.path.insert(0, str(root / "ci"))
    from products.registry import PHASE_INSTANCE_IDS
    from products.selection import phase_inventory_paths
    if any(phase_inventory_paths(OVERLAY, instance) for instance in PHASE_INSTANCE_IDS):
        raise ValueError("Execution snapshot would alter product-owned files")
    records = []
    for name, raw, mode, current in changed:
        retained = work / "compiled-plumbing" / name
        retained.parent.mkdir(parents=True, exist_ok=True)
        with retained.open("xb") as output:
            output.write(current)
        target = root / name
        descriptor, temporary = tempfile.mkstemp(prefix=".approved-control-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(raw)
                os.fchmod(output.fileno(), 0o755 if mode == "100755" else 0o644)
            os.replace(temporary, target)
        finally:
            if Path(temporary).exists():
                Path(temporary).unlink()
        records.append({"path": name, "compiledCallerSha256": "sha256:" + hashlib.sha256(current).hexdigest(),
                        "executionSnapshotSha256": "sha256:" + hashlib.sha256(raw).hexdigest()})
    if git(root, "rev-parse", "HEAD").decode().strip() != before:
        raise ValueError("Product Git identity changed during approved acquisition")
    import reuse_qualification
    profile = reuse_qualification._compatible_verifier(revision)
    return {"authorityCommit": value["authorityCommit"], "verifierCommit": revision,
            "consumerCommit": before, "portableProfile": profile, "productPhasesOwned": 0,
            "overlaidControlFiles": records}


def original_source(verified, record):
    if not isinstance(verified, list) or len(verified) != 1:
        raise ValueError("Native authority verdict is missing or ambiguous")
    statement = verified[0]["verificationResult"]["statement"]
    predicate = statement["predicate"]
    definition = predicate["buildDefinition"]
    dependencies = definition["resolvedDependencies"]
    builder = predicate["runDetails"]["builder"]["id"]
    workflow = REPOSITORY_URL + "/.github/workflows/reuse-qualification.yml@"
    relative_builder = workflow + "refs/pull/31/merge"
    if (statement.get("predicateType") != "https://slsa.dev/provenance/v1"
            or statement.get("subject") != [{"name": "qualification.json", "digest": {
                "sha256": record["qualificationSha256"].removeprefix("sha256:")}}]
            or definition.get("externalParameters", {}).get("workflow") != {
                "path": ".github/workflows/portable-reuse-proof.yml", "ref": "refs/pull/31/merge",
                "repository": REPOSITORY_URL}
            or builder not in (workflow + record["issuerSha"], relative_builder)
            or predicate["runDetails"]["metadata"]["invocationId"] != REPOSITORY_URL +
                f"/actions/runs/{record['runId']}/attempts/{record['runAttempt']}"
            or len(dependencies) != 1 or dependencies[0]["uri"] != "git+" + REPOSITORY_URL + "@refs/pull/31/merge"
            or builder == relative_builder and dependencies[0]["digest"]["gitCommit"] != record["issuerSha"]):
        raise ValueError("Verified historical qualification provenance is cross-paired")
    return authority.commit(dependencies[0]["digest"]["gitCommit"])


def restore(root, work, value, artifact_id, token):
    import product_reuse as products
    import reuse_qualification as qualification
    from products.inventory import sha256_file, load_canonical_json_bytes
    records = [r for r in value["qualifications"]
               if (r["issuerSha"] == value["activeVerifier"] if artifact_id is None
                   else r["artifactId"] == artifact_id)]
    if len(records) != 1:
        raise ValueError("Retained qualification authority is missing or ambiguous")
    record = records[0]
    for field, environment in (("artifactSha256", "REQUESTED_ARTIFACT_SHA"), ("runId", "REQUESTED_RUN"),
                               ("runAttempt", "REQUESTED_ATTEMPT"), ("issuerSha", "REQUESTED_ISSUER")):
        requested = os.environ.get(environment)
        if requested and requested != str(record[field]):
            raise ValueError("Caller assertion is cross-paired with approved original authority")
    started = time.perf_counter()
    url = f"https://api.github.com/repos/{authority.REPOSITORY}/actions/artifacts/{record['artifactId']}"
    artifact = products.api_json(url, token)
    if (artifact.get("id") != record["artifactId"] or artifact.get("digest") != record["artifactSha256"]
            or artifact.get("expired") is not False or artifact.get("archive_download_url") != url + "/zip"
            or artifact.get("workflow_run", {}).get("id") != record["runId"]):
        raise ValueError("Preliminary qualification transport differs from approved original")
    archive = work / "source-discovery.zip"
    products.download_artifact_to_file(artifact, token, archive, max_bytes=32 * 1024 * 1024)
    preliminary = work / "source-discovery"
    preliminary.mkdir()
    with zipfile.ZipFile(archive) as zipped:
        members = zipped.infolist()
        if len(members) != 6 or len({m.filename for m in members}) != 6:
            raise ValueError("Qualification ZIP has conflicting members")
        for name in ("qualification.json", "bundle.jsonl"):
            member = zipped.getinfo(name)
            if member.file_size > qualification.LIMIT or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
                raise ValueError("Qualification native subject is not bounded regular evidence")
            (preliminary / name).write_bytes(zipped.read(member))
    if sha256_file(preliminary / "qualification.json") != record["qualificationSha256"]:
        raise ValueError("Original qualification subject differs from independent approval")
    # This first native verification locates the historical source only. The
    # unchanged production fetch below repeats every required pin/job/policy gate.
    result = subprocess.run(["gh", "attestation", "verify", str(preliminary / "qualification.json"),
        "--bundle", str(preliminary / "bundle.jsonl"), "--repo", authority.REPOSITORY,
        "--signer-workflow", authority.REPOSITORY + "/.github/workflows/reuse-qualification.yml",
        "--signer-digest", record["issuerSha"], "--cert-oidc-issuer", "https://token.actions.githubusercontent.com",
        "--deny-self-hosted-runners", "--format", "json"], check=True, capture_output=True, timeout=120)
    source = original_source(authority.decode(result.stdout), record)
    if os.environ.get("REQUESTED_SOURCE") and os.environ["REQUESTED_SOURCE"] != source:
        raise ValueError("Caller source assertion differs from authenticated original provenance")
    destination = work / "qualification"
    report = qualification.fetch_qualification(destination, artifact_id=record["artifactId"],
        artifact_sha256=record["artifactSha256"], run_id=record["runId"], run_attempt=record["runAttempt"],
        signer_commit=record["issuerSha"], source_commit=source, token=token)
    if report["qualificationSha256"] != record["qualificationSha256"]:
        raise ValueError("Completed native qualification changed its expected subject")
    qualified_raw = regular(destination / "qualification.json")
    if "sha256:" + hashlib.sha256(qualified_raw).hexdigest() != record["qualificationSha256"]:
        raise ValueError("Authenticated original receipt changed before history acquisition")
    qualified = load_canonical_json_bytes(qualified_raw)
    aggregate = [r for r in qualified["originals"] if all(r["receipt"].get(k) == v for k, v in
        {"product": "runtime", "component": "runtime-aggregate", "phase": "metadata", "target": "aggregate"}.items())]
    if len(aggregate) != 1:
        raise ValueError("Authenticated aggregate metadata receipt is missing or ambiguous")
    historical = history(root, aggregate[0]["receipt"]["producer"])
    return {"seconds": str(time.perf_counter() - started), "originalSourceCommit": source,
            "originalAggregateGit": historical, "issuerCommit": record["issuerSha"],
            "sourceDiscoveryDownloadBytes": archive.stat().st_size,
            "qualificationDownloadBytes": report["downloadedQualificationBytes"], "artifact": record}


def qualification_environment(work, result, body_root):
    return {"CODEX_AGENT_HYDRATED_EVIDENCE": str(body_root),
            "CODEX_AGENT_REUSE_QUALIFICATION": str(work / "qualification/qualification.json"),
            "CODEX_AGENT_REUSE_QUALIFICATION_BUNDLE": str(work / "qualification/bundle.jsonl"),
            "CODEX_AGENT_REUSE_QUALIFICATION_ISSUER": result["issuerCommit"],
            "CODEX_AGENT_REUSE_QUALIFICATION_SOURCE": result["originalSourceCommit"]}


def completed_descriptor(raw, value):
    """Owner policy selects separate semantic authority; never relabel body qualification."""
    from products.inventory import load_canonical_json_bytes, require_exact_keys, canonical_json_bytes
    from runtime_reference_transport import validate_sdk_input_source
    document = load_canonical_json_bytes(raw)
    require_exact_keys(document, {"schemaVersion", "policy", "retainedSdkInputsSource", "gitHistory"},
                       "Protected completed-reuse descriptor")
    if type(document["schemaVersion"]) is not int or document["schemaVersion"] != 1:
        raise ValueError("Unsupported protected completed reuse descriptor")
    policy = document["policy"]
    extra = {"requalificationBaseline"} if type(policy) is dict and "requalificationBaseline" in policy else set()
    require_exact_keys(policy, {"schemaVersion", "kind", "consumerCommit", "verifierPolicySha256",
        "artifactId", "artifactSha256", "runId", "runAttempt", "signerCommit", "sourceCommit", "sdkCompletion"} | extra,
        "Protected completed reuse policy")
    if (type(policy["schemaVersion"]) is not int or policy["schemaVersion"] != 1
            or policy["kind"] != "completed-frozen-reuse"
            or policy["consumerCommit"] != value["activeVerifier"]):
        raise ValueError("Completed reuse policy differs from active approved consumer")
    authority.digest(policy["verifierPolicySha256"])
    if len(canonical_json_bytes(policy)) > 4096:
        raise ValueError("Completed reuse policy exceeds consumer bound")
    import reuse_qualification as qualification
    qualification._native_pin_arguments(policy["sdkCompletion"])
    for pins in (policy, policy["sdkCompletion"]):
        authority.digest(pins["artifactSha256"])
        for key in ("artifactId", "runId", "runAttempt"):
            if type(pins[key]) is not int or pins[key] <= 0:
                raise ValueError("Completed native locator is not a positive exact identity")
        for key in ("signerCommit", "sourceCommit"):
            if authority.commit(pins[key]) not in value["approvedVerifiers"]:
                raise ValueError("Completed reuse issuer/source is not independently approved")
    original = [row for row in value["qualifications"] if row["artifactId"] == policy["artifactId"]]
    if len(original) != 1 or any(original[0][field] != policy[field] for field in
            ("artifactId", "artifactSha256", "runId", "runAttempt")) or original[0]["issuerSha"] != policy["signerCommit"]:
        raise ValueError("Completed frozen proof differs from preserved qualification identity")
    validate_sdk_input_source(document["retainedSdkInputsSource"])
    records = document["gitHistory"]
    if not isinstance(records, list) or not 1 <= len(records) <= 164:
        raise ValueError("Completed reuse Git history is missing or excessive")
    seen = set()
    for record in records:
        require_exact_keys(record, {"repository", "commit", "tree"}, "Approved original Git identity")
        if record["repository"] != authority.REPOSITORY or authority.commit(record["commit"]) in seen:
            raise ValueError("Conflicting completed reuse Git history")
        authority.commit(record["tree"])
        seen.add(record["commit"])
    if extra:
        baseline = authority.commit(policy["requalificationBaseline"])
        if baseline not in value["approvedVerifiers"] or baseline not in seen:
            raise ValueError("Requalification baseline lacks independent approval and exact Git custody")
    return document


def completed_sdk_spec(root, document, value, token):
    """Resolve the retained source through the approved native issuer's fixed parent."""
    from products.inventory import git_regular_blob_bytes, load_canonical_json_bytes
    from reuse_qualification import _ensure_native_issuer_commit, _sdk_completed_spec_path
    issuer = document["policy"]["sdkCompletion"]["signerCommit"]
    if issuer not in value["approvedVerifiers"]:
        raise ValueError("Native SDK issuer is not independently approved")
    _ensure_native_issuer_commit(root, issuer, token)
    spec = load_canonical_json_bytes(git_regular_blob_bytes(root,
        issuer, _sdk_completed_spec_path(root, issuer), max_bytes=16 * 1024 * 1024))
    count = 1
    if spec.get("schemaVersion") in (2, 3, 4):
        from completed_sdk_reuse import _spec
        _spec(spec)
        if any(spec["parent"][field] not in value["approvedVerifiers"] for field in ("signerCommit", "sourceCommit")):
            raise ValueError("Incremental native parent is not independently approved")
        count += len(spec["completedPhases"])
        parent = spec["parent"]["signerCommit"]
        _ensure_native_issuer_commit(root, parent, token)
        spec = load_canonical_json_bytes(git_regular_blob_bytes(root,
            parent, _sdk_completed_spec_path(root, parent), max_bytes=16 * 1024 * 1024))
    if type(spec.get("schemaVersion")) is not int or spec["schemaVersion"] != 1:
        raise ValueError("Completed reuse requires the fixed original native SDK source")
    return spec, count


def retained_sdk_binding_current(root, document):
    baseline = document["policy"].get("requalificationBaseline")
    if baseline is None:
        return True
    from products.inventory import tree_entries
    from products.registry import NATIVE_BINDINGS, PHASE_INSTANCE_IDS
    from products.selection import phase_inventory_paths
    from reuse_qualification import _changed_inventory_paths
    before, after = (dict(tree_entries(root, revision)) for revision in
                     (baseline, document["policy"]["consumerCommit"]))
    changed = _changed_inventory_paths(before, after)
    # The transport producer and public trust are inputs even where their
    # product inventory is owned only by native SDK consumers.
    if "ci/products/sdk_inputs.py" in changed or any(path.startswith("gradle/release/keys/") for path in changed):
        return False
    # These fixed JS/iOS producer recipes do not generate the shared Runtime
    # compatibility bundle. Keep every other shared-input ownership check.
    producer_only = {
        'gradle/build-logic/src/main/kotlin/JavaScriptSdkPackage.kt',
        'gradle/build-logic/src/main/kotlin/codexagent.javascript-sdk.gradle.kts',
        'gradle/release/toolchains/sdk/javascript.json',
        'gradle/build-logic/src/main/kotlin/AppleDistributionFileTasks.kt',
        'gradle/build-logic/src/main/kotlin/IosAppleDistributionTasks.kt',
        'gradle/build-logic/src/main/kotlin/IosAppleReleaseVerificationTasks.kt',
        'gradle/build-logic/src/main/kotlin/AppleVerifiedDistributionModel.kt',
        'gradle/release/toolchains/sdk/ios-package.json',
    }
    shared_changes = tuple(path for path in changed if path not in producer_only)
    # This exports only a locator. Original upload, current Git policy, signed
    # compatibility and exact completed Runtime joins remain mandatory below.
    return not any(phase_inventory_paths(shared_changes, phase) for phase in PHASE_INSTANCE_IDS
                   if phase.component not in {"sdk-android", *NATIVE_BINDINGS})


def checkpoint_owner_policy(raw, value, document):
    """Materialize the exact independently resolved publisher, never a caller SHA."""
    from products.inventory import load_canonical_json_bytes, require_exact_keys
    from completed_sdk_reuse import validate_checkpoint_owner, validate_checkpoint_history
    if type(raw) is not bytes or len(raw) > 16 * 1024 * 1024:
        raise ValueError("Protected checkpoint descriptor exceeds its bound")
    decoded = load_canonical_json_bytes(raw)
    extra = {"historicalPolicies"} if type(decoded) is dict and "historicalPolicies" in decoded else set()
    descriptor = require_exact_keys(decoded,
        {"schemaVersion", "kind", "parent", "parentProofSha256", "bootstrap", "bootstrapProofSha256", "collectors"} | extra,
        "Protected checkpoint owner descriptor")
    if descriptor["kind"] != "sdk-checkpoint-owner-authorization":
        raise ValueError("Unsupported protected checkpoint owner descriptor")
    publisher = authority.commit(value["authorityCommit"])
    policy = validate_checkpoint_owner({**{key: item for key, item in descriptor.items() if key not in extra},
        "kind": "sdk-checkpoint-owner", "issuerCommit": publisher, "collectorWorkflowSha": publisher})
    if (policy["bootstrap"] != document["policy"]["sdkCompletion"]
            or any(pins[field] not in value["approvedVerifiers"]
                   for pins in (policy["parent"], policy["bootstrap"])
                   for field in ("signerCommit", "sourceCommit"))):
        raise ValueError("Checkpoint owner differs from independently approved native pins")
    if extra:
        validate_checkpoint_history({"schemaVersion": 1, "kind": "sdk-checkpoint-history",
            "consumerCommit": value["activeVerifier"], "currentOwner": policy,
            "historicalPolicies": descriptor["historicalPolicies"]})
        for row in descriptor["historicalPolicies"]:
            if any(pins[field] not in value["approvedVerifiers"]
                   for pins in (row["policy"]["parent"], row["policy"]["bootstrap"])
                   for field in ("signerCommit", "sourceCommit")):
                raise ValueError("Historical checkpoint bootstrap lacks retained independent approval")
    return policy


def sdk_parity_policy(raw):
    """Validate protected caller pins only; the consumer still authenticates parity."""
    from products.inventory import load_canonical_json_bytes, require_exact_keys, require_integer
    from products.receipt import validate_producer
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("Protected SDK parity descriptor exceeds its bound")
    policy = require_exact_keys(load_canonical_json_bytes(raw), {
        "schemaVersion", "kind", "producer", "workflowSha", "jobId", "artifactId", "artifactSha256",
    }, "Protected SDK parity descriptor")
    if (require_integer(policy["schemaVersion"], "SDK parity schema", 1) != 1
            or policy["kind"] != "completed-sdk-parity"):
        raise ValueError("Unsupported protected SDK parity descriptor")
    producer = validate_producer(policy["producer"], "Protected SDK parity producer")
    if (producer["repository"] != authority.REPOSITORY
            or producer["workflowPath"] != ".github/workflows/ci.yml"
            or producer["event"] != "pull_request" or producer["pullRequest"] != 31):
        raise ValueError("Protected SDK parity producer differs from its authorized scope")
    authority.commit(policy["workflowSha"])
    authority.digest(policy["artifactSha256"])
    for field in ("jobId", "artifactId"):
        require_integer(policy[field], "SDK parity " + field, 1)
    return policy


def completed_environment(root, work, value, *, checkpoint=False, sdk_parity=False, installed_consumers=False):
    from products.inventory import canonical_json_bytes, git_regular_blob_bytes, load_canonical_json_bytes
    raw = authority.contents(".reuse/completed-reuse.json", value["authorityCommit"])
    document = completed_descriptor(raw, value)
    if type(checkpoint) is not bool:
        raise ValueError("Checkpoint provisioning requires an explicit boolean")
    checkpoint_raw = checkpoint_history = None
    runtime_policy = dict(document["policy"])
    if checkpoint:
        checkpoint_raw = authority.contents(".reuse/checkpoint-owner.json", value["authorityCommit"],
                                           maximum=16 * 1024 * 1024)
        owner_policy = checkpoint_owner_policy(checkpoint_raw, value, document)
        descriptor = load_canonical_json_bytes(checkpoint_raw)
        if "historicalPolicies" in descriptor:
            checkpoint_history = {"schemaVersion": 1, "kind": "sdk-checkpoint-history",
                "consumerCommit": value["activeVerifier"], "currentOwner": owner_policy,
                "historicalPolicies": descriptor["historicalPolicies"]}
    if type(sdk_parity) is not bool:
        raise ValueError("SDK parity provisioning requires an explicit boolean")
    parity_raw = None
    if sdk_parity:
        parity_raw = authority.contents(".reuse/completed-sdk-parity.json", value["authorityCommit"])
        sdk_parity_policy(parity_raw)
    if type(installed_consumers) is not bool:
        raise ValueError("Installed consumer provisioning requires an explicit boolean")
    installed_raw = None
    if installed_consumers:
        from sdk_android_evidence_capture import validate_installed_consumer_policy
        installed_raw = authority.contents(".reuse/completed-installed-consumers.json", value["authorityCommit"], maximum=16 * 1024)
        installed = validate_installed_consumer_policy(installed_raw)
        if installed["sdkCompletion"] != document["policy"].get("sdkCompletion"):
            raise ValueError("Protected installed consumers differ from current native completion")
    acquired = histories(root, document["gitHistory"])
    spec, _ = completed_sdk_spec(root, document, value, os.environ.get("GITHUB_TOKEN", ""))
    if document["retainedSdkInputsSource"] != spec["sdkInputs"]["source"]:
        raise ValueError("Approved SDK source pin differs from the native issuer's fixed source")
    # The optional descriptor is separate; legacy completed_descriptor stays exact.
    if checkpoint:
        owner_path = work / "checkpoint-owner-policy.json"
        with owner_path.open("xb") as output:
            output.write(canonical_json_bytes(owner_policy))
        if checkpoint_history is not None:
            history_path = work / "checkpoint-owner-history.json"
            history_bytes = canonical_json_bytes(checkpoint_history)
            with history_path.open("xb") as output:
                output.write(history_bytes)
            runtime_policy["sdkCheckpointHistory"] = {"path": str(history_path),
                "sha256": "sha256:" + hashlib.sha256(history_bytes).hexdigest()}
    if sdk_parity:
        parity_path = work / "completed-sdk-parity-policy.json"
        with parity_path.open("xb") as output:
            output.write(parity_raw)
    if installed_consumers:
        installed_path = work / "completed-installed-consumers-policy.json"
        with installed_path.open("xb") as output:
            output.write(installed_raw)
    # This only distributes caller-owned pins. Each actual CLI independently
    # acquires native proof and checks current inputs before any completed reuse.
    paths = {}
    for name, field in (("completed-reuse-policy.json", "policy"),
                        ("retained-sdk-inputs-source.json", "retainedSdkInputsSource")):
        path = work / name
        with path.open("xb") as output:
            output.write(canonical_json_bytes(runtime_policy if field == "policy" else document[field]))
        paths[field] = str(path)
    if authority.contents(".reuse/completed-reuse.json", value["authorityCommit"]) != raw:
        raise ValueError("Approved completed reuse descriptor changed during provisioning")
    if checkpoint and authority.contents(".reuse/checkpoint-owner.json", value["authorityCommit"], maximum=16 * 1024 * 1024) != checkpoint_raw:
        raise ValueError("Protected checkpoint descriptor changed during provisioning")
    if checkpoint_history is not None and regular(history_path, 16 * 1024 * 1024) != history_bytes:
        raise ValueError("Protected checkpoint history changed during provisioning")
    if sdk_parity and (
            authority.contents(".reuse/completed-sdk-parity.json", value["authorityCommit"]) != parity_raw
            or regular(parity_path, 4096) != parity_raw):
        raise ValueError("Protected SDK parity descriptor changed during provisioning")
    if installed_consumers and (
            authority.contents(".reuse/completed-installed-consumers.json", value["authorityCommit"], maximum=16 * 1024) != installed_raw
            or regular(installed_path, 16 * 1024) != installed_raw):
        raise ValueError("Protected installed consumer policy changed during provisioning")
    result = {"kind": "completed-reuse-policy", "authorityCommit": value["authorityCommit"],
              "approvedConsumerCommit": value["activeVerifier"],
              "descriptorSha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
              "originalGit": acquired, "productArtifactDownloads": 0,
              "nativeAuthentication": "required by each explicit consumer"}
    if sdk_parity:
        result["sdkParityPolicySha256"] = "sha256:" + hashlib.sha256(parity_raw).hexdigest()
        result["sdkParityAuthentication"] = "required by each explicit consumer"
    if installed_consumers:
        result["installedConsumerPolicySha256"] = "sha256:" + hashlib.sha256(installed_raw).hexdigest()
        result["installedConsumerAuthentication"] = "required by each explicit consumer"
    return result, {**({"CODEX_AGENT_COMPLETED_INSTALLED_CONSUMERS_POLICY": str(installed_path)} if installed_consumers else {}),
                    **({"CODEX_AGENT_COMPLETED_SDK_PARITY_POLICY": str(parity_path)} if sdk_parity else {}),
                    **({"CODEX_AGENT_CHECKPOINT_OWNER_POLICY": str(owner_path)} if checkpoint else {}),
                    "CODEX_AGENT_COMPLETED_REUSE_POLICY": paths["policy"],
                    "CODEX_AGENT_RETAINED_SDK_INPUTS_SOURCE": (
                        paths["retainedSdkInputsSource"] if retained_sdk_binding_current(root, document) else "")}


def verify_completed(root, work, value, token):
    """Freshly verify semantic completion authority; no body-replay/projection claim."""
    import reuse_qualification as qualification
    from products.inventory import load_canonical_json_bytes
    document = completed_descriptor(authority.contents(".reuse/completed-reuse.json", value["authorityCommit"]), value)
    policy = document["policy"]
    pins = {key: policy[key] for key in ("artifactId", "artifactSha256", "runId", "runAttempt", "signerCommit", "sourceCommit")}
    cap, report = qualification.fetch_completed_frozen(work / "verification-authority",
        consumer_commit=value["activeVerifier"], verifier_policy_sha256=policy["verifierPolicySha256"],
        sdk_completion=policy["sdkCompletion"], repository_root=root,
        **({"requalification_baseline": policy["requalificationBaseline"]}
           if "requalificationBaseline" in policy else {}),
        revision=git(root, "rev-parse", "HEAD").decode().strip(), token=token,
        **qualification._native_pin_arguments(pins))
    _, expected_sdk = completed_sdk_spec(root, document, value, token)
    invalidated = report.get("invalidatedPhases", [])
    if (report["productBodiesDownloaded"] != 0
            or report["completedFrozenPhases"] + report["completedSdkPhases"] + len(invalidated) != 50 + expected_sdk
            or report.get("requalificationBaseline") != policy.get("requalificationBaseline")
            or ("requalificationBaseline" not in policy and (
                report["completedFrozenPhases"] != 50 or report["completedSdkPhases"] != expected_sdk or invalidated))):
        raise ValueError("Completed reuse verifier differs from its exact retained coverage")
    return {"kind": "completed-reuse-verification", "approvedConsumerCommit": value["activeVerifier"],
            "nativeCompletion": report, "selectedProductPhases": 0}


def main():
    started = time.perf_counter()
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("operation", choices=("setup", "provision", "restore", "verify"))
    parser.add_argument("--repository-root", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--expected-authority-commit")
    parser.add_argument("--artifact-id", type=int)
    parser.add_argument("--checkpoint-owner", action="store_true")
    parser.add_argument("--sdk-parity", action="store_true")
    parser.add_argument("--installed-consumers", action="store_true")
    args = parser.parse_args()
    root, work = args.repository_root.resolve(strict=True), args.work.absolute()
    work.mkdir(parents=True, exist_ok=True)
    if args.operation == "provision" and (args.artifact_id is not None or any(os.environ.get(name)
            for name in ("REQUESTED_ARTIFACT_SHA", "REQUESTED_RUN", "REQUESTED_ATTEMPT",
                         "REQUESTED_ISSUER", "REQUESTED_SOURCE"))):
        raise ValueError("Combined provisioning only accepts native completion pins")
    if args.checkpoint_owner and args.operation != "provision":
        raise ValueError("Checkpoint owner policy requires the existing combined provisioning pass")
    if args.sdk_parity and args.operation != "provision":
        raise ValueError("SDK parity policy requires the existing combined provisioning pass")
    if args.installed_consumers and args.operation != "provision":
        raise ValueError("Installed consumer policy requires the existing combined provisioning pass")
    value = approved(args.expected_authority_commit)
    os.chdir(root)  # Existing production commands use the consumer checkout as cwd.
    environment = None
    if args.operation in {"setup", "provision"}:
        result = snapshot(root, value, work)
        if args.operation == "provision":
            snapshot_result = result
            result, environment = completed_environment(root, work, value,
                **({"checkpoint": True} if args.checkpoint_owner else {}),
                **({"sdk_parity": True} if args.sdk_parity else {}),
                **({"installed_consumers": True} if args.installed_consumers else {}))
            authority.protection(authority.api(f"branches/{authority.BRANCH}/protection"))
            if authority.api(f"branches/{authority.BRANCH}")["commit"]["sha"] != value["authorityCommit"]:
                raise ValueError("Approval reference changed during provisioning")
            result["executionSnapshot"] = snapshot_result
    else:
        sys.path.insert(0, str(root / "ci"))
        import reuse_qualification
        reuse_qualification._compatible_verifier(value["activeVerifier"])
        token = os.environ.get("GITHUB_TOKEN", "")
        if args.operation == "restore":
            if args.artifact_id is None:
                if any(os.environ.get(name) for name in ("REQUESTED_ARTIFACT_SHA", "REQUESTED_RUN",
                        "REQUESTED_ATTEMPT", "REQUESTED_ISSUER", "REQUESTED_SOURCE")):
                    raise ValueError("Original qualification assertions require an explicit artifact selector")
                result, environment = completed_environment(root, work, value)
            else:
                result = restore(root, work, value, args.artifact_id, token)
                environment = qualification_environment(work, result, work / "hydrated-evidence")
        elif args.artifact_id is None:
            result = verify_completed(root, work, value, token)
        else:
            # A later process freshly reobserves the qualification producer too;
            # private files or environment values are never a portable witness.
            reauthentication = work / "verification-authority"
            reauthentication.mkdir()
            fresh = restore(root, reauthentication, value, args.artifact_id, token)
            os.environ.update(qualification_environment(reauthentication, fresh, work / "hydrated-evidence"))
            import hosted_reuse_proof as proof
            spec = proof.load_canonical_json_bytes(regular(proof.SPEC))
            proof.ROOT = root
            proof.verify(spec, work / "proof", token)
            result = {"approvedVerifierCommit": value["activeVerifier"],
                      "consumerCommit": git(root, "rev-parse", "HEAD").decode().strip(),
                      "freshQualificationAuthority": fresh}
    if environment is not None:
        if args.installed_consumers and "sha256:" + hashlib.sha256(regular(
                work / "completed-installed-consumers-policy.json", 16 * 1024)).hexdigest() != result["installedConsumerPolicySha256"]:
            raise ValueError("Provisioned installed consumer policy changed before export")
        if args.sdk_parity and "sha256:" + hashlib.sha256(regular(
                work / "completed-sdk-parity-policy.json", 4096)).hexdigest() != result["sdkParityPolicySha256"]:
            raise ValueError("Provisioned SDK parity policy changed before export")
        if any("\n" in item or "\r" in item for item in environment.values()):
            raise ValueError("Invalid runner environment value")
        with Path(os.environ["GITHUB_ENV"]).open("a") as output:
            for name, item in environment.items():
                output.write(name + "=" + item + "\n")
    result["operationSeconds"] = str(time.perf_counter() - started)
    (work / (args.operation + ".json")).write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
