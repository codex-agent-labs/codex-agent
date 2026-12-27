"""Phase 9.5.2: the ordinary-mode canary catches a broken ordinary-only gate."""
from __future__ import annotations

import datetime as dt
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ordinary_canary as canary  # noqa: E402

CI = canary.WORKFLOWS / "ci.yml"
PRODUCT = canary.WORKFLOWS / "product-validation.yml"


def _texts(**overrides: str) -> dict[str, str]:
    texts = {name: (canary.WORKFLOWS / name).read_text(encoding="utf-8") for name in canary.ORDINARY_SKIPPED}
    texts.update({name.replace("_", "-") + ".yml": text for name, text in overrides.items()})
    return texts


def _job_if(text: str, job: str) -> tuple[int, int]:
    """Span of the first line after `if: >-` (or the `if:` value) of a job."""
    start = text.index(f"\n  {job}:\n")
    match = re.compile(r"\n    if: (>-\n      )?").search(text, start)
    return match.end(), match.end()


class OrdinaryReachabilityTest(unittest.TestCase):
    def test_ordinary_mode_skips_exactly_the_reviewed_mode_only_jobs(self) -> None:
        self.assertEqual([], canary.reachability_failures(_texts()))

    def test_a_deliberately_broken_ordinary_only_gate_is_caught(self) -> None:
        # The 9.5.2 acceptance mutation: an ordinary-mode-only regression on a merge-required job.
        text = PRODUCT.read_text(encoding="utf-8")
        for job in ("android", "sdk-parity", "merge-gate"):
            with self.subTest(job=job):
                at, _ = _job_if(text, job)
                broken = text[:at] + "inputs.toolingOnly && " + text[at:]
                failures = canary.reachability_failures(_texts(product_validation=broken))
                self.assertTrue(any(f"product-validation.yml pull_request: {job} is skipped" in line
                                    for line in failures), failures)

    def test_an_inherited_skip_behind_a_mode_only_ancestor_is_caught(self) -> None:
        lines = PRODUCT.read_text(encoding="utf-8").split("\n")
        start = lines.index("  android:")
        at = lines.index("    if: >-", start)
        # No status function, so GitHub's implicit success() covers the mode-only ancestor.
        lines[at:at + 2] = ["    if: needs.plan.outputs.event_authorized == 'true'"]
        needs = lines.index("    needs: [workflow-lint, plan]", start)
        lines[needs] = "    needs: [recovery-controls, workflow-lint, plan]"
        failures = canary.reachability_failures(_texts(product_validation="\n".join(lines)))
        self.assertIn("product-validation.yml pull_request: android is skipped in ordinary mode (inherited)", failures)

    def test_a_reviewed_mode_only_job_that_starts_running_needs_review(self) -> None:
        text = CI.read_text(encoding="utf-8")
        fixed = text.replace("  ordinary-canary:\n    # Read-only: static ordinary-mode reachability and retained-input expiry "
                             "(ci/tests/ordinary_canary.py).\n    if: github.event_name == 'schedule'",
                             "  ordinary-canary:\n    if: always()", 1)
        self.assertNotEqual(text, fixed)
        self.assertIn("ci.yml pull_request: reviewed mode-only job ordinary-canary is no longer skipped; review the list",
                      canary.reachability_failures(_texts(ci=fixed)))


class ScheduledCanaryWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = CI.read_text(encoding="utf-8")

    def test_the_canary_runs_daily_and_only_on_schedule(self) -> None:
        self.assertIn("  schedule:\n    # Phase 9.5.2 ordinary-mode canary on the default branch; a failure notifies "
                      "the workflow owner.\n    - cron: '23 5 * * *'\n", self.text)
        self.assertIn("  ordinary-canary:\n    # Read-only: static ordinary-mode reachability and retained-input expiry "
                      "(ci/tests/ordinary_canary.py).\n    if: github.event_name == 'schedule'\n"
                      "    permissions:\n      actions: read\n      contents: read\n", self.text)
        job = self.text[self.text.index("  ordinary-canary:\n"):self.text.index("  product-validation:\n")]
        self.assertNotIn("secrets", job)
        self.assertNotIn("write", job)
        self.assertIn("persist-credentials: false", job)
        self.assertIn("run: python3 ci/tests/ordinary_canary.py", job)

    def test_product_validation_never_runs_on_schedule(self) -> None:
        self.assertIn("  product-validation:\n    if: github.event_name != 'schedule' && (github.event_name != "
                      "'workflow_dispatch' || inputs.purpose == 'validation')\n", self.text)

    def test_merge_gate_requires_the_canary_alone_on_schedule_and_never_otherwise(self) -> None:
        self.assertIn("needs: [product-validation, ordinary-canary, ", self.text)
        gate = self.text[self.text.index("  merge-gate:\n"):]
        schedule = gate[gate.index('if [ "$EVENT" = schedule ]; then'):gate.index("exit 0\n          fi\n")]
        self.assertIn('test "$ORDINARY_CANARY_RESULT" = success', schedule)
        for name in ("PRODUCT_VALIDATION", "DIAGNOSTICS", "SDK_CUSTODY", "TOOLCHAIN_CAPTURE", "RUNTIME_RECORD",
                     "CONTRACT_RECORD", "SDK_AUTHORITY", "SDK_RECORD", "SDK_MAVEN", "SDK_RUNTIME_TRUST",
                     "RUNTIME_LIBRARY"):
            self.assertIn(f'"${name}_RESULT"', schedule)
        self.assertIn('exit 0\n          fi\n          test "$ORDINARY_CANARY_RESULT" = skipped\n', gate)


