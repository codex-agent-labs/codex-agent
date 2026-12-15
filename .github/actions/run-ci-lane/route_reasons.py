#!/usr/bin/env python3
"""Loud routes: one structured reason for every reuse or drop route that does not apply.

Reasons are diagnostic output only. No admission, selection or reuse decision
reads one back: every emitter here runs after the decision it explains, takes
the decision's own outputs as data and changes none of them. The only failure
this module can cause is the ``required`` severity, which ``summarize`` turns
into a failed step only where the run is already certain to fail later.

Line format (one line, at most MAX_LINE characters)::

    [route:<route>:<reason>] <detail> (k=v k=v)

``route`` and ``reason`` come from the closed REASONS table; an unknown one
raises. Facts are sorted by key. Detail and facts are redacted: URL query
strings and any value of a secret-named environment variable are masked.

Sinks, all written by ``emit``:

* stderr: a GitHub annotation (``::notice``/``::warning``/``::error``);
* ``$GITHUB_STEP_SUMMARY``: one Markdown row (header once per step file);
* ``$ROUTE_REASONS_PATH`` (or ``$RUNNER_TEMP/codex-agent-route-reasons.jsonl``):
  one canonical JSON row, folded by ``summarize`` into the versioned
  ``route-reasons`` document. At most MAX_ROWS rows; the cap is reported.

Every function takes an explicit ``environ`` so tests never write into a hosted
job's own summary or output files.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

SCHEMA_VERSION = 1
KIND = "route-reasons"
MAX_LINE = 400
MAX_ROWS = 200
SEVERITIES = {"info": "notice", "cost": "warning", "required": "error"}
SUMMARY_MARKER = "<!-- codex-agent-route-reasons -->"
SUMMARY_HEADER = "| route | severity | reason | detail |\n| --- | --- | --- | --- |\n"
JSONL_NAME = "codex-agent-route-reasons.jsonl"
# summarize exits with this code only for a required reason, so a crash of the
# diagnostic itself (exit 1) never fails the job.
REQUIRED_EXIT = 3
MAX_OUTPUT_BYTES = 8 * 1024  # 9.5.3 N7: worst case ~14 KiB once re-escaped in toJSON(needs)

REASONS = {
    "source-reuse": frozenset({
        "plan-failed", "publisher-unresolved", "native-gh-unavailable", "publisher-not-native",
        "no-attested-record", "no-authenticated-record", "github-token-unavailable",
        "discovery-unavailable"}),
    "source-record": frozenset({
        "plan-failed", "publisher-unresolved", "not-publishable", "shard-environment-differs",
        "protected-failed", "tested-failed", "shards-failed", "record-failed", "record-withheld",
        "attest-failed", "bundle-failed", "upload-failed", "published"}),
    "reviewed-runtime": frozenset({
        "flag-off", "disabled", "no-lane-selected", "contracts-tooling-miss", "policy-stale",
        "selection-error", "dead-legacy-lane"}),
    "retained-node": frozenset({"flag-off", "no-node-lane", "dead-legacy-lane"}),
    "retained-native-source": frozenset({"flag-off", "no-lane-selected"}),
    "retained-consumers": frozenset({"flag-off", "no-lane-selected"}),
    "retained-apple": frozenset({"flag-off", "no-lane-selected"}),
    "installed-consumers": frozenset({
        "pin-stale", "no-original", "recipe-differs", "policy-unavailable", "explainer-failed"}),
    "source-validations": frozenset({
        "policy-absent", "pin-stale", "no-original", "recipe-differs", "explainer-failed"}),
    "same-pr-catalog": frozenset({"failed-run-catalog", "preflight-unavailable"}),
    "completed-frozen": frozenset({"wrong-repository", "candidate-catalog-present"}),
    "lane-reuse": frozenset({"rate-limited", "discovery-unavailable", "candidates-dropped"}),
    "validation-reuse": frozenset({"listing-unavailable"}),
    "merge-gate": frozenset({"requirement-unmet", "route-summary-unavailable"}),
}
ROUTES = frozenset(REASONS)

# Legacy run-lane.sh product lanes that cannot execute since 1a805028 (9.5.1
# retires them). Scheduling one in ordinary authorized mode is a certain
# merge-gate failure, so it is the only ``required`` route reason.
DEAD_LEGACY_LANES = ("portable", "node-js", "node-wasm")
DEAD_LEGACY_PREFIX = "desktop-"

_FACT_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_QUERY_URL = re.compile(r"(https?://[^\s?#()]+)\?[^\s()]*")
_USERINFO = re.compile(r"(https?://)[^/\s@?#()]+@")
_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})")
# Secret-shaped variable names (9.5.3 N5). AUTHORIZED / PASSED are plan flags, not secrets.
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASS(?!ED)|PRIVATE|CREDENTIAL|AUTH(?!ORI[SZ])|(?:^|_)PAT(?:_|$)|KEY", re.I)
# Literal flag values that carry no secret; every other non-empty value is masked.
_NOT_SECRET = frozenset({"true", "false", "0", "1", "null", "none", "success", "failure", "skipped", "cancelled"})
_SHORT_SECRET = 8  # Shorter values are masked only as whole tokens, so one letter never shreds a line.


def _environ(environ):
    return os.environ if environ is None else environ


def one_line(text) -> str:
    """Collapse every whitespace and control character (\\r, \\n, U+2028, ...) and defuse a leading ``::``."""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(text)).split())
    return "_" + text if text.startswith("::") else text


def redact(text: str, environ=None) -> str:
    """Mask URL userinfo and queries, token-shaped values and secret-named environment values."""
    text = _TOKEN.sub("***", _QUERY_URL.sub(r"\1?<redacted>", _USERINFO.sub(r"\1<redacted>@", text)))
    for name, value in _environ(environ).items():
        if not (_SECRET_NAME.search(name) and isinstance(value, str) and value.strip()):
            continue
        if value.strip().lower() in _NOT_SECRET or (value.strip().isdigit() and len(value.strip()) <= 3):
            continue
        for candidate in {value, value.strip(), one_line(value)} - {""}:
            if len(candidate) >= _SHORT_SECRET:
                text = text.replace(candidate, "***")
            else:
                text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(candidate)}(?![A-Za-z0-9])", "***", text)
    return text


def _fact(value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (list, tuple)):
        return ",".join(_fact(item) for item in value) or "-"
    text = "_".join(one_line(value).split())
    return text or "-"


def format_line(route: str, reason: str, detail: str, facts=None, *, environ=None) -> str:
    if route not in REASONS:
        raise ValueError(f"Unknown route: {route!r}")
    if reason not in REASONS[route]:
        raise ValueError(f"Unknown reason for route {route}: {reason!r}")
    facts = facts or {}
    if any(type(key) is not str or _FACT_KEY.fullmatch(key) is None for key in facts):
        raise ValueError("Route reason fact keys must be short lowercase identifiers")
    # Redact the raw values first (a multi-line secret), then the single line.
    detail = redact(str(detail), environ)
    facts = {key: value if isinstance(value, (bool, list, tuple)) else redact(str(value), environ)
             for key, value in facts.items()}
    parts = " ".join(f"{key}={_fact(facts[key])}" for key in sorted(facts))
    line = one_line(f"[route:{route}:{reason}] {detail}") + (f" ({parts})" if parts else "")
    line = redact(line, environ)
    return line if len(line) <= MAX_LINE else line[:MAX_LINE - 3] + "..."


def _jsonl_path(environ):
    explicit = environ.get("ROUTE_REASONS_PATH")
    if explicit:
        return Path(explicit)
    runner_temp = environ.get("RUNNER_TEMP")
    return Path(runner_temp) / JSONL_NAME if runner_temp else None


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _cell(text) -> str:
    return one_line(text).replace("|", "\\|")


def _summary_row(environ, route, severity, reason, line) -> None:
    path = environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    summary = Path(path)
    existing = summary.read_text(encoding="utf-8") if summary.exists() else ""
    with summary.open("a", encoding="utf-8") as output:
        if SUMMARY_MARKER not in existing:
            output.write(f"\n{SUMMARY_MARKER}\n{SUMMARY_HEADER}")
        output.write(f"| `{_cell(route)}` | {_cell(severity)} | `{_cell(reason)}` | {_cell(line)} |\n")


def _annotation(severity, line) -> str:
    return f"::{SEVERITIES[severity]}::" + one_line(line).replace("%", "%25")


def emit(route: str, reason: str, severity: str, detail: str, *, environ=None, **facts) -> str:
    """Write one reason to every configured sink and return its line."""
    environ = _environ(environ)
    if severity not in SEVERITIES:
        raise ValueError(f"Unknown route severity: {severity!r}")
    line = format_line(route, reason, detail, facts, environ=environ)
    print(_annotation(severity, line), file=sys.stderr, flush=True)
    path = _jsonl_path(environ)
    if path is not None:
        rows = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        capped = any(json.loads(row).get("kind") == "cap" for row in rows)
        if capped:
            return line
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as output:
            if len(rows) >= MAX_ROWS:
                output.write(_canonical({"kind": "cap", "rows": MAX_ROWS}) + "\n")
                print(f"::notice::route reasons capped at {MAX_ROWS} rows; later reasons are only in the log",
                      file=sys.stderr, flush=True)
                _summary_row(environ, "merge-gate", "info", "rows-capped",
                             f"route reasons capped at {MAX_ROWS} rows")
                return line
            output.write(_canonical({"route": route, "reason": reason, "severity": severity,
                                     "line": line}) + "\n")
    _summary_row(environ, route, severity, reason, line)
    return line


def summarize(path) -> dict:
    """Fold the JSONL rows into the versioned ``route-reasons`` document."""
    rows, capped = [], False
    path = None if path is None else Path(path)
    if path is not None and path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            row = json.loads(raw)
            if row.get("kind") == "cap":
                capped = True
                continue
            if (set(row) != {"route", "reason", "severity", "line"} or row["route"] not in REASONS
                    or row["reason"] not in REASONS[row["route"]] or row["severity"] not in SEVERITIES):
                raise ValueError("Route reason row is malformed")
            rows.append(row)
    return {"schemaVersion": SCHEMA_VERSION, "kind": KIND, "rows": rows, "capped": capped}


def render_table(document: dict, title: str) -> str:
    rows = document.get("rows", [])
    counts = {severity: sum(1 for row in rows if row["severity"] == severity) for severity in SEVERITIES}
    text = (f"\n### {title}\n\n{len(rows)} route reason(s): {counts['required']} required, "
            f"{counts['cost']} cost, {counts['info']} info" + (" (capped)" if document.get("capped") else "")
            + "\n\n")
    if rows:
        text += SUMMARY_HEADER + "".join(
            f"| `{_cell(row['route'])}` | {_cell(row['severity'])} | `{_cell(row['reason'])}` | {_cell(row['line'])} |\n"
            for row in rows)
    return text


def _write_output(path, name, value) -> None:
    if not path:
        return
    if "\n" in value or "\r" in value:
        raise ValueError("Route output value is not a single line")
    with open(path, "a", encoding="utf-8") as output:
        output.write(f"{name}={value}\n")


def summarize_job(*, environ=None, title="Route summary", fail_on_required=False) -> int:
    """Export ``route_reasons``, write the job table and fail only on a required reason."""
    environ = _environ(environ)
    document = summarize(_jsonl_path(environ))
    exported = dict(document, rows=list(document["rows"]))
    # The plan's outputs travel whole into reusable workflows (planOutputs) and
    # environment strings: keep this diagnostic output small. The cap drops the
    # latest info rows first, then cost, then required, and keeps emission order.
    while exported["rows"] and len(_canonical(exported).encode()) > MAX_OUTPUT_BYTES:
        for severity in ("info", "cost", "required"):
            index = next((i for i in reversed(range(len(exported["rows"])))
                          if exported["rows"][i]["severity"] == severity), None)
            if index is not None:
                del exported["rows"][index]
                break
        exported["capped"] = True
    _write_output(environ.get("GITHUB_OUTPUT"), "route_reasons", _canonical(exported))
    table = render_table(document, title)
    print(table, file=sys.stderr, flush=True)
    if environ.get("GITHUB_STEP_SUMMARY"):
        with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(table)
    required = [row for row in document["rows"] if row["severity"] == "required"]
    for row in required:
        print(_annotation("required", row["line"]), file=sys.stderr, flush=True)
    return REQUIRED_EXIT if fail_on_required and required else 0


# --------------------------------------------------------------------------
# Read-only explainers for the FROZEN retained selectors (FU-08). They repeat
# only the selectors' read steps and never feed selection; the differential
# test pins them to return None for exactly the lanes the selector reuses.

_CI = Path(__file__).resolve().parents[3] / "ci"


def _ci_path():
    if str(_CI) not in sys.path:
        sys.path.insert(0, str(_CI))


def _changed_paths(current: str, original: str, limit=5) -> list[str]:
    left, right = set(current.splitlines()), set(original.splitlines())
    paths = sorted({line.split("\t", 3)[-1] for line in left ^ right if line})
    return paths[:limit] + (["..."] if len(paths) > limit else [])


def _recipe_reason(current, original) -> str | None:
    if current == original:
        return None
    paths = [path for side in range(len(current))
             for path in _changed_paths(current[side], original[side])]
    return "recipe-differs:" + ",".join(paths[:5] + (["..."] if len(paths) > 5 else []))


def explain_installed_miss(lanes, *, root, revision, workflow_sha, policy_path, native_policy_path) -> dict:
    """Per lane: pin-stale, no-original, recipe-differs:<paths> or None (the selector reuses it)."""
    _ci_path()
    import sdk_android_evidence_capture as capture
    from products.inventory import git_inventory, load_canonical_json_bytes, read_regular_file_bytes
    lanes = list(lanes)
    if policy_path is None or native_policy_path is None:
        return {lane: "policy-unavailable" for lane in lanes}
    root = Path(root).resolve(strict=True)
    policy = capture.validate_installed_consumer_policy(read_regular_file_bytes(
        Path(policy_path), max_bytes=capture._INSTALLED_POLICY_LIMIT))
    native = load_canonical_json_bytes(read_regular_file_bytes(Path(native_policy_path), max_bytes=16 * 1024 * 1024))
    if type(native) is not dict or native.get("sdkCompletion") != policy["sdkCompletion"]:
        return {lane: "pin-stale" for lane in lanes}
    current = (git_inventory(root, revision, capture._INSTALLED_RECIPE),
               git_inventory(root, workflow_sha, (capture._INSTALLED_WORKFLOW,)))
    result = {}
    for lane in lanes:
        row = policy["originals"].get(lane)
        if row is None:
            result[lane] = "no-original"
            continue
        original = (git_inventory(root, row["producer"]["tree"], capture._INSTALLED_RECIPE),
                    git_inventory(root, row["workflowSha"], (capture._INSTALLED_WORKFLOW,)))
        result[lane] = _recipe_reason(current, original)
    return result


def explain_source_miss(lanes, *, root, revision, workflow_sha, native_policy_path) -> dict:
    """Per lane: policy-absent, pin-stale, no-original, recipe-differs:<paths> or None."""
    _ci_path()
    import sdk_android_evidence_capture as capture
    from products.inventory import (git_inventory, git_regular_blob_bytes, load_canonical_json_bytes,
                                    read_regular_file_bytes, run_git)
    lanes = list(lanes)
    root = Path(root).resolve(strict=True)
    if not run_git(root, "ls-tree", "-z", workflow_sha, "--", capture._SOURCE_POLICY, binary=True):
        return {lane: "policy-absent" for lane in lanes}
    policy = capture.validate_source_validation_policy(git_regular_blob_bytes(
        root, workflow_sha, capture._SOURCE_POLICY, max_bytes=capture._INSTALLED_POLICY_LIMIT))
    native = load_canonical_json_bytes(read_regular_file_bytes(Path(native_policy_path), max_bytes=16 * 1024 * 1024))
    native = native if type(native) is dict else {}
    runtime_pin = {field: native.get(field) for field in policy["runtimeCompletion"]}

    def recipe(tree, workflow, swift):
        return (git_inventory(root, tree, capture._SOURCE_SWIFT_RECIPE if swift else capture._SOURCE_NATIVE_RECIPE),
                git_inventory(root, workflow, (capture._SOURCE_WORKFLOWS[
                    "ios-swift-build" if swift else "desktop-linux-x64"],)))

    result = {}
    for lane in lanes:
        swift = lane == "ios-swift-build"
        if (policy["sdkCompletion"] != native.get("sdkCompletion") if swift
                else policy["runtimeCompletion"] != runtime_pin):
            result[lane] = "pin-stale"
            continue
        row = policy["originals"].get(lane)
        if row is None:
            result[lane] = "no-original"
            continue
        result[lane] = _recipe_reason(recipe(revision, workflow_sha, swift),
                                      recipe(row["producer"]["tree"], row["workflowSha"], swift))
    return result


# --------------------------------------------------------------------------
# Plan routes (S7-S13) and the required dead-legacy-lane rule.

_REVIEWED_FLAGS = ("ORDINARY_MODE", "AUTHORIZED", "VALIDATION_REUSED", "NATIVE_READY", "NATIVE_FULL_REUSE",
                   "REVIEWED_CALLBACK")
_NATIVE_FLAGS = ("ORDINARY_MODE", "AUTHORIZED", "VALIDATION_REUSED", "NATIVE_READY", "NATIVE_FULL_REUSE")
_CONSUMER_FLAGS = ("CONSUMER_MODE", "AUTHORIZED", "VALIDATION_REUSED", "NATIVE_READY", "NATIVE_FULL_REUSE")
_APPLE_FLAGS = ("ORDINARY_MODE", "AUTHORIZED", "VALIDATION_REUSED", "NATIVE_READY", "NATIVE_FULL_REUSE",
                "APPLE_CALLBACK")


def _expected(names):
    return ["false" if name == "VALIDATION_REUSED" else "true" for name in names]


def _off_flags(environ, names) -> list[str]:
    return [f"{name.lower()}={environ.get(name) or '-'}" for name, want in zip(names, _expected(names))
            if environ.get(name, "") != want]


def _lanes(raw) -> list[str]:
    try:
        rows = json.loads(raw or "[]")
    except ValueError:
        return []
    rows = rows.get("include", []) if isinstance(rows, dict) else rows
    return [row["lane"] for row in rows if isinstance(row, dict) and isinstance(row.get("lane"), str)]


def dead_legacy_lanes(lanes) -> list[str]:
    return sorted(lane for lane in set(lanes)
                  if lane in DEAD_LEGACY_LANES or lane.startswith(DEAD_LEGACY_PREFIX))


def _merge_mode(environ) -> bool:
    return (environ.get("ORDINARY_MODE") == "true" and environ.get("AUTHORIZED") == "true"
            and environ.get("VALIDATION_REUSED") == "false")


def _guarded(environ, route, reason, function):
    try:
        return function()
    except Exception as error:  # noqa: BLE001 - diagnostics never fail or decide anything.
        emit(route, reason, "info", "The route explainer could not run; the decision above is unchanged",
             environ=environ, error=type(error).__name__)
        return None


def _flag_route(environ, route, enabled_name, names, *, detail):
    """Emit why a flag-vector route is off; return its off-cause (None when on)."""
    if environ.get(enabled_name) == "true":
        return None
    off = _off_flags(environ, names)
    severity = "cost" if _merge_mode(environ) else "info"
    if off:
        emit(route, "flag-off", severity, detail, environ=environ, off=off)
        return "flag-off"
    emit(route, "no-lane-selected", "info", "Every flag holds but the plan selects no lane for this route",
         environ=environ)
    return "no-lane-selected"


def explain_reviewed_runtime(environ, root, plan) -> str | None:
    if environ.get("REVIEWED_RUNTIME") == "true":
        return None
    off = _off_flags(environ, _REVIEWED_FLAGS)
    if off:
        emit("reviewed-runtime", "flag-off", "cost" if _merge_mode(environ) else "info",
             "Reviewed Runtime routing is off; selected legacy Runtime lanes stay scheduled",
             environ=environ, off=off)
        return "flag-off"
    if plan is None:
        raise ValueError("The impact plan is unavailable")
    spec = importlib.util.spec_from_file_location(
        "runtime_reviewed_explainer", Path(__file__).resolve().with_name("runtime_reviewed_validation.py"))
    reader = importlib.util.module_from_spec(spec)
    _ci_path()
    spec.loader.exec_module(reader)
    reasons = []
    reader.select_reviewed_runtime_routing(plan, root=Path(root), trusted_workflow_sha=environ.get(
        "TRUSTED_WORKFLOW_SHA", ""), enabled=True, tooling_miss=environ.get("TOOLING_MISS") != "false",
        reasons=reasons)
    details = {"disabled": "Reviewed Runtime routing is disabled",
               "no-lane-selected": "The plan selects no reviewed Runtime lane",
               "contracts-tooling-miss": "Only the Contract lane was selected and release tooling missed",
               "policy-stale": "The protected reviewed Runtime policy no longer matches the current sources"}
    for reason, facts in reasons:
        severity = "info" if reason == "no-lane-selected" else "cost"
        emit("reviewed-runtime", reason, severity, details[reason], environ=environ, **facts)
    return reasons[0][0] if reasons else None


def explain_plan(environ=None, root=None) -> int:
    """Emit one reason per plan route that does not apply. Never fails, never decides."""
    environ = _environ(environ)
    root = Path.cwd() if root is None else Path(root)
    plan_path = root / "build/ci/impact-plan.json"
    plan = _guarded(environ, "reviewed-runtime", "selection-error",
                    lambda: json.loads(plan_path.read_text(encoding="utf-8"))) if plan_path.exists() else None
    reviewed = _guarded(environ, "reviewed-runtime", "selection-error",
                        lambda: explain_reviewed_runtime(environ, root, plan))
    # node-js is never a reviewed lane, so the final matrix keeps it exactly
    # when retained Node-JS left it in the product selection.
    selected = _lanes(environ.get("PRODUCT_MATRIX"))
    node = None
    if environ.get("RETAINED_NODE_JS") != "true":
        if "node-js" not in selected:
            emit("retained-node", "no-node-lane", "info", "The plan schedules no Node-JS product lane",
                 environ=environ)
        else:
            node = "flag-off"
            emit("retained-node", "flag-off", "cost" if _merge_mode(environ) else "info",
                 "Retained Node-JS is off; the legacy node-js lane stays scheduled", environ=environ,
                 off=_off_flags(environ, _NATIVE_FLAGS) or ["node-lane-actions"])
    _flag_route(environ, "retained-native-source", "RETAINED_NATIVE_SOURCE", _NATIVE_FLAGS,
                detail="Retained native source tests are off; desktop source tests run on the legacy matrix")
    _flag_route(environ, "retained-consumers", "RETAINED_CONSUMERS", _CONSUMER_FLAGS,
                detail="Retained installed consumers are off; consumer lanes run fresh")
    _flag_route(environ, "retained-apple", "RETAINED_APPLE", _APPLE_FLAGS,
                detail="Retained Apple validation is off; Apple lanes run fresh")
    sha = environ.get("TRUSTED_WORKFLOW_SHA", "")
    if plan is not None and environ.get("RETAINED_CONSUMERS") == "true":
        missed = _lanes(environ.get("CONSUMER_MISSES"))
        if missed:
            explained = _guarded(environ, "installed-consumers", "explainer-failed", lambda: explain_installed_miss(
                missed, root=root, revision=plan["validationCommit"], workflow_sha=sha,
                policy_path=environ.get("CODEX_AGENT_COMPLETED_INSTALLED_CONSUMERS_POLICY") or None,
                native_policy_path=environ.get("CODEX_AGENT_COMPLETED_REUSE_POLICY") or None)) or {}
            _emit_misses(environ, "installed-consumers", explained,
                         "Installed consumer lane runs fresh: no completed original applies")
    if plan is not None:
        missed = _lanes(environ.get("SOURCE_MISSES")) + (["ios-swift-build"] if environ.get("SWIFT_MISS") == "true"
                                                         else [])
        if missed and environ.get("CODEX_AGENT_COMPLETED_REUSE_POLICY"):
            explained = _guarded(environ, "source-validations", "explainer-failed", lambda: explain_source_miss(
                missed, root=root, revision=plan["validationCommit"], workflow_sha=sha,
                native_policy_path=environ["CODEX_AGENT_COMPLETED_REUSE_POLICY"])) or {}
            _emit_misses(environ, "source-validations", explained,
                         "Source validation lane runs fresh: no completed original applies")
    if _merge_mode(environ):
        product, desktop = _lanes(environ.get("PRODUCT_MATRIX")), _lanes(environ.get("DESKTOP_MATRIX"))
        if environ.get("LINUX_ARM64") == "true":  # It has its own plan output; the desktop matrix never lists it.
            desktop.append("desktop-linux-arm64")
        dead = [lane for lane in dead_legacy_lanes(product + desktop) if lane != "node-js"]
        # No job executes these lanes, so one that is still scheduled is fatal whether or not the reviewed route is on.
        if dead:
            emit("reviewed-runtime", "dead-legacy-lane", "required",
                 "A legacy lane that cannot run since 1a805028 is still scheduled and no job executes it; "
                 "the merge gate would fail later", environ=environ, lanes=dead, cause=reviewed or "unknown")
        if environ.get("RETAINED_NODE_JS") != "true" and "node-js" in product:
            emit("retained-node", "dead-legacy-lane", "required",
                 "Retained Node-JS is off and the legacy node-js lane that cannot run since 1a805028 is "
                 "scheduled; the merge gate would fail later", environ=environ, lanes=["node-js"],
                 cause=node or "unknown")
    return 0


def _emit_misses(environ, route, explained, detail):
    for lane in sorted(explained):
        value = explained[lane]
        if value is None:
            continue  # Selected, eligible and still fresh: nothing to explain.
        reason, _, paths = value.partition(":")
        facts = {"lane": lane}
        if paths:
            facts["paths"] = paths
        emit(route, reason, "cost", detail, environ=environ, **facts)


# --------------------------------------------------------------------------
# FU-04: a same-PR catalog from an unsuccessful run blocks the plan. The FROZEN
# product_reuse gate still decides; this preflight only names it up front.


def same_pr_catalog_preflight(environ=None, root=None, *, plan_path="build/ci/impact-plan.json") -> int:
    environ = _environ(environ)
    root = Path.cwd() if root is None else Path(root)

    def run():
        _ci_path()
        import product_reuse as products
        plan = json.loads((root / plan_path).read_text(encoding="utf-8"))
        pull_request = plan.get("pullRequest")
        if pull_request is None:
            return
        api, token = environ.get("GITHUB_API_URL", "https://api.github.com"), environ.get("GITHUB_TOKEN", "")
        repository = plan["repository"]
        artifacts = products._catalog_artifacts(f"{api}/repos/{repository}/actions/artifacts", token)
        versions = products._versions(root, plan["validationCommit"])
        for artifact in products._candidate_artifacts(artifacts, "same-pr", pull_request, versions):
            run_id = (artifact.get("workflow_run") or {}).get("id")
            observed = products.api_json(f"{api}/repos/{repository}/actions/runs/{run_id}", token)
            if observed.get("status") == "completed" and observed.get("conclusion") != "success":
                # A single-attempt run is certainly the catalog's own failed attempt.
                severity = "required" if observed.get("run_attempt") == 1 else "cost"
                emit("same-pr-catalog", "failed-run-catalog", severity,
                     "A same-PR product catalog comes from a run that did not succeed; product-reuse rejects "
                     "it. Remedy: delete the artifact (standing approval) or rerun",
                     environ=environ, artifact=artifact.get("id"), name=artifact.get("name"), run=run_id,
                     conclusion=observed.get("conclusion") or "-", attempt=observed.get("run_attempt") or "-")

    _guarded(environ, "same-pr-catalog", "preflight-unavailable", run)
    return 0


def _facts(values) -> dict:
    facts = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator:
            raise SystemExit(f"Route fact must be key=value: {value!r}")
        facts[key] = item
    return facts


def main(argv=None, *, environ=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0], allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    emitted = commands.add_parser("emit")
    emitted.add_argument("--route", required=True)
    emitted.add_argument("--reason", required=True)
    emitted.add_argument("--severity", required=True)
    emitted.add_argument("--detail", required=True)
    emitted.add_argument("facts", nargs="*")
    folded = commands.add_parser("summarize")
    folded.add_argument("--title", default="Route summary")
    folded.add_argument("--fail-on-required", action="store_true")
    commands.add_parser("explain-plan")
    preflight = commands.add_parser("same-pr-catalogs")
    preflight.add_argument("--plan", default="build/ci/impact-plan.json")
    arguments = parser.parse_args(argv)
    environ = _environ(environ)
    if arguments.command == "emit":
        emit(arguments.route, arguments.reason, arguments.severity, arguments.detail, environ=environ,
             **_facts(arguments.facts))
        return 0
    if arguments.command == "explain-plan":
        return explain_plan(environ)
    if arguments.command == "same-pr-catalogs":
        return same_pr_catalog_preflight(environ, plan_path=arguments.plan)
    return summarize_job(environ=environ, title=arguments.title, fail_on_required=arguments.fail_on_required)


if __name__ == "__main__":
    raise SystemExit(main())
