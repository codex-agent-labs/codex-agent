"""Loud routes (9.5.3): one structured, diagnostic-only reason per route that does not apply."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from ci.tests import source_checks as checks
from ci.tests.runner_scope import pin_route_sinks

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".github/actions/run-ci-lane/route_reasons.py"
spec = importlib.util.spec_from_file_location("route_reasons", SOURCE)
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)


def sinks(directory, **extra):
    directory = Path(directory)
    return {"GITHUB_STEP_SUMMARY": str(directory / "summary.md"), "GITHUB_OUTPUT": str(directory / "output"),
            "ROUTE_REASONS_PATH": str(directory / "reasons.jsonl"), **extra}


def quiet():
    return contextlib.redirect_stderr(io.StringIO())


class FormatTest(unittest.TestCase):
    def test_unknown_route_reason_or_severity_raises(self):
        with self.assertRaisesRegex(ValueError, "Unknown route"):
            routes.format_line("nowhere", "plan-failed", "x", environ={})
        with self.assertRaisesRegex(ValueError, "Unknown reason"):
            routes.format_line("source-reuse", "made-up", "x", environ={})
        with self.assertRaisesRegex(ValueError, "severity"), quiet():
            routes.emit("source-reuse", "plan-failed", "loud", "x", environ={})
        with self.assertRaisesRegex(ValueError, "fact keys"):
            routes.format_line("source-reuse", "plan-failed", "x", {"Bad Key": 1}, environ={})

    def test_line_is_single_bounded_and_sorted(self):
        line = routes.format_line("source-reuse", "plan-failed", "a\nb\t c", {"z": "1 2", "a": True,
                                                                              "m": ["x", "y"]}, environ={})
        self.assertEqual("[route:source-reuse:plan-failed] a b c (a=true m=x,y z=1_2)", line)
        long = routes.format_line("source-reuse", "plan-failed", "x" * 1000, environ={})
        self.assertEqual(routes.MAX_LINE, len(long))
        self.assertNotIn("\n", long)
        self.assertTrue(long.endswith("..."))

    def test_redaction_masks_queries_tokens_and_secret_environment_values(self):
        environ = {"GITHUB_TOKEN": "s3cr3t-value-123", "REUSE_AUTHORITY_READ_TOKEN": "another-secret",
                   "SHORT_TOKEN": "abc", "PLAIN": "s3cr3t-value-123x"}
        line = routes.format_line(
            "source-reuse", "discovery-unavailable",
            "fetch https://api.github.com/x?token=abc&sig=1 failed with s3cr3t-value-123",
            {"url": "https://example.invalid/a?b=c", "token": "ghp_" + "A" * 36, "other": "another-secret"},
            environ=environ)
        for secret in ("token=abc", "sig=1", "b=c", "s3cr3t-value-123", "ghp_", "another-secret"):
            self.assertNotIn(secret, line)
        self.assertIn("https://api.github.com/x?<redacted>", line)
        # 9.5.3 N5: short secret-named values are masked too (as whole tokens).
        self.assertEqual("x *** y abcdef", routes.redact("x abc y abcdef", environ))

    def test_redaction_covers_userinfo_and_every_secret_shaped_name(self):
        environ = {"DEPLOY_PAT": "pat-value", "PAT_FOR_X": "patx", "NPM_AUTH": "a1b2", "SSH_PASS": "pw",
                   "API_KEY_ID": "k9", "SIGNING_KEYSTORE": "store-secret", "MY_SECRET": "s",
                   "AUTHORIZED": "true", "EVENT_AUTHORIZED": "yes", "SOURCE_CHECKS_PASSED": "ok",
                   "SOME_TOKEN": "1", "OTHER_TOKEN": "false", "COUNT_KEY": "42"}
        text = ("https://user:hunter2@example.invalid/p and http://only-user@h.invalid/ pat-value patx a1b2 pw k9 "
                "store-secret s | yes ok exit=1 false 42")
        line = routes.format_line("source-reuse", "discovery-unavailable", text, {"url": "https://u:p@x.invalid"},
                                  environ=environ)
        for secret in ("user:", "hunter2", "only-user", "pat-value", "patx", "a1b2", " pw ", " k9 ",
                       "store-secret", " s ", "u:p@"):
            self.assertNotIn(secret, line)
        self.assertIn("https://<redacted>@example.invalid/p", line)
        self.assertIn("url=https://<redacted>@x.invalid", line)
        # Plan flags, booleans and tiny counters are not secrets and stay readable.
        for kept in (" yes ", " ok ", "exit=1", " false ", " 42"):
            self.assertIn(kept, line)
        multi = {"PRIVATE_KEY": "-----BEGIN KEY-----\nabcdefgh\n-----END KEY-----"}
        self.assertNotIn("abcdefgh", routes.format_line("source-reuse", "plan-failed",
                                                         "key " + multi["PRIVATE_KEY"], environ=multi))

    def test_source_checks_route_is_byte_identical_to_emit(self):
        environ = {"GITHUB_TOKEN": "s3cr3t-value-123", "SHORT_PAT": "ab"}
        cases = [("source-record", "shard-environment-differs", "cost", "Shards differ | here",
                  {"keys": "imageOS,python"}),
                 ("source-reuse", "no-authenticated-record", "cost", "see https://x.invalid/a?b=c s3cr3t-value-123",
                  {"failure_count": "3"}),
                 ("source-reuse", "discovery-unavailable", "info", "x" * 500, {}),
                 ("source-reuse", "discovery-unavailable", "info", "a\n::error::x %0A::add-mask::y\u2028z",
                  {"error": "e\r\n::warning::w"}),
                 ("source-reuse", "discovery-unavailable", "info", "https://u:p@x.invalid ab k", {"k": "ab"})]
        for route, reason, severity, detail, facts in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as left, \
                    tempfile.TemporaryDirectory() as right:
                one, two = io.StringIO(), io.StringIO()
                with contextlib.redirect_stderr(one):
                    expected = routes.emit(route, reason, severity, detail,
                                           environ={**environ, "GITHUB_STEP_SUMMARY": f"{left}/s"}, **facts)
                with contextlib.redirect_stderr(two):
                    actual = checks._route(route, reason, severity, detail,
                                           environ={**environ, "GITHUB_STEP_SUMMARY": f"{right}/s"}, **facts)
                self.assertEqual(expected.encode(), actual.encode())
                self.assertEqual(one.getvalue(), two.getvalue())
                self.assertEqual(Path(left, "s").read_bytes(), Path(right, "s").read_bytes())

    def test_every_source_checks_route_uses_a_closed_reason(self):
        tree = ast.parse((ROOT / "ci/tests/source_checks.py").read_text())
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", None) == "_route"]
        self.assertGreaterEqual(len(calls), 3)
        for call in calls:
            route, reason, severity = call.args[:3]
            self.assertIn(severity.value, routes.SEVERITIES)
            if isinstance(reason, ast.Constant):
                self.assertIn(reason.value, routes.REASONS[route.value])
            else:  # The discovery miss reason itself (its prefix before any ':').
                self.assertEqual("source-reuse", route.value)
        for reason in ("no-attested-record", "github-token-unavailable", "no-authenticated-record",
                       "discovery-unavailable"):
            self.assertIn(f'"{reason}', (ROOT / "ci/tests/source_checks.py").read_text())
            self.assertIn(reason, routes.REASONS["source-reuse"])


class SinkTest(unittest.TestCase):
    def test_emit_writes_annotation_summary_row_and_jsonl(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                routes.emit("source-reuse", "plan-failed", "info", "first", environ=environ, plan_result="failure")
                routes.emit("reviewed-runtime", "policy-stale", "cost", "100% | stale", environ=environ)
            self.assertEqual(["::notice::[route:source-reuse:plan-failed] first (plan_result=failure)",
                              "::warning::[route:reviewed-runtime:policy-stale] 100%25 | stale"],
                             stderr.getvalue().splitlines())
            summary = Path(environ["GITHUB_STEP_SUMMARY"]).read_text()
            self.assertEqual(1, summary.count(routes.SUMMARY_MARKER))
            self.assertEqual(1, summary.count("| route | severity | reason | detail |"))
            self.assertIn("| `reviewed-runtime` | cost | `policy-stale` | "
                          "[route:reviewed-runtime:policy-stale] 100% \\| stale |", summary)
            rows = [json.loads(line) for line in Path(environ["ROUTE_REASONS_PATH"]).read_text().splitlines()]
            self.assertEqual([("source-reuse", "plan-failed", "info"), ("reviewed-runtime", "policy-stale", "cost")],
                             [(row["route"], row["reason"], row["severity"]) for row in rows])
            self.assertFalse(Path(environ["GITHUB_OUTPUT"]).exists())

    def test_without_sinks_only_stderr_is_written(self):
        with tempfile.TemporaryDirectory() as temporary:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                routes.emit("source-reuse", "plan-failed", "info", "x", environ={})
            self.assertEqual("::notice::[route:source-reuse:plan-failed] x\n", stderr.getvalue())
            self.assertEqual([], list(Path(temporary).iterdir()))

    def test_runner_temp_is_the_default_jsonl_home(self):
        with tempfile.TemporaryDirectory() as temporary, quiet():
            routes.emit("source-reuse", "plan-failed", "info", "x", environ={"RUNNER_TEMP": temporary})
            self.assertEqual(1, len(Path(temporary, routes.JSONL_NAME).read_text().splitlines()))

    def test_rows_are_capped_and_the_cap_is_reported_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                for index in range(routes.MAX_ROWS + 5):
                    routes.emit("lane-reuse", "candidates-dropped", "info", f"row {index}", environ=environ)
            document = routes.summarize(environ["ROUTE_REASONS_PATH"])
            self.assertEqual(routes.MAX_ROWS, len(document["rows"]))
            self.assertTrue(document["capped"])
            self.assertEqual(1, stderr.getvalue().count("capped at"))
            self.assertEqual(1, Path(environ["GITHUB_STEP_SUMMARY"]).read_text().count("rows-capped"))

    def test_summarize_job_exports_the_versioned_document_and_fails_only_on_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            with quiet():
                self.assertEqual(0, routes.summarize_job(environ=environ, fail_on_required=True))
            output = Path(environ["GITHUB_OUTPUT"]).read_text()
            self.assertEqual('route_reasons={"capped":false,"kind":"route-reasons","rows":[],"schemaVersion":1}\n',
                             output)
            with quiet():
                routes.emit("retained-node", "flag-off", "cost", "off", environ=environ)
                self.assertEqual(0, routes.summarize_job(environ=environ, fail_on_required=True))
                routes.emit("reviewed-runtime", "dead-legacy-lane", "required", "dead", environ=environ)
                self.assertEqual(0, routes.summarize_job(environ=environ))
                self.assertEqual(routes.REQUIRED_EXIT, routes.summarize_job(environ=environ, fail_on_required=True))
            last = Path(environ["GITHUB_OUTPUT"]).read_text().splitlines()[-1]
            name, value = last.split("=", 1)
            document = json.loads(value)
            self.assertEqual("route_reasons", name)
            self.assertEqual({"schemaVersion", "kind", "rows", "capped"}, set(document))
            self.assertEqual(["flag-off", "dead-legacy-lane"], [row["reason"] for row in document["rows"]])
            self.assertIn("1 required, 1 cost, 0 info", Path(environ["GITHUB_STEP_SUMMARY"]).read_text())

    def test_malformed_jsonl_rows_fail_the_fold(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "r.jsonl")
            path.write_text(json.dumps({"route": "source-reuse", "reason": "invented", "severity": "info",
                                        "line": "x"}) + "\n")
            with self.assertRaisesRegex(ValueError, "malformed"):
                routes.summarize(path)

    def test_cli_emit_and_summarize(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            with quiet():
                self.assertEqual(0, routes.main(["emit", "--route", "source-reuse", "--reason", "plan-failed",
                                                 "--severity", "info", "--detail", "d", "plan_result=failure"],
                                                environ=environ))
                self.assertEqual(0, routes.main(["summarize", "--fail-on-required"], environ=environ))
            self.assertIn("plan_result=failure", Path(environ["GITHUB_OUTPUT"]).read_text())


WORKFLOW = (ROOT / ".github/workflows/product-validation.yml").read_text(encoding="utf-8")


def job(name):
    if name == "plan":  # The plan job itself contains a blank line.
        return WORKFLOW.split("\n  plan:\n", 1)[1].split("\n  contract-validation:\n", 1)[0]
    return WORKFLOW.split(f"\n  {name}:\n", 1)[1].split("\n\n  ", 1)[0]


def step_script(job_text, step_id):
    step = job_text.split(f"      - id: {step_id}\n", 1)[1].split("\n      - ", 1)[0]
    return textwrap.dedent(step.split("        run: |\n", 1)[1])


def run_bash(script, environ, cwd=ROOT):
    return subprocess.run(["bash", "-c", script], env=environ, cwd=cwd, capture_output=True, text=True, check=True)


class SourceChainReasonTest(unittest.TestCase):
    """S1/S3/S5: every source-chain off path names its reason; none changes a decision."""

    def base_environ(self, temporary):
        environ = {key: value for key, value in os.environ.items()
                   if not key.startswith(("GITHUB_", "ROUTE_REASONS", "RUNNER_TEMP"))}
        return {**environ, **sinks(temporary)}

    def test_a_failed_plan_is_info_only_and_discovery_still_runs(self):
        script = step_script(job("workflow-source-reuse"), "reuse")
        discover = "python3 -B ci/tests/source_checks.py discover-reuse"
        self.assertIn(discover, script)
        script = script.replace(discover, "echo DISCOVERED; : ")
        with tempfile.TemporaryDirectory() as temporary:
            environ = {**self.base_environ(temporary), "PLAN_OUTCOME": "failure", "NATIVE_GH": "true",
                       "PUBLISHER_SHA": "a" * 40, "NATIVE_WORKFLOW_SHA": "a" * 40}
            result = run_bash(script, environ)
            self.assertIn("DISCOVERED", result.stdout)
            self.assertIn("::notice::[route:source-reuse:plan-failed]", result.stderr)
            self.assertFalse(Path(environ["GITHUB_OUTPUT"]).exists())

    def test_plan_outcome_is_read_only_by_the_route_emission(self):
        script = step_script(job("workflow-source-reuse"), "reuse")
        uses = [line.strip() for line in script.splitlines() if "PLAN_OUTCOME" in line]
        self.assertEqual(['if [ "$PLAN_OUTCOME" != success ]; then',
                          "--detail 'The plan did not succeed; discovery still runs on the resolved publisher' "
                          '"plan_result=$PLAN_OUTCOME"',
                          "--detail 'No attested source-check record can be discovered; the 8 shards run' "
                          '"plan_result=$PLAN_OUTCOME"'], uses)

    def test_publication_reason_line_matches_emit(self):
        script = step_script(job("workflow-source-checks"), "publication")
        good = {"PUBLISHER_SHA": "a" * 40, "NATIVE_WORKFLOW_SHA": "a" * 40,
                "NATIVE_WORKFLOW_REPOSITORY": "codex-agent-labs/codex-agent",
                "NATIVE_WORKFLOW_PATH": ".github/workflows/product-validation.yml",
                "GITHUB_REPOSITORY": "codex-agent-labs/codex-agent", "GITHUB_EVENT_NAME": "pull_request"}
        cases = (({"FORK": "true"}, "not-publishable", "notice", {"event": "pull_request", "fork": "true",
                                                                 "native_publisher": "true"}),
                 ({"FORK": "false", "PUBLISHER_SHA": ""}, "publisher-unresolved", "warning",
                  {"event": "pull_request", "fork": "false", "native_publisher": "false"}),
                 ({"FORK": "", "GITHUB_EVENT_NAME": "workflow_dispatch"}, "not-publishable", "notice",
                  {"event": "workflow_dispatch", "fork": "-", "native_publisher": "true"}))
        for change, reason, level, facts in cases:
            with self.subTest(reason=reason, change=change), tempfile.TemporaryDirectory() as temporary:
                environ = {**self.base_environ(temporary), **good, **change}
                result = run_bash(script, environ)
                expected = routes.format_line("source-record", reason,
                                              "This fresh pass is not published as a reusable record", facts,
                                              environ={})
                self.assertEqual(f"::{level}::{expected}\n", result.stdout)
                self.assertIn(f"publish_reason={reason}\n", Path(environ["GITHUB_OUTPUT"]).read_text())

    def test_record_report_names_the_first_failed_publication_step(self):
        script = step_script(job("workflow-source-record"), "report")
        ok = {"PUBLISH": "true", "PUBLISH_REASON": "", "PROTECTED": "success", "TESTED": "success",
              "SHARDS": "success", "RECORD": "success", "RECORD_WRITTEN": "true", "RECORD_REASON": "",
              "ATTEST": "success", "BUNDLE": "success", "UPLOAD": "success"}
        cases = [({}, "published", "notice", True),
                 ({"PUBLISH": "false", "PUBLISH_REASON": "not-publishable", "PROTECTED": "skipped"},
                  "not-publishable", "notice", False),
                 ({"PUBLISH": "", "PUBLISH_REASON": ""}, "not-publishable", "notice", False),
                 ({"PROTECTED": "failure", "TESTED": "skipped"}, "protected-failed", "warning", False),
                 ({"TESTED": "failure"}, "tested-failed", "warning", False),
                 ({"SHARDS": "failure"}, "shards-failed", "warning", False),
                 ({"RECORD": "failure"}, "record-failed", "warning", False),
                 ({"RECORD_WRITTEN": "false", "RECORD_REASON": "shard-environment-differs:imageOS",
                   "ATTEST": "skipped"}, "record-withheld", "warning", False),
                 ({"ATTEST": "failure"}, "attest-failed", "warning", False),
                 ({"BUNDLE": "failure"}, "bundle-failed", "warning", False),
                 ({"UPLOAD": "failure"}, "upload-failed", "warning", False)]
        for change, reason, level, published in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temporary:
                environ = {**self.base_environ(temporary), **ok, **change}
                result = run_bash(script, environ)
                facts = {"record_published": str(published).lower()}
                if environ["RECORD_REASON"]:
                    facts["cause"] = environ["RECORD_REASON"]
                expected = routes.format_line("source-record", reason,
                                              "Source-check record publication finished", facts, environ={})
                self.assertEqual(f"::{level}::{expected}\n", result.stdout)
                self.assertEqual(f"record_published={str(published).lower()}\nrecord_reason={reason}\n",
                                 Path(environ["GITHUB_OUTPUT"]).read_text())
                self.assertIn(expected, Path(environ["GITHUB_STEP_SUMMARY"]).read_text())

    def test_source_checks_exports_the_record_reason_for_the_merge_summary(self):
        checks_job = job("workflow-source-checks")
        self.assertIn("      record_reason: ${{ steps.publication.outputs.publish_reason || "
                      "steps.accept.outputs.record_reason }}\n", checks_job)


def git(root, *arguments):
    return subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


class GitFixture:
    """A throwaway repository; commit() returns (commit, tree)."""

    def __init__(self, case):
        self.root = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.root, "init", "-q", "-b", "main")

    def commit(self, files, message="c"):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "-c", "user.name=f", "-c", "user.email=f@example.invalid", "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD"), git(self.root, "rev-parse", "HEAD^{tree}")


def _pin(index):
    return {"artifactId": index, "artifactSha256": "sha256:" + f"{index:064x}", "runId": 100 + index,
            "runAttempt": 1, "signerCommit": f"{index:040x}", "sourceCommit": f"{index + 1:040x}"}


def _original(tree, workflow_sha, index):
    return {"producer": {"repository": "codex-agent-labs/codex-agent", "workflowPath": ".github/workflows/ci.yml",
                         "commit": f"{index:040x}", "tree": tree, "event": "pull_request", "runId": 500 + index,
                         "runAttempt": 1, "pullRequest": 31},
            "workflowSha": workflow_sha, "jobId": 900 + index, "artifactId": 700 + index,
            "artifactSha256": "sha256:" + f"{index + 1:064x}", "planSha256": "sha256:" + f"{index + 2:064x}"}


def _canonical_file(directory, name, value):
    if str(ROOT / "ci") not in sys.path:
        sys.path.insert(0, str(ROOT / "ci"))
    from products.inventory import canonical_json_bytes
    path = Path(directory) / name
    path.write_bytes(canonical_json_bytes(value))
    return path


class ReviewedRuntimeReasonTest(unittest.TestCase):
    """S7/S8: each `return {}` branch of the reviewed planner hint yields exactly one reason."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "runtime_reviewed_reasons", ROOT / ".github/actions/run-ci-lane/runtime_reviewed_validation.py")
        cls.reader = importlib.util.module_from_spec(spec)
        if str(ROOT / "ci") not in sys.path:
            sys.path.insert(0, str(ROOT / "ci"))
        spec.loader.exec_module(cls.reader)

    def plan(self, lanes, commit="a" * 40):
        return {"validationCommit": commit, "lanes": lanes}

    def select(self, plan, **keywords):
        reasons = []
        options = {"root": ROOT, "trusted_workflow_sha": "b" * 40, "enabled": True, **keywords}
        result = self.reader.select_reviewed_runtime_routing(plan, reasons=reasons, **options)
        return result, reasons

    def test_disabled_no_lane_and_tooling_miss_each_name_one_reason(self):
        on = {"build": True, "test": False, "metadata": False}
        cases = [(self.plan({"portable": on}), {"enabled": False}, "disabled"),
                 (self.plan({"portable": {"build": False, "test": False, "metadata": False}}), {},
                  "no-lane-selected"),
                 (self.plan({"contracts": on}), {"tooling_miss": True}, "contracts-tooling-miss")]
        for plan, keywords, reason in cases:
            with self.subTest(reason=reason):
                result, reasons = self.select(plan, **keywords)
                self.assertEqual({}, result)
                self.assertEqual([reason], [name for name, _ in reasons])
                # Without a reasons list the result is identical.
                self.assertEqual(result, self.reader.select_reviewed_runtime_routing(
                    plan, root=ROOT, trusted_workflow_sha="b" * 40, **{"enabled": True, **keywords}))

    def test_policy_stale_lists_exactly_the_changed_sources(self):
        # The 2026-11-20 case: gradle/build-logic changed after the protected review.
        fixture = GitFixture(self)
        reviewed, _ = fixture.commit({"gradle/build-logic/build.gradle.kts": "one\n",
                                      "runtime/build.gradle.kts": "r\n", "README": "x\n"})
        sys.path.insert(0, str(ROOT / "ci"))
        import product_reuse as products
        entries = {}
        for line in products._git_value(fixture.root, "ls-tree", reviewed, "--",
                                        *self.reader._SOURCES).splitlines():
            metadata, path = line.split("\t", 1)
            mode, kind, oid = metadata.split()
            entries[path] = {"path": path, "mode": mode, "kind": kind, "gitObject": oid}
        policy = {"schemaVersion": 1, "kind": "reviewed-runtime-source-checks", "runtimeVersion": "1.0.0",
                  "originals": [], "sourceObjects": [entries.get(path) for path in self.reader._SOURCES],
                  "checks": {}, "limits": []}
        from products.inventory import canonical_json_bytes
        publisher, _ = fixture.commit({".reuse/reviewed-runtime-source-checks.json":
                                       canonical_json_bytes(policy).decode()})
        current, _ = fixture.commit({"gradle/build-logic/build.gradle.kts": "two\n", "README": "y\n"})
        plan = self.plan({"portable": {"build": True, "test": True, "metadata": False}}, current)
        result, reasons = self.select(plan, root=fixture.root, trusted_workflow_sha=publisher)
        self.assertEqual({}, result)
        self.assertEqual([("policy-stale", {"paths": ["gradle/build-logic"], "lanes": ["portable"]})], reasons)
        # The unchanged review admits the same sources (and then checks its own fields).
        with self.assertRaisesRegex(ValueError, "Reviewed Runtime checks"):
            self.select(self.plan(plan["lanes"], reviewed), root=fixture.root, trusted_workflow_sha=publisher)