class ExpiryTest(unittest.TestCase):
    NOW = dt.datetime(2026, 11, 29, tzinfo=dt.timezone.utc)

    def _fetch(self, records):
        return lambda artifact: records.get(artifact)

    def test_missing_expired_soon_and_unreadable_fail_while_later_ones_warn(self) -> None:
        records = {
            1: {"name": "ok", "expired": False, "expires_at": "2027-03-01T00:00:00Z"},
            2: {"name": "soon", "expired": False, "expires_at": "2026-12-10T00:00:00Z"},
            3: {"name": "later", "expired": False, "expires_at": "2027-01-05T00:00:00Z"},
            4: {"name": "gone", "expired": True, "expires_at": "2026-11-01T00:00:00Z"},
            6: {"name": "odd", "expired": False, "expires_at": "tomorrow"},
        }
        failures, warnings = canary.expiry_findings((1, 2, 3, 4, 5, 6), self._fetch(records), self.NOW)
        self.assertEqual([
            "artifact 2 (soon) expires 2026-12-10T00:00:00Z (11.0 days)",
            "artifact 4 (gone) has expired",
            "artifact 5 is missing",
            "artifact 6 has an unreadable expiry",
        ], failures)
        self.assertEqual(["artifact 3 (later) expires 2027-01-05T00:00:00Z (37.0 days)"], warnings)

    def test_artifact_names_cannot_inject_workflow_commands(self) -> None:
        records = {7: {"name": "x\n::error::forged%0A", "expired": True}}
        failures, _ = canary.expiry_findings((7,), self._fetch(records), self.NOW)
        self.assertEqual(["artifact 7 (x???error??forged?0A) has expired"], failures)

    def test_pinned_ids_come_from_policy_sources_and_skip_tests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "ci/tests").mkdir(parents=True)
            (root / ".github/workflows").mkdir(parents=True)
            (root / "ci/policy.py").write_text('PIN = {"artifactId": 12433452038}\n', encoding="utf-8")
            (root / ".github/workflows/x.yml").write_text("ARTIFACT_ID: '11271945915'\n", encoding="utf-8")
            (root / "ci/tests/fixture.py").write_text('{"artifactId": 19999999999}\n', encoding="utf-8")
            self.assertEqual({12433452038: ["ci/policy.py:1"], 11271945915: [".github/workflows/x.yml:1"]},
                             canary.pinned_artifact_ids(root))

    def test_apple_history_is_content_bound_and_separate_from_expiring_downloads(self):
        from ci import sdk_apple_upload_locator as apple
        ids = {12036959536, 12550528177, 13212931745}
        self.assertEqual(ids, set(apple.APPLE_HISTORY))
        self.assertTrue(ids.isdisjoint(canary.pinned_artifact_ids()))
        self.assertTrue({14717662879, 14872631531} <= canary.pinned_artifact_ids().keys())
        self.assertEqual(12, len(apple.apple_history_files()))
        for digest, limit in apple.apple_history_files().items():
            with self.assertRaises(ValueError):
                apple.require_history_bytes(digest, b"")
            with self.assertRaises(ValueError):
                apple.require_history_bytes(digest, b"x" * min(limit, 1024))
        with self.assertRaises(ValueError):
            apple.require_history_bytes("sha256:" + "0" * 64, b"x")

    def test_no_fixed_watch_on_a_re_produced_record(self) -> None:
        # Source-check records are re-produced per campaign; a fixed ID would go stale and alarm falsely.
        self.assertEqual((), canary.WATCHED_ARTIFACTS)

    def test_the_repository_pins_include_the_aggregate_handoff_original(self) -> None:
        pins = canary.pinned_artifact_ids()
        # The cold caller no longer selects the S95 aggregate. The read-only
        # proof workflow still uses it and therefore still requires expiry checks.
        self.assertTrue(any(path.startswith(".github/workflows/portable-reuse-proof.yml:")
                            for path in pins[16853500809]))
        self.assertFalse(any(path.startswith(".github/workflows/ci.yml:") for path in pins[16853500809]))
        self.assertTrue(pins.keys().isdisjoint({12020869488, 12433452038, 12521408629}))


if __name__ == "__main__":
    unittest.main()
