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
_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})")
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSPHRASE|PRIVATE|CREDENTIAL|(?:^|_)KEY$", re.I)


def _environ(environ):
    return os.environ if environ is None else environ


def redact(text: str, environ=None) -> str:
    """Mask URL query strings, token-shaped values and secret-named environment values."""
    text = _TOKEN.sub("***", _QUERY_URL.sub(r"\1?<redacted>", text))
    for name, value in _environ(environ).items():
        if _SECRET_NAME.search(name) and isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, "***")
    return text


def _fact(value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (list, tuple)):
        return ",".join(_fact(item) for item in value) or "-"
    text = "_".join(str(value).split())
    return text or "-"


def format_line(route: str, reason: str, detail: str, facts=None, *, environ=None) -> str:
    if route not in REASONS:
        raise ValueError(f"Unknown route: {route!r}")
    if reason not in REASONS[route]:
        raise ValueError(f"Unknown reason for route {route}: {reason!r}")
    facts = facts or {}
    if any(type(key) is not str or _FACT_KEY.fullmatch(key) is None for key in facts):
        raise ValueError("Route reason fact keys must be short lowercase identifiers")
    parts = " ".join(f"{key}={_fact(facts[key])}" for key in sorted(facts))
    line = " ".join(f"[route:{route}:{reason}] {detail}".split()) + (f" ({parts})" if parts else "")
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


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _summary_row(environ, route, severity, reason, line) -> None:
    path = environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    summary = Path(path)
    existing = summary.read_text(encoding="utf-8") if summary.exists() else ""
    with summary.open("a", encoding="utf-8") as output:
        if SUMMARY_MARKER not in existing:
            output.write(f"\n{SUMMARY_MARKER}\n{SUMMARY_HEADER}")
        output.write(f"| `{route}` | {severity} | `{_cell(reason)}` | {_cell(line)} |\n")


def _annotation(severity, line) -> str:
    return f"::{SEVERITIES[severity]}::" + line.replace("%", "%25")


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
            f"| `{row['route']}` | {row['severity']} | `{_cell(row['reason'])}` | {_cell(row['line'])} |\n"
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
    _write_output(environ.get("GITHUB_OUTPUT"), "route_reasons", _canonical(document))
    table = render_table(document, title)
    print(table, file=sys.stderr, flush=True)
    if environ.get("GITHUB_STEP_SUMMARY"):
        with open(environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(table)
    required = [row for row in document["rows"] if row["severity"] == "required"]
    for row in required:
        print(_annotation("required", row["line"]), file=sys.stderr, flush=True)
    return 1 if fail_on_required and required else 0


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
    arguments = parser.parse_args(argv)
    environ = _environ(environ)
    if arguments.command == "emit":
        emit(arguments.route, arguments.reason, arguments.severity, arguments.detail, environ=environ,
             **_facts(arguments.facts))
        return 0
    return summarize_job(environ=environ, title=arguments.title, fail_on_required=arguments.fail_on_required)


if __name__ == "__main__":
    raise SystemExit(main())