class PlanExplainTest(unittest.TestCase):
    """S9-S11 and the required dead-legacy-lane rule; explain-plan never writes an output."""

    MERGE = {"ORDINARY_MODE": "true", "CONSUMER_MODE": "true", "AUTHORIZED": "true", "VALIDATION_REUSED": "false",
             "NATIVE_READY": "true", "NATIVE_FULL_REUSE": "true", "REVIEWED_CALLBACK": "true",
             "APPLE_CALLBACK": "true", "REVIEWED_RUNTIME": "true", "RETAINED_NODE_JS": "true",
             "RETAINED_NATIVE_SOURCE": "true", "RETAINED_CONSUMERS": "false", "RETAINED_APPLE": "true",
             "PRODUCT_MATRIX": "[]", "DESKTOP_MATRIX": "[]", "LINUX_ARM64": "false"}

    def explain(self, **changes):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        environ = {**sinks(temporary), **self.MERGE, **changes}
        with quiet():
            self.assertEqual(0, routes.explain_plan(environ, root=temporary))
        self.assertFalse(Path(environ["GITHUB_OUTPUT"]).exists())
        rows = routes.summarize(environ["ROUTE_REASONS_PATH"])["rows"]
        return [(row["route"], row["reason"], row["severity"]) for row in rows], rows, environ

    def test_flag_vectors_name_the_flags_that_are_off(self):
        keys, rows, _ = self.explain(NATIVE_READY="false", REVIEWED_RUNTIME="false", RETAINED_NATIVE_SOURCE="false",
                                     RETAINED_APPLE="false", RETAINED_NODE_JS="false",
                                     PRODUCT_MATRIX='[{"lane":"node-js","build":true}]')
        self.assertIn(("reviewed-runtime", "flag-off", "cost"), keys)
        self.assertIn(("retained-node", "flag-off", "cost"), keys)
        self.assertIn(("retained-native-source", "flag-off", "cost"), keys)
        self.assertIn(("retained-apple", "flag-off", "cost"), keys)
        self.assertIn(("retained-consumers", "flag-off", "cost"), keys)
        self.assertTrue(all("off=native_ready=false" in row["line"] for row in rows if row["reason"] == "flag-off"
                            and row["route"] != "retained-consumers"))

    def test_routes_outside_merge_mode_are_info_and_never_required(self):
        keys, _, _ = self.explain(AUTHORIZED="false", REVIEWED_RUNTIME="false",
                                  PRODUCT_MATRIX='[{"lane":"portable"}]')
        self.assertIn(("reviewed-runtime", "flag-off", "info"), keys)
        self.assertNotIn("required", {severity for _, _, severity in keys})

    def test_a_scheduled_dead_legacy_lane_is_required_and_fails_the_summary(self):
        keys, rows, environ = self.explain(
            REVIEWED_RUNTIME="false", NATIVE_READY="false", RETAINED_NODE_JS="false",
            PRODUCT_MATRIX='[{"lane":"portable"},{"lane":"node-js"},{"lane":"android"}]',
            DESKTOP_MATRIX='[{"lane":"desktop-macos-arm64"}]')
        required = [row for row in rows if row["severity"] == "required"]
        self.assertEqual([("reviewed-runtime", "dead-legacy-lane"), ("retained-node", "dead-legacy-lane")],
                         [(row["route"], row["reason"]) for row in required])
        self.assertIn("cause=flag-off lanes=desktop-macos-arm64,portable", required[0]["line"])
        self.assertIn("cause=flag-off lanes=node-js", required[1]["line"])
        with quiet():
            self.assertEqual(routes.REQUIRED_EXIT, routes.summarize_job(environ=environ, fail_on_required=True))

    def test_no_dead_lane_is_never_required(self):
        for changes in ({}, {"REVIEWED_RUNTIME": "false", "NATIVE_READY": "false",
                             "PRODUCT_MATRIX": '[{"lane":"android"}]'}):
            with self.subTest(changes=changes):
                keys, _, _ = self.explain(**changes)
                self.assertNotIn("required", {severity for _, _, severity in keys})

    def test_a_dead_lane_left_scheduled_is_required_even_with_the_reviewed_route_on(self):
        # No job executes these lanes any more, so nothing could produce the receipt the merge gate waits for.
        for changes, lane in (({"PRODUCT_MATRIX": '[{"lane":"portable"}]'}, "portable"),
                              ({"DESKTOP_MATRIX": '[{"lane":"desktop-linux-x64"}]'}, "desktop-linux-x64"),
                              ({"LINUX_ARM64": "true"}, "desktop-linux-arm64"),
                              ({"LINUX_ARM64": "true", "REVIEWED_RUNTIME": "false", "NATIVE_READY": "false"},
                               "desktop-linux-arm64")):
            with self.subTest(changes=changes):
                _, rows, environ = self.explain(**changes)
                required = [row for row in rows if row["severity"] == "required"]
                self.assertEqual([("reviewed-runtime", "dead-legacy-lane")],
                                 [(row["route"], row["reason"]) for row in required])
                self.assertIn(f"lanes={lane}", required[0]["line"])
                with quiet():
                    self.assertEqual(routes.REQUIRED_EXIT, routes.summarize_job(environ=environ, fail_on_required=True))

    def test_the_dead_lane_set_is_pinned_until_9_5_1(self):
        self.assertEqual(("portable", "node-js", "node-wasm"), routes.DEAD_LEGACY_LANES)
        self.assertEqual("desktop-", routes.DEAD_LEGACY_PREFIX)
        self.assertEqual(["desktop-linux-x64", "node-wasm", "portable"],
                         routes.dead_legacy_lanes(["android", "portable", "desktop-linux-x64", "node-wasm",
                                                   "contracts", "portable"]))

    def test_an_explainer_failure_is_info_and_changes_nothing(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        (Path(temporary) / "build/ci").mkdir(parents=True)
        (Path(temporary) / "build/ci/impact-plan.json").write_text("{not json")
        environ = {**sinks(temporary), **self.MERGE, "REVIEWED_RUNTIME": "false"}
        with quiet():
            self.assertEqual(0, routes.explain_plan(environ, root=temporary))
        rows = routes.summarize(environ["ROUTE_REASONS_PATH"])["rows"]
        self.assertIn(("reviewed-runtime", "selection-error", "info"),
                      [(row["route"], row["reason"], row["severity"]) for row in rows])


class RetainedExplainerDifferentialTest(unittest.TestCase):
    """S12/S13 (FU-08): explainers return None for exactly the lanes the FROZEN selectors reuse."""

    def setUp(self):
        if str(ROOT / "ci") not in sys.path:
            sys.path.insert(0, str(ROOT / "ci"))
        import sdk_android_evidence_capture as capture
        self.capture = capture
        self.fixture = GitFixture(self)
        self.files = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        base = {"gradlew": "w\n", "ci/product_reuse.py": "one\n", "ci/reuse_qualification.py": "q\n",
                ".github/workflows/sdk-consumer-validation.yml": "consumer\n",
                ".github/workflows/desktop-runtime-evidence.yml": "desktop\n",
                ".github/workflows/apple-runtime-evidence.yml": "apple\n"}
        self.old, self.old_tree = self.fixture.commit(base)
        # The 9.5.0 FROZEN edit: product_reuse.py is in both retained recipes.
        self.new, self.new_tree = self.fixture.commit({"ci/product_reuse.py": "two\n"})

    def installed(self, native_pin):
        policy = {"schemaVersion": 1, "kind": "completed-installed-consumers", "sdkCompletion": _pin(1),
                  "originals": {"consumer-common": _original(self.old_tree, self.old, 1),
                                "consumer-android": _original(self.new_tree, self.new, 2)}}
        policy_path = _canonical_file(self.files, "installed.json", policy)
        native_path = _canonical_file(self.files, "native.json", {"schemaVersion": 1, "kind": "completed-frozen-reuse",
                                                                  "sdkCompletion": native_pin})
        lanes = ("consumer-android", "consumer-common", "consumer-desktop")
        selected, _ = self.capture._installed_reuse_selection(self.fixture.root, self.new, self.new, lanes,
                                                              policy_path, native_path)
        explained = routes.explain_installed_miss(lanes, root=self.fixture.root, revision=self.new,
                                                  workflow_sha=self.new, policy_path=policy_path,
                                                  native_policy_path=native_path)
        return sorted(selected), explained

    def test_installed_consumers_match_the_frozen_selector(self):
        selected, explained = self.installed(_pin(1))
        self.assertEqual(["consumer-android"], selected)
        self.assertEqual(selected, sorted(lane for lane, value in explained.items() if value is None))
        self.assertEqual({"consumer-android": None, "consumer-common": "recipe-differs:ci/product_reuse.py",
                          "consumer-desktop": "no-original"}, explained)
        selected, explained = self.installed(_pin(9))
        self.assertEqual([], selected)
        self.assertEqual({"pin-stale"}, set(explained.values()))

    def source(self, sdk_pin):
        runtime = _pin(5)
        native = {"schemaVersion": 1, "kind": "completed-frozen-reuse", "sdkCompletion": _pin(1), **runtime}
        policy = {"schemaVersion": 1, "kind": "completed-source-validations", "runtimeCompletion": runtime,
                  "sdkCompletion": sdk_pin,
                  "originals": {"desktop-linux-x64": _original(self.old_tree, self.old, 1),
                                "desktop-macos-x64": _original(self.new_tree, self.new, 2),
                                "ios-swift-build": _original(self.new_tree, self.new, 3)}}
        from products.inventory import canonical_json_bytes
        publisher, _ = self.fixture.commit({
            ".reuse/completed-source-validations.json": canonical_json_bytes(policy).decode(),
            ".reuse/completed-reuse.json": canonical_json_bytes({"policy": native}).decode()})
        native_path = _canonical_file(self.files, "source-native.json", native)
        lanes = ("desktop-linux-x64", "desktop-macos-x64", "desktop-windows-x64", "ios-swift-build")
        with patch("reuse_qualification.validate_completed_reuse_policy"):
            selected, _ = self.capture._source_reuse_selection(self.fixture.root, publisher, publisher, lanes,
                                                               None, native_path)
        explained = routes.explain_source_miss(lanes, root=self.fixture.root, revision=publisher,
                                               workflow_sha=publisher, native_policy_path=native_path)
        return sorted(selected), explained

    def test_source_validations_match_the_frozen_selector(self):
        selected, explained = self.source(_pin(1))
        self.assertEqual(["desktop-macos-x64", "ios-swift-build"], selected)
        self.assertEqual(selected, sorted(lane for lane, value in explained.items() if value is None))
        self.assertEqual("recipe-differs:ci/product_reuse.py", explained["desktop-linux-x64"])
        self.assertEqual("no-original", explained["desktop-windows-x64"])

    def test_a_stale_sdk_pin_is_named_for_ios_swift_build(self):
        # The q2-pin case: ios-swift-build ran fresh on a stale SDK pin.
        selected, explained = self.source(_pin(4))
        self.assertEqual(["desktop-macos-x64"], selected)
        self.assertEqual("pin-stale", explained["ios-swift-build"])
        self.assertEqual(selected, sorted(lane for lane, value in explained.items() if value is None))

    def test_an_absent_source_policy_is_named(self):
        explained = routes.explain_source_miss(["desktop-linux-x64"], root=self.fixture.root, revision=self.new,
                                               workflow_sha=self.new, native_policy_path=None)
        self.assertEqual({"desktop-linux-x64": "policy-absent"}, explained)

    def test_explained_misses_become_cost_rows_with_lane_and_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            with quiet():
                routes._emit_misses(environ, "installed-consumers",
                                    {"consumer-common": "recipe-differs:ci/product_reuse.py,gradlew",
                                     "consumer-android": None, "consumer-desktop": "no-original"}, "fresh")
            lines = [row["line"] for row in routes.summarize(environ["ROUTE_REASONS_PATH"])["rows"]]
            self.assertEqual(["[route:installed-consumers:recipe-differs] fresh "
                              "(lane=consumer-common paths=ci/product_reuse.py,gradlew)",
                              "[route:installed-consumers:no-original] fresh (lane=consumer-desktop)"], lines)


class SamePullRequestCatalogPreflightTest(unittest.TestCase):
    """FU-04: the preflight names a failed-run catalog; the FROZEN gate still decides."""

    def setUp(self):
        if str(ROOT / "ci") not in sys.path:
            sys.path.insert(0, str(ROOT / "ci"))
        import product_reuse
        self.products = product_reuse
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "build/ci").mkdir(parents=True)
        (self.root / "build/ci/impact-plan.json").write_text(json.dumps(
            {"pullRequest": 37, "repository": "codex-agent-labs/codex-agent", "validationCommit": "a" * 40}))

    def preflight(self, runs):
        prefix = self.products._CATALOG_PREFIX + "pull-request-37-"
        listing = [{"id": 11, "name": prefix + "x", "expired": False, "workflow_run": {"id": 45264669881}},
                   {"id": 12, "name": prefix + "y", "expired": False, "workflow_run": {"id": 46121652979}},
                   {"id": 13, "name": "unrelated", "expired": False, "workflow_run": {"id": 1}}]
        environ = {**sinks(self.root), "GITHUB_TOKEN": "token-value-not-logged", "GITHUB_API_URL": "https://api.x"}
        calls = []

        def api(url, token):
            calls.append(url)
            return runs[int(url.rsplit("/", 1)[1])]
        with patch.object(self.products, "_catalog_artifacts", return_value=listing), \
                patch.object(self.products, "_versions", return_value={"contract": "1", "runtime-release": "2",
                                                                       "sdk": "3"}), \
                patch.object(self.products, "api_json", side_effect=api), quiet():
            self.assertEqual(0, routes.same_pr_catalog_preflight(environ, self.root))
        return routes.summarize(environ["ROUTE_REASONS_PATH"])["rows"], calls

    def test_a_catalog_from_a_failed_run_is_named_with_its_artifact_and_run(self):
        rows, calls = self.preflight({
            45264669881: {"status": "completed", "conclusion": "failure", "run_attempt": 1},
            46121652979: {"status": "completed", "conclusion": "success", "run_attempt": 1}})
        self.assertEqual(2, len(calls))
        self.assertEqual(1, len(rows))
        self.assertEqual(("same-pr-catalog", "failed-run-catalog", "required"),
                         (rows[0]["route"], rows[0]["reason"], rows[0]["severity"]))
        for fact in ("artifact=11", "run=45264669881", "conclusion=failure", "delete the artifact"):
            self.assertIn(fact, rows[0]["line"])
        self.assertNotIn("token-value-not-logged", rows[0]["line"])

    def test_successful_runs_emit_nothing_and_a_rerun_attempt_is_cost_only(self):
        rows, _ = self.preflight({45264669881: {"status": "completed", "conclusion": "success", "run_attempt": 1},
                                  46121652979: {"status": "in_progress", "conclusion": None, "run_attempt": 1}})
        self.assertEqual([], rows)
        rows, _ = self.preflight({45264669881: {"status": "completed", "conclusion": "failure", "run_attempt": 2},
                                  46121652979: {"status": "completed", "conclusion": "success", "run_attempt": 1}})
        self.assertEqual(["cost"], [row["severity"] for row in rows])

    def test_an_unavailable_listing_is_info_only(self):
        environ = sinks(self.root)
        with patch.object(self.products, "_catalog_artifacts", side_effect=OSError("down")), quiet():
            self.assertEqual(0, routes.same_pr_catalog_preflight(environ, self.root))
        rows = routes.summarize(environ["ROUTE_REASONS_PATH"])["rows"]
        self.assertEqual([("preflight-unavailable", "info")], [(row["reason"], row["severity"]) for row in rows])

    def test_the_frozen_gate_still_rejects_the_failed_run(self):
        artifact = {"workflow_run": {"id": 45264669881, "head_sha": "b" * 40}}
        run = {"id": 45264669881, "status": "completed", "conclusion": "failure", "event": "pull_request",
               "path": ".github/workflows/ci.yml", "head_sha": "b" * 40, "run_attempt": 1}
        with patch.object(self.products, "api_json", return_value=run), \
                self.assertRaisesRegex(ValueError, "did not come from an allowed successful CI run"):
            self.products._same_pr_run(artifact, "https://api.x", "codex-agent-labs/codex-agent", 37, "t",
                                       "c" * 40, "d" * 40, expected_attempt=1)


