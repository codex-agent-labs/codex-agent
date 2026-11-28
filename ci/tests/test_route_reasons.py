"""Loud routes (9.5.3): one structured, diagnostic-only reason per route that does not apply."""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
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
        for call in calls:
            route, reason, severity = (argument.value for argument in call.args[:3])
            self.assertIn(reason, routes.REASONS[route])
            self.assertIn(severity, routes.SEVERITIES)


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
