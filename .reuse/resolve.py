"""Resolve owner-approved immutable controls; this file runs from the protected ref."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

REPOSITORY = "codex-agent-labs/codex-agent"
BRANCH = "reuse-authority"
OWNER = ("ciurlaro", 19213191)
LIMIT = 2 * 1024 * 1024
# S70: one lost read stopped a campaign in its first step. Only an unanswered read is repeated; the
# answer itself is checked exactly as before, and a refusal (401, 403, 404) still fails at once.
READ_DELAYS = (1, 2, 4, 8, 16, 30, 30, 60, 120, 180, 300)
TRANSIENT_STATUS = {b"429", b"500", b"502", b"503", b"504"}


def unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Repeated authority field")
        value[key] = item
    return value


def decode(raw):
    if len(raw) > LIMIT:
        raise ValueError("Authority response exceeds bound")
    return json.loads(raw, object_pairs_hook=unique)


def commit(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("Authority requires an exact immutable commit")
    return value


def digest(value):
    if not isinstance(value, str) or not re.fullmatch("sha256:[0-9a-f]{64}", value):
        raise ValueError("Authority requires an exact content hash")


def protection(value):
    restrictions = value.get("restrictions", {})
    users = restrictions.get("users", [])
    if ([(u.get("login"), u.get("id")) for u in users] != [OWNER]
            or restrictions.get("teams") != [] or restrictions.get("apps") != []
            or value.get("enforce_admins", {}).get("enabled") is not True
            or value.get("block_creations", {}).get("enabled") is not True
            or value.get("allow_force_pushes", {}).get("enabled") is not False
            or value.get("allow_deletions", {}).get("enabled") is not False):
        raise ValueError("Approval source is not protected for the sole owner")


def manifest(value):
    if set(value) != {"schemaVersion", "activeVerifier", "approvedVerifiers", "qualifications"} or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1:
        raise ValueError("Unsupported authority manifest")
    approved = value["approvedVerifiers"]
    if not isinstance(approved, list) or not approved or len(approved) > 1024:
        raise ValueError("Missing or excessive approved verifier identities")
    if len(set(map(commit, approved))) != len(approved) or commit(value["activeVerifier"]) not in approved:
        raise ValueError("Conflicting verifier approval")
    seen = set()
    records = value["qualifications"]
    if not isinstance(records, list) or not records or len(records) > 100:
        raise ValueError("Missing or excessive retained qualifications")
    for row in records:
        if set(row) != {"artifactId", "artifactSha256", "runId", "runAttempt", "issuerSha", "qualificationSha256"}:
            raise ValueError("Unexpected qualification locator fields")
        for key in ("artifactId", "runId", "runAttempt"):
            if type(row[key]) is not int or row[key] <= 0:
                raise ValueError("Qualification locator is not an exact positive identity")
        for key in ("artifactSha256", "qualificationSha256"):
            digest(row[key])
        if commit(row["issuerSha"]) not in approved or row["artifactId"] in seen:
            raise ValueError("Unapproved or conflicting qualification authority")
        seen.add(row["artifactId"])
    return value


def api(path):
    environment = os.environ.copy()
    credential = environment.get("REUSE_AUTHORITY_READ_TOKEN")
    if environment.get("GITHUB_ACTIONS") == "true" and not credential:
        raise ValueError("Hosted authority resolution needs REUSE_AUTHORITY_READ_TOKEN")
    if credential:
        environment["GH_TOKEN"] = credential
    for delay in (*READ_DELAYS, None):
        try:
            result = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "GET",
                                     f"repos/{REPOSITORY}/{path}"], env=environment,
                                    capture_output=True, timeout=30)
        except subprocess.TimeoutExpired:
            reason = "timeout"
        else:
            if result.returncode == 0:
                break
            status = re.search(rb"\(HTTP ([0-9]{3})\)", result.stderr)
            reason = "HTTP " + status[1].decode() if status else "no HTTP answer"
            if status and status[1] not in TRANSIENT_STATUS:
                delay = None
        if delay is None:
            raise ValueError(f"Cannot freshly read the independent approval source: {reason}")
        print(f"approval-source: {reason}; reading again in {delay}s", file=sys.stderr, flush=True)
        time.sleep(delay)
    return decode(result.stdout)


def contents(path, revision, *, maximum=64 * 1024):
    value = api(f"contents/{path}?ref={commit(revision)}")
    if value.get("type") != "file" or value.get("path") != path or value.get("encoding") != "base64":
        raise ValueError("Approval source member is not a regular immutable file")
    raw = base64.b64decode(value["content"].replace("\n", ""), validate=True)
    if len(raw) > maximum:
        raise ValueError("Approval source member exceeds bound")
    blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    if blob != value.get("sha"):
        raise ValueError("Approval member differs from its immutable Git identity")
    return raw


def resolve(expected=None):
    if expected is not None:
        commit(expected)
    elif os.environ.get("GITHUB_ACTIONS") == "true":
        raise ValueError("Hosted resolution requires the native authority commit")
    branch = api(f"branches/{BRANCH}")
    revision = commit(branch["commit"]["sha"])
    if branch.get("name") != BRANCH or branch.get("protected") is not True or (expected is not None and expected != revision):
        raise ValueError("Native approval revision is missing, stale or cross-paired")
    protection(api(f"branches/{BRANCH}/protection"))
    # The native protected workflow/action and the fresh ref must agree.
    if contents(".reuse/resolve.py", revision) != Path(__file__).read_bytes():
        raise ValueError("Executing resolver differs from owner-approved code")
    raw = contents(".reuse/approvals.json", revision)
    value = manifest(decode(raw))
    protection(api(f"branches/{BRANCH}/protection"))
    if api(f"branches/{BRANCH}")["commit"]["sha"] != revision:
        raise ValueError("Approval reference changed during resolution")
    return {"authorityCommit": revision, "manifestSha256": "sha256:" + hashlib.sha256(raw).hexdigest(), **value}


def resolve_publication(expected):
    """Bind the native protected publisher to exact independently approved source."""
    approved = resolve(expected)
    revision = approved["authorityCommit"]
    raw = contents(".reuse/workflow-publication.json", revision)
    value = decode(raw)
    if (set(value) != {"schemaVersion", "sourceSha", "workflows"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or commit(value["sourceSha"]) not in approved["approvedVerifiers"]):
        raise ValueError("Published workflows do not bind the approved executable source")
    rows = value["workflows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError("Published workflow closure is missing or excessive")
    members = api(f"contents/.github/workflows?ref={commit(value['sourceSha'])}")
    if (not isinstance(members, list) or not 1 <= len(members) <= 1000
            or any(not isinstance(member, dict) or not isinstance(member.get("path"), str)
                   for member in members)):
        raise ValueError("Reviewed workflow directory is malformed or excessive")
    reviewed = {member["path"]: member for member in members}
    if len(reviewed) != len(members):
        raise ValueError("Reviewed workflow directory repeats a path")
    def verify_workflow(row):
        if set(row) != {"path", "bytes", "sha256"}:
            raise ValueError("Unexpected published workflow identity")
        path = row["path"]
        if not isinstance(path, str) or not re.fullmatch(r"\.github/workflows/[a-z0-9-]+\.yml", path):
            raise ValueError("Published workflow is outside the fixed source boundary")
        if type(row["bytes"]) is not int or not 0 < row["bytes"] <= 1024 * 1024:
            raise ValueError("Published workflow byte length is invalid")
        digest(row["sha256"])
        published = contents(path, revision, maximum=1024 * 1024)
        source = reviewed.get(path, {})
        # The exact source path must reference this same Git blob in this
        # repository. Still check its full bytes against the protected SHA256.
        blob = hashlib.sha1(b"blob " + str(len(published)).encode() + b"\0" + published).hexdigest()
        if (source.get("type") != "file" or type(source.get("size")) is not int
                or source["size"] != len(published) or source.get("sha") != blob
                or source.get("submodule_git_url") is not None or source.get("target") is not None
                or len(published) != row["bytes"]
                or "sha256:" + hashlib.sha256(published).hexdigest() != row["sha256"]):
            raise ValueError("Published workflow differs from its exact reviewed source")
        dependencies = set()
        for reference in re.findall(r"^\s*(?:-\s+)?uses:[ \t]*([^\r\n]*)$", published.decode("utf-8"), re.MULTILINE):
            reference = reference.split("#", 1)[0].strip().strip("\"'")
            if reference.startswith("./.github/workflows/"):
                dependencies.add(reference[2:])
            elif reference.startswith(REPOSITORY + "/.github/workflows/"):
                member, separator, ref = reference[len(REPOSITORY) + 1:].partition("@")
                if not separator or ref != BRANCH:
                    raise ValueError("Published project workflow is not owner-protected")
                dependencies.add(member)
        return path, dependencies

    with ThreadPoolExecutor(max_workers=4) as executor:
        verified = list(executor.map(verify_workflow, rows))
    paths = [path for path, _ in verified]
    dependencies = set().union(*(dependencies for _, dependencies in verified))
    if paths != sorted(set(paths)) or ".github/workflows/product-validation.yml" not in paths:
        raise ValueError("Published workflow closure is duplicate, unsorted or missing its entrypoint")
    if not dependencies <= set(paths):
        raise ValueError("Published workflow closure omits a required child")
    protection(api(f"branches/{BRANCH}/protection"))
    if api(f"branches/{BRANCH}")["commit"]["sha"] != revision:
        raise ValueError("Workflow publication changed during resolution")
    return {"publisherSha": revision, "sourceSha": value["sourceSha"],
            "publicationSha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "workflows": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--expected-authority-commit")
    parser.add_argument("--publication", action="store_true")
    args = parser.parse_args()
    print(json.dumps((resolve_publication if args.publication else resolve)(args.expected_authority_commit), sort_keys=True))