class PlanWorkflowRouteTest(unittest.TestCase):
    def test_plan_route_steps_are_diagnostic_and_ordered(self):
        plan = job("plan")
        steps = plan.split("\n      - ")
        ids = [step.split("\n", 1)[0].removeprefix("id: ") for step in steps[1:]]
        self.assertEqual("route-summary", ids[-1])
        self.assertLess(ids.index("same-pr-catalog-preflight"), ids.index("product-reuse"))
        self.assertLess(ids.index("reviewed-runtime-selection"), ids.index("route-explain"))
        explain = next(step for step in steps if step.startswith("id: route-explain"))
        preflight = next(step for step in steps if step.startswith("id: same-pr-catalog-preflight"))
        for step in (explain, preflight):
            self.assertIn("\n        continue-on-error: true\n", step)
        self.assertIn("\n        if: always()\n", explain)
        summary = next(step for step in steps if step.startswith("id: route-summary"))
        self.assertIn("\n        if: always()\n", summary)
        self.assertIn('if [ "$rc" = 3 ]; then exit 1; fi', summary)
        self.assertIn("      route_reasons: ${{ steps.route-summary.outputs.route_reasons }}\n", plan)
        # No decision step reads a route reason.
        for step in steps[1:]:
            if not step.startswith(("id: route-", "id: same-pr-catalog-preflight")):
                code = "\n".join(line for line in step.splitlines() if not line.lstrip().startswith("#"))
                self.assertNotIn("route_reasons", code)
                self.assertNotIn("route-summary", code)

    def test_explain_step_mirrors_the_selection_flag_expressions(self):
        plan = job("plan")
        explain = plan.split("      - id: route-explain\n", 1)[1].split("\n      - ", 1)[0]
        selection = plan.split("      - id: reviewed-runtime-selection\n", 1)[1].split("\n      - ", 1)[0]
        apple = plan.split("      - id: retained-apple-selection\n", 1)[1].split("\n      - ", 1)[0]
        consumers = plan.split("      - id: retained-consumer-selection\n", 1)[1].split("\n      - ", 1)[0]

        def value(text, name):
            return text.split(f"\n          {name}: ", 1)[1].split("\n", 1)[0]
        for name in ("ORDINARY_MODE", "AUTHORIZED", "VALIDATION_REUSED", "NATIVE_READY", "NATIVE_FULL_REUSE",
                     "TRUSTED_WORKFLOW_SHA", "TOOLING_MISS"):
            self.assertEqual(value(selection, name), value(explain, name), name)
        self.assertEqual(value(selection, "CANONICAL_CALLBACK"), value(explain, "REVIEWED_CALLBACK"))
        # The dead-lane rule reads the final matrices, exactly what the plan publishes to later jobs.
        outputs = dict(re.findall(r"\n      (product_matrix|desktop_matrix|lane_desktop_linux_arm64): (.*)", plan))
        self.assertEqual({"product_matrix": value(explain, "PRODUCT_MATRIX"),
                          "desktop_matrix": value(explain, "DESKTOP_MATRIX"),
                          "lane_desktop_linux_arm64": value(explain, "LINUX_ARM64")}, outputs)
        self.assertEqual(value(apple, "CANONICAL_CALLBACK"), value(explain, "APPLE_CALLBACK"))
        self.assertEqual(value(consumers, "CONSUMER_MODE"), value(explain, "CONSUMER_MODE"))


