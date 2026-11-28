"""Loud routes (9.5.3): one structured, diagnostic-only reason per route that does not apply."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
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
        self.assertIn("abc", routes.redact("abc", environ))  # Short values are never masked.

    def test_source_checks_route_is_byte_identical_to_emit(self):
        environ = {"GITHUB_TOKEN": "s3cr3t-value-123"}
        cases = [("source-record", "shard-environment-differs", "cost", "Shards differ | here",
                  {"keys": "imageOS,python"}),
                 ("source-reuse", "no-authenticated-record", "cost", "see https://x.invalid/a?b=c s3cr3t-value-123",
                  {"failure_count": "3"}),
                 ("source-reuse", "discovery-unavailable", "info", "x" * 500, {})]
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
                self.assertEqual(1, routes.summarize_job(environ=environ, fail_on_required=True))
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


if __name__ == "__main__":
    unittest.main()
