"""Continuous ordinary-mode canary (Phase 9.5.2).

Ordinary mode is the merge path: a pull request or a fresh merge group with no
recovery, tooling-only or full-reuse input. It went unexercised from 2026-08-25
to 2026-11-23 because jobs were skipped silently, and three Phase 9 blockers
lived only there. This module makes two read-only checks, run on every PR by the
ci/tests shards and daily on the default branch by ``CI / ordinary-canary``:

1. Reachability. Every job of ci.yml and product-validation.yml is evaluated
   statically in ordinary mode. The jobs that are *definitely* skipped must be
   exactly the reviewed mode-only set below, and each of them must be skipped by
   its own mode guard, never by an inherited implicit ``success()``. A new skip
   (a deliberately or accidentally broken ordinary-only gate) fails the canary.
2. Retained-input expiry (FU-09). Every artifact ID pinned in the policy sources
   (plus the reviewed watch list, currently empty) is read with a GET. A missing or expired artifact
   fails; one expiring within FAIL_DAYS fails; within WARN_DAYS it warns.

Only GitHub GETs are issued. Nothing is written.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterable, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_workflow_job_status_gates import (  # noqa: E402
    _MODE_INPUTS, _STATUS_FUNCTIONS, _UNKNOWN, _Evaluator, _jobs, _truthy,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
REPOSITORY = "codex-agent-labs/codex-agent"
ORDINARY_EVENTS = ("pull_request", "merge_group")

# Reviewed: the jobs ordinary mode skips by design, each behind its own mode guard.
ORDINARY_SKIPPED = {
    "product-validation.yml": frozenset((
        "android-sdk-apk",            # sdkRecoveryOnly
        "dispatch-authorization",     # workflow_dispatch / recovery inputs
        "recovery-controls",          # recovery inputs
        "sdk-completion-full-reuse",  # fullReuseAcceptanceOnly
        "tooling-only-status",        # toolingOnly
        "tooling-plan",               # toolingOnly
    )),
    "ci.yml": frozenset((
        "build-logic-diagnostics", "contract-phase10-record", "ordinary-canary",
        "runtime-library-authorizations", "runtime-phase10-record", "runtime-toolchain-capture",
        "sdk-failed-catalog-custody", "sdk-phase10-authority", "sdk-phase10-maven-sidecars",
        "sdk-phase10-record", "sdk-runtime-library-validation",
    )),
}
# Reviewed: jobs a fresh merge group also skips, each guarded by github.event_name == 'pull_request'.
EVENT_SKIPPED = {
    ("product-validation.yml", "merge_group"): frozenset((
        "retained-validation-record", "sdk-catalog", "sdk-partial-catalog",
    )),
}

# Discovered (not pinned) retained inputs whose expiry ends a reuse route. Empty by review: the
# source-check record (FU-09) is re-produced by every campaign (30-day retention) and found by name,
# so a fixed ID would only go stale; the pinned originals above are the expiring inputs.
WATCHED_ARTIFACTS: tuple[int, ...] = ()
WARN_DAYS = 45
FAIL_DAYS = 14

_PINNED = re.compile(r"""(?:artifactId|ArtifactId|artifact_id|ARTIFACT_ID)["']?\s*[:=]\s*["']?([1-9][0-9]{9,11})\b""")
_POLICY_SUFFIXES = (".py", ".yml", ".json", ".sh")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")


def _name(record: Mapping[str, object]) -> str:
    """Artifact names reach workflow-command lines, so keep only inert characters."""
    return _SAFE_NAME.sub("?", str(record.get("name", "")))[:160]


def _ordinary_context(event: str) -> dict[str, object]:
    context: dict[str, object] = {f"inputs.{name}": False for name in _MODE_INPUTS}
    context["github.event_name"] = event
    context["inputs.purpose"] = ""
    for key, value in (("validation_reused", "false"), ("validation_reuse_kind", ""),
                       ("event_authorized", "true"), ("remote_build_authorized", "true"),
                       ("product_work_authorized", "true")):
        context[f"needs.plan.outputs.{key}"] = value
    return context


def ordinary_job_states(text: str, event: str) -> dict[str, tuple[str, str]]:
    """Map each job to (state, cause): state 'skip' or 'maybe'; cause 'own', 'inherited' or ''."""
    jobs = _jobs(text)
    context = _ordinary_context(event)
    state: dict[str, tuple[str, str]] = {}

    def resolve(name: str) -> tuple[str, str]:
        if name in state:
            return state[name]
        for parent in jobs[name]["needs"]:
            resolve(parent)
        local = dict(context)
        for parent in jobs[name]["needs"]:
            local[f"needs.{parent}.result"] = "skipped" if state[parent][0] == "skip" else _UNKNOWN
        condition = jobs[name]["if"]
        own = True if condition is None else _Evaluator(condition, local).evaluate()
        implicit = condition is None or not _STATUS_FUNCTIONS.search(condition)
        if own is not _UNKNOWN and not _truthy(own):
            state[name] = ("skip", "own")
        elif implicit and any(state[parent][0] == "skip" for parent in jobs[name]["needs"]):
            state[name] = ("skip", "inherited")
        else:
            state[name] = ("maybe", "")
        return state[name]

    for name in jobs:
        resolve(name)
    return state


def reachability_failures(texts: Mapping[str, str]) -> list[str]:
    failures = []
    for workflow, text in texts.items():
        for event in ORDINARY_EVENTS:
            allowed = ORDINARY_SKIPPED[workflow] | EVENT_SKIPPED.get((workflow, event), frozenset())
            states = ordinary_job_states(text, event)
            skipped = {name for name, (value, _) in states.items() if value == "skip"}
            for name in sorted(skipped - allowed):
                failures.append(f"{workflow} {event}: {name} is skipped in ordinary mode ({states[name][1]})")
            for name in sorted(allowed - skipped):
                failures.append(f"{workflow} {event}: reviewed mode-only job {name} is no longer skipped; review the list")
            for name in sorted(allowed & skipped):
                if states[name][1] != "own":
                    failures.append(f"{workflow} {event}: {name} is skipped by an inherited implicit success()")
    return failures


def pinned_artifact_ids(root: Path = ROOT) -> dict[int, list[str]]:
    """Every artifact ID literal in the non-test policy sources, with its locations."""
    found: dict[int, list[str]] = {}
    for base in (root / "ci", root / ".github"):
        for path in sorted(base.rglob("*")):
            relative = path.relative_to(root).as_posix()
            if (not path.is_file() or not relative.endswith(_POLICY_SUFFIXES)
                    or "/tests/" in f"/{relative}" or "__pycache__" in relative):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                for match in _PINNED.finditer(line):
                    found.setdefault(int(match.group(1)), []).append(f"{relative}:{number}")
    return found


def expiry_findings(ids: Iterable[int], fetch: Callable[[int], dict | None], now: _dt.datetime,
                    warn_days: int = WARN_DAYS, fail_days: int = FAIL_DAYS) -> tuple[list[str], list[str]]:
    """Return (failures, warnings) for the given artifact IDs."""
    failures, warnings = [], []
    for artifact in sorted(set(ids)):
        record = fetch(artifact)
        if record is None:
            failures.append(f"artifact {artifact} is missing")
            continue
        if record.get("expired"):
            failures.append(f"artifact {artifact} ({_name(record)}) has expired")
            continue
        stamp = str(record["expires_at"])
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
            failures.append(f"artifact {artifact} has an unreadable expiry")
            continue
        expires = _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        days = (expires - now).total_seconds() / 86400
        line = f"artifact {artifact} ({_name(record)}) expires {stamp} ({days:.1f} days)"
        if days <= fail_days:
            failures.append(line)
        elif days <= warn_days:
            warnings.append(line)
    return failures, warnings


def _github_fetch(token: str) -> Callable[[int], dict | None]:
    def fetch(artifact: int) -> dict | None:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{artifact}",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "codex-agent-ordinary-canary"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
    return fetch


def check_apple_history(token: str) -> None:
    """The protected publisher holds all consumed bytes of the archived groups."""
    sys.path.insert(0, str(ROOT / "ci"))
    from sdk_apple_upload_locator import apple_history_files, require_history_bytes

    def get(path, limit, media="application/vnd.github+json"):
        request = urllib.request.Request(f"https://api.github.com/repos/{REPOSITORY}/{path}",
            headers={"Accept": media, "Authorization": f"Bearer {token}",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "codex-agent-ordinary-canary"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(limit + 1)

    revision = json.loads(get("git/ref/heads/reuse-authority", 65536))["object"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid Apple history revision")
    for digest, limit in apple_history_files().items():
        raw = get(f"contents/.reuse/apple-history/{digest[7:]}?ref={revision}",
                  limit, "application/vnd.github.raw+json")
        require_history_bytes(digest, raw)
    print(f"[canary:apple-history] 12 verified original members at {revision}")


def main() -> int:
    texts = {name: (WORKFLOWS / name).read_text(encoding="utf-8") for name in ORDINARY_SKIPPED}
    failures = reachability_failures(texts)
    print(f"[canary:reachability] {'ok' if not failures else 'FAILED'}")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        failures.append("GITHUB_TOKEN is required for the expiry check")
    else:
        ids = set(pinned_artifact_ids()) | set(WATCHED_ARTIFACTS)
        expired, warnings = expiry_findings(ids, _github_fetch(token), _dt.datetime.now(_dt.timezone.utc))
        print(f"[canary:expiry] {len(ids)} artifacts, {len(expired)} failing, {len(warnings)} expiring within {WARN_DAYS} days")
        for line in warnings:
            print(f"::warning::{line}")
        failures.extend(expired)
        check_apple_history(token)
    for line in failures:
        print(f"::error::{line}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