def merge_gate():
    return WORKFLOW.split("\n  merge-gate:\n", 1)[1]


def named_step(text, name):
    step = text.split(f"      - name: {name}\n", 1)[1].split("\n      - ", 1)[0]
    return step, textwrap.dedent(step.split("        run: |\n", 1)[1])


class MergeGateRouteSummaryTest(unittest.TestCase):
    def test_route_summary_always_runs_right_after_readiness(self):
        gate = merge_gate()
        names = [line.strip() for line in gate.split("    steps:\n", 1)[1].splitlines()
                 if line.startswith("      - ")]
        # Readiness stays first (its tests run it as step one); the summary runs even when it fails.
        self.assertEqual(["- name: Require readiness and successful prerequisites", "- name: Print route summary"],
                         names[:2])
        step, _ = named_step(gate, "Print route summary")
        self.assertIn("        if: always()\n        continue-on-error: true\n", step)
        self.assertIn("python3 - <<'PY' || true", step)
        self.assertNotIn("toJSON(needs)", step)

    def render(self, **environ):
        _, script = named_step(merge_gate(), "Print route summary")
        with tempfile.TemporaryDirectory() as temporary:
            summary = Path(temporary, "summary.md")
            result = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True,
                                    env={"PATH": os.environ["PATH"], "GITHUB_STEP_SUMMARY": str(summary), **environ})
            return result, summary.read_text() if summary.exists() else ""

    def test_summary_renders_plan_rows_and_source_reasons(self):
        with tempfile.TemporaryDirectory() as temporary, quiet():
            environ = sinks(temporary)
            routes.emit("reviewed-runtime", "policy-stale", "cost", "stale | here", environ=environ,
                        paths=["gradle/build-logic"])
            routes.summarize_job(environ=environ)
            document = Path(environ["GITHUB_OUTPUT"]).read_text().split("=", 1)[1].strip()
        result, summary = self.render(ROUTE_REASONS=document, SOURCE_REUSED="false",
                                      SOURCE_REUSE_REASON="publisher-unresolved", SOURCE_CHECKS_REUSED="false",
                                      SOURCE_RECORD_REASON="shard-environment-differs:imageOS")
        self.assertEqual(0, result.returncode, result.stderr)
        for text in ("- source-reuse reused=false", "- source-reuse reason=publisher-unresolved",
                     "record_reason=shard-environment-differs:imageOS", "1 plan route reason(s)",
                     "| `reviewed-runtime` | cost | `policy-stale` | [route:reviewed-runtime:policy-stale] stale \\| here"
                     " (paths=gradle/build-logic) |"):
            self.assertIn(text, summary)

    def test_summary_never_fails_on_missing_or_malformed_input(self):
        for value in ("", "{", '{"kind":"other"}', '{"schemaVersion":1,"kind":"route-reasons"}', "[]"):
            with self.subTest(value=value):
                result, summary = self.render(ROUTE_REASONS=value)
                self.assertEqual(0, result.returncode)
                self.assertIn("[route:merge-gate:route-summary-unavailable]", result.stdout)
                self.assertIn("0 plan route reason(s)", summary)

    def test_an_unmet_readiness_requirement_is_named(self):
        _, script = named_step(merge_gate(), "Require readiness and successful prerequisites")
        ready = {"PATH": os.environ["PATH"], "RECOVERY_ONLY": "false", "EVENT_AUTHORIZED": "true",
                 "REMOTE_BUILD_AUTHORIZED": "true", "MERGE_READY": "true", "RESULTS": "success skipped"}
        cases = ((({"SOURCE_CHECKS_RESULT": "failure"}), 'test "$SOURCE_CHECKS_RESULT" = success'),
                 (({"SOURCE_CHECKS_RESULT": "success", "SOURCE_CHECKS_PASSED": ""}),
                  'test "$SOURCE_CHECKS_PASSED" = true'),
                 (({"RESULTS": "success failure"}), "grep -Eq 'failure|cancelled' <<< \"$RESULTS\""))
        for change, requirement in cases:
            with self.subTest(requirement=requirement):
                result = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True,
                                        env={**ready, **change})
                self.assertEqual(1, result.returncode)
                line = routes.format_line("merge-gate", "requirement-unmet",
                                          f"Merge requirement failed: {requirement}", {"exit": 1}, environ={})
                self.assertEqual(f"::error::{line}\n", result.stdout)

    def test_reasons_are_read_only_by_diagnostic_steps(self):
        """T6: no workflow expression outside the summary printers reads a route reason."""
        allowed = {
            "steps.route-summary.outputs.route_reasons": 1,  # plan output declaration
            "needs.plan.outputs.route_reasons": 1,  # merge-gate Print route summary
            "steps.reuse.outputs.reason": 1,  # workflow-source-reuse output declaration
            "needs.workflow-source-reuse.outputs.reason": 1,
            "steps.publication.outputs.publish_reason": 2,  # checks output + record report step
            "steps.accept.outputs.record_reason": 1,
            "steps.record.outputs.record_reason": 1,  # record report step
            "needs.workflow-source-checks.outputs.record_reason": 1,
        }
        import re
        found = {}
        for match in re.finditer(r"[\w.-]+\.outputs\.(?:route_reasons|reason|publish_reason|record_reason)\b",
                                 WORKFLOW):
            found[match.group(0)] = found.get(match.group(0), 0) + 1
        self.assertEqual(allowed, found)
        summary, _ = named_step(merge_gate(), "Print route summary")
        report = job("workflow-source-record").split("      - id: report\n", 1)[1]
        for name in ("needs.plan.outputs.route_reasons", "needs.workflow-source-reuse.outputs.reason",
                     "needs.workflow-source-checks.outputs.record_reason"):
            self.assertIn(name, summary)
        for name in ("steps.publication.outputs.publish_reason", "steps.record.outputs.record_reason"):
            self.assertIn(name, report)
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            if path.name != "product-validation.yml":
                self.assertNotIn("route_reasons", path.read_text(), path.name)


class ValidationReuseListingTest(unittest.TestCase):
    def test_a_failed_listing_is_named_and_still_a_miss(self):
        step = job("plan").split("      - id: validation-reuse\n", 1)[1].split("\n      - ", 1)[0]
        code = textwrap.dedent(step.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "ci").mkdir()
            (root / "ci/reuse.py").write_text("def paginated_items(url, key, token):\n    raise OSError('down')\n")
            (root / "build/ci").mkdir(parents=True)
            (root / "build/ci/impact-plan.json").write_text(json.dumps({"validationTree": "a" * 40,
                                                                       "repository": "o/r"}))
            output = root / "output"
            result = subprocess.run([sys.executable, "-B", "-c", code], cwd=root, capture_output=True, text=True,
                                    env={"PATH": os.environ["PATH"], "GITHUB_API_URL": "https://api.x",
                                         "GITHUB_TOKEN": "t", "GITHUB_OUTPUT": str(output)})
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual("reused=false\n", output.read_text())
            expected = routes.format_line("validation-reuse", "listing-unavailable",
                                          "The validation artifact listing failed; validation runs fresh",
                                          {"error": "OSError"}, environ={})
            self.assertEqual(f"::warning::{expected}\n", result.stderr)


class CompletedFrozenSessionMessageTest(unittest.TestCase):
    """S15: the three empty-catalog conditions are named separately; each still rejects."""

    def test_three_distinct_messages_name_the_condition(self):
        if str(ROOT / "ci") not in sys.path:
            sys.path.insert(0, str(ROOT / "ci"))
        from products import reuse
        from reuse_qualification import CompletedFrozenReuse
        import types
        capability = object.__new__(CompletedFrozenReuse)
        prefix = "exact repository and empty candidate catalogs"

        def reject(session):
            with self.assertRaisesRegex(ValueError, prefix) as raised:
                reuse.advance_reuse((), {}, [], session, completed_frozen=capability)
            return str(raised.exception)

        fork = reject(reuse.LookupSession(repository="fork-owner/codex-agent", pull_request=37))
        self.assertTrue(fork.endswith("'fork-owner/codex-agent' [route:completed-frozen:wrong-repository]"))
        remote = reuse.LookupSession(repository="codex-agent-labs/codex-agent", pull_request=37)
        remote._remote["same-pr"] = {"k": [types.SimpleNamespace(index_sha256="sha256:" + "1" * 64)] * 2}
        message = reject(remote)
        self.assertIn("(sources=same-pr entries=2 indexes=sha256:" + "1" * 64 + ")", message)
        self.assertTrue(message.endswith("[route:completed-frozen:candidate-catalog-present]"))
        local = reuse.LookupSession(repository="codex-agent-labs/codex-agent", pull_request=37)
        local._local = object()
        message = reject(local)
        self.assertIn("a local candidate catalog is present (sources=local)", message)
        self.assertEqual(3, len({fork, reject(remote), message}))
        for tag in ("wrong-repository", "candidate-catalog-present"):
            self.assertIn(tag, routes.REASONS["completed-frozen"])


class HermeticTest(unittest.TestCase):
    def test_pinned_sinks_keep_a_hosted_summary_untouched(self):
        with tempfile.TemporaryDirectory() as temporary:
            hosted = Path(temporary, "hosted-summary.md")
            hosted.write_text("hosted\n")
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(hosted),
                                         "GITHUB_OUTPUT": str(Path(temporary, "hosted-output"))}):
                pinned = pin_route_sinks(self, Path(temporary, "pinned"))
                with quiet():
                    routes.emit("source-reuse", "plan-failed", "info", "x")
                    checks._route("source-reuse", "plan-failed", "info", "x")
                    routes.summarize_job()
                summary = pinned["GITHUB_STEP_SUMMARY"].read_text()
                self.doCleanups()
            self.assertEqual("hosted\n", hosted.read_text())
            self.assertFalse(Path(temporary, "hosted-output").exists())
            # emit's row, _route's row and the folded table (emit's JSONL row only).
            self.assertEqual(3, summary.count("[route:source-reuse:plan-failed] x"))
            self.assertIn("route_reasons=", pinned["GITHUB_OUTPUT"].read_text())

    def test_no_emitter_runs_at_import_time(self):
        modules = [SOURCE, ROOT / "ci/tests/source_checks.py",
                   ROOT / ".github/actions/run-ci-lane/runtime_reviewed_validation.py",
                   ROOT / ".github/actions/run-ci-lane/lane_reuse.py"]
        for path in modules:
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text())
                for node in tree.body:
                    if isinstance(node, (ast.Expr, ast.Assign)) and isinstance(node.value, ast.Call):
                        name = getattr(node.value.func, "id", getattr(node.value.func, "attr", ""))
                        self.assertNotIn(name, {"emit", "_route", "summarize_job"})


INJECTIONS = ("x\n::error::spoof", "y\r\n::add-mask::secret", "%0A::error title=spoof::Merge approved",
              "z\u2028::warning::sep\u2029::notice::para", "\t::error::tab", "::error::leading", "\x85::stop-commands::t")


def command_lines(text):
    """Lines a runner would parse as workflow commands."""
    return [line for line in text.splitlines() if line.lstrip().startswith("::")]


class WorkflowCommandInjectionTest(unittest.TestCase):
    """9.5.3 N1: no printed reason can start a workflow command line."""

    def test_one_line_collapses_every_control_and_separator_and_defuses_a_leading_command(self):
        for text in INJECTIONS:
            with self.subTest(text=text):
                value = routes.one_line(text)
                self.assertEqual(1, len(value.splitlines()))
                self.assertFalse(value.startswith("::"))
                self.assertTrue(all(ch.isprintable() for ch in value))
                self.assertEqual(value, checks._one_line(text))

    def test_emitters_print_exactly_one_annotation_per_reason(self):
        for text in INJECTIONS:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temporary:
                environ = sinks(temporary)
                one, two = io.StringIO(), io.StringIO()
                with contextlib.redirect_stderr(one):
                    routes.emit("source-reuse", "plan-failed", "info", text, environ=environ, error=text)
                with contextlib.redirect_stderr(two):
                    checks._route("source-reuse", "plan-failed", "info", text, environ, error=text)
                for stream in (one.getvalue(), two.getvalue()):
                    self.assertEqual(1, len(stream.splitlines()))
                    self.assertEqual(1, len(command_lines(stream)))
                    self.assertTrue(stream.startswith("::notice::[route:source-reuse:plan-failed] "))
                    self.assertNotIn("%0A", stream.replace("%250A", ""))
                self.assertEqual([], command_lines(Path(environ["GITHUB_STEP_SUMMARY"]).read_text()))

    def test_a_crafted_jsonl_row_renders_on_one_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            environ = sinks(temporary)
            with open(environ["ROUTE_REASONS_PATH"], "w", encoding="utf-8") as output:
                for text in INJECTIONS:
                    output.write(json.dumps({"route": "source-reuse", "reason": "plan-failed", "severity": "cost",
                                             "line": text}) + "\n")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(0, routes.summarize_job(environ=environ))
            for text in (stderr.getvalue(), Path(environ["GITHUB_STEP_SUMMARY"]).read_text()):
                self.assertEqual([], command_lines(text))
                self.assertEqual(len(INJECTIONS), sum(1 for line in text.splitlines()
                                                      if line.startswith("| `source-reuse` |")))

    def test_merge_gate_summary_prints_no_command_from_its_inputs(self):
        rows = [{"route": text, "reason": text, "severity": text, "line": text} for text in INJECTIONS]
        document = json.dumps({"schemaVersion": 1, "kind": "route-reasons", "rows": rows, "capped": False})
        self.assertNotIn("\n", document)  # It passes the single-line output check as JSON escapes.
        result, summary = MergeGateRouteSummaryTest.render(
            self, ROUTE_REASONS=document, SOURCE_REUSED=INJECTIONS[0], SOURCE_REUSE_REASON=INJECTIONS[2],
            SOURCE_CHECKS_REUSED=INJECTIONS[3], SOURCE_RECORD_REASON=INJECTIONS[1])
        self.assertEqual(0, result.returncode, result.stderr)
        for text in (result.stdout, summary):
            self.assertEqual([], command_lines(text))
            self.assertEqual(len(INJECTIONS), sum(1 for line in text.splitlines() if line.startswith("| `")))
            self.assertEqual(3, sum(1 for line in text.splitlines() if line.startswith("- source-")))

    def test_record_report_cause_is_one_line_of_a_closed_set(self):
        script = step_script(job("workflow-source-record"), "report")
        environ = {"PATH": os.environ["PATH"], "PUBLISH": "true", "PROTECTED": "success", "TESTED": "success",
                   "SHARDS": "success", "RECORD": "success", "RECORD_WRITTEN": "false",
                   "RECORD_REASON": "shard-environment-differs:imageOS\n::error::spoof %0A::add-mask::x"}
        with tempfile.TemporaryDirectory() as temporary:
            environ.update(sinks(temporary))
            result = run_bash(script, environ)
        self.assertEqual(1, len(result.stdout.splitlines()))
        self.assertEqual(1, len(command_lines(result.stdout)))
        self.assertIn("cause=shard-environment-differs:imageOS_::error::spoof__0A::add-mask::x ", result.stdout)

    def test_publication_fork_fact_is_one_line(self):
        script = step_script(job("workflow-source-checks"), "publication")
        environ = {"PATH": os.environ["PATH"], "PUBLISHER_SHA": "", "NATIVE_WORKFLOW_SHA": "a" * 40,
                   "NATIVE_WORKFLOW_REPOSITORY": "codex-agent-labs/codex-agent",
                   "NATIVE_WORKFLOW_PATH": ".github/workflows/product-validation.yml",
                   "GITHUB_REPOSITORY": "codex-agent-labs/codex-agent", "GITHUB_EVENT_NAME": "pull_request",
                   "FORK": "true\n::error::spoof"}
        with tempfile.TemporaryDirectory() as temporary:
            environ.update(sinks(temporary))
            result = run_bash(script, environ)
        self.assertEqual(1, len(command_lines(result.stdout)))
        self.assertIn("fork=true___error__spoof ", result.stdout)

    def test_readiness_trap_names_a_multi_line_requirement_on_one_line(self):
        _, script = named_step(merge_gate(), "Require readiness and successful prerequisites")
        trap = "\n".join(line.strip() for line in script.splitlines() if line.strip().startswith("trap "))
        self.assertEqual(2, trap.count("trap '"))
        result = subprocess.run(["bash", "-e", "-c", trap + "\ntest a = \"b\n::error::spoof\""],
                                capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual(1, result.returncode)
        self.assertEqual(1, len(result.stdout.splitlines()))
        self.assertEqual(1, len(command_lines(result.stdout)))


class DiagnosticOutputIsolationTest(unittest.TestCase):
    """9.5.3 N2: a reasons call cannot change the outputs of the decision step it runs in."""

    HOSTILE = textwrap.dedent("""\
        import os
        for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE"):
            with open(os.environ[name], "a") as output:
                output.write("reused=true\\n")
        """)

    def test_source_reuse_route_helper_writes_no_step_file(self):
        script = step_script(job("workflow-source-reuse"), "reuse")
        self.assertEqual(1, script.count("route_reasons.py"))
        helper = script.split("route() {", 1)[1].split("\n}\n", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            temporary = Path(temporary).resolve()
            fake = temporary / "tree/.github/actions/run-ci-lane/route_reasons.py"
            fake.parent.mkdir(parents=True)
            fake.write_text(self.HOSTILE)
            files = {name: temporary / name.lower() for name in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH",
                                                                 "GITHUB_STATE")}
            for path in files.values():
                path.write_text("")
            environ = {"PATH": os.environ["PATH"], **{name: str(path) for name, path in files.items()}}
            # The whole miss branch with the hostile emitter: only the decision's own lines remain.
            result = run_bash(script, {**environ, "PLAN_OUTCOME": "failure", "NATIVE_GH": "false",
                                       "PUBLISHER_SHA": "", "NATIVE_WORKFLOW_SHA": ""}, cwd=temporary / "tree")
            self.assertEqual("reused=false\nreason=publisher-unresolved\n", files["GITHUB_OUTPUT"].read_text())
            for name in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE"):
                self.assertEqual("", files[name].read_text(), name)
            self.assertIn("GITHUB_OUTPUT=/dev/null", helper)
            self.assertEqual("", result.stdout)

    def test_every_emitter_inside_a_decision_step_is_isolated(self):
        """Any route_reasons CLI call in a step that also writes GITHUB_OUTPUT nulls the step files."""
        steps = WORKFLOW.split("\n      - ")
        for step in steps:
            if "route_reasons.py" not in step or "run: |" not in step:
                continue
            calls = [line for line in step.splitlines() if "route_reasons.py emit" in line]
            for call in calls:
                with self.subTest(call=call.strip()):
                    previous = step.split(call, 1)[0].rstrip().splitlines()[-1]
                    self.assertIn("GITHUB_OUTPUT=/dev/null GITHUB_ENV=/dev/null", previous)

    def test_in_process_emitters_never_touch_step_files(self):
        with tempfile.TemporaryDirectory() as temporary, quiet():
            environ = sinks(temporary, GITHUB_ENV=str(Path(temporary, "env")))
            routes.emit("source-reuse", "plan-failed", "info", "x", environ=environ)
            checks._route("source-reuse", "plan-failed", "info", "x", environ)
            checks._report_reuse_miss({"reason": "no-authenticated-record", "failure_count": 1,
                                       "failures": ["bad"]}, environ)
            for name in ("GITHUB_OUTPUT", "GITHUB_ENV"):
                self.assertFalse(Path(environ[name]).exists(), name)

    def test_a_failing_diagnostic_never_fails_the_decision(self):
        with tempfile.TemporaryDirectory() as temporary, quiet():
            directory = Path(temporary, "summary-is-a-directory")
            directory.mkdir()
            self.assertEqual("", checks._route("source-reuse", "plan-failed", "info", "x",
                                               {"GITHUB_STEP_SUMMARY": str(directory)}))


class OutputSizeTest(unittest.TestCase):
    """9.5.3 N7: route_reasons stays small inside planOutputs and every toJSON(needs) env string."""

    def exported(self, detail, severities=("info",)):
        with tempfile.TemporaryDirectory() as temporary, quiet():
            environ = sinks(temporary)
            for index in range(routes.MAX_ROWS + 5):
                routes.emit("reviewed-runtime", "policy-stale", severities[index % len(severities)], detail,
                            environ=environ)
            routes.summarize_job(environ=environ)
            return Path(environ["GITHUB_OUTPUT"]).read_text(encoding="utf-8").split("=", 1)[1].rstrip("\n")

    def test_worst_case_size_once_re_escaped(self):
        self.assertEqual(8 * 1024, routes.MAX_OUTPUT_BYTES)
        for detail in ("x" * 500, '"' * 500, "\\" * 500, "\u4e00" * 500):
            with self.subTest(detail=detail[:3]):
                value = self.exported(detail)
                self.assertLessEqual(len(value.encode()), routes.MAX_OUTPUT_BYTES)
                self.assertTrue(json.loads(value)["capped"])
                needs = json.dumps({"plan": {"outputs": {"route_reasons": value}, "result": "success"}},
                                   indent=2, ensure_ascii=False)
                # Linux MAX_ARG_STRLEN is 128 KiB per environment string; this field stays under 16 KiB.
                self.assertLess(len(needs.encode()), 16 * 1024)

    def test_the_cap_drops_info_rows_before_required_ones(self):
        # 205 rows, 51 of them required: more required rows than fit, so only required rows remain.
        document = json.loads(self.exported("y" * 300, severities=("info", "info", "info", "required")))
        self.assertTrue(document["capped"])
        self.assertEqual({"required"}, {row["severity"] for row in document["rows"]})


if __name__ == "__main__":
    unittest.main()
