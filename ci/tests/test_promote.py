from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch


CI_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CI_ROOT))
sys.path.insert(0, str(CI_ROOT / "tests"))

from impact import LANES, _legacy_lane_states  # noqa: E402
from product_legacy import RETIRED_LANES  # noqa: E402
from promote import (  # noqa: E402
    PROMOTED_LANES,
    M11_VALIDATION_FILES,
    PROMOTED_VALIDATION_FILES,
    already_promoted,
    create_promotion_receipt,
    discover,
    predecessor_promotion_sources,
    selected_validation_run,
    validate_lane,
    validate_native_wrapper_packages,
    validate_plan,
    validate_promotion_plan,
    validate_source_artifacts,
    verified_retained_promotion,
    wait_for_predecessor_promotion,
)
from receipt import INPUT_NAMES, aggregate, create_receipt, required_lanes, safe_extract  # noqa: E402
import producer_scope as scope  # noqa: E402
import test_merge_group_retained_reuse as retained  # noqa: E402
from ci.tests.upload_retry_shape import collapse


REPOSITORY = "codex-agent-labs/codex-agent"
API_URL = "https://api.github.invalid"


class PromotionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.git("init", "-q")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "user.name", "CI Fixture")
        (self.root / "product.txt").write_text("validated\n", encoding="utf-8")
        self.git("add", "product.txt")
        self.git("commit", "-qm", "merge-group")
        self.validated_commit = self.git("rev-parse", "HEAD")
        self.final_tree = self.git("rev-parse", "HEAD^{tree}")
        self.git("commit", "--allow-empty", "-qm", "main rewrite")
        self.final_commit = self.git("rev-parse", "HEAD")
        self.assertNotEqual(self.validated_commit, self.final_commit)
        self.assertEqual(self.final_tree, self.git("rev-parse", "HEAD^{tree}"))

        self.plan_root = self.root / "source-plan"
        self.plan_path = self.plan_root / "impact-plan.json"
        lanes, full, unknown = _legacy_lane_states(
            CI_ROOT.parent,
            ["product.txt"],
            force_full=False,
            remote_authorized=True,
            remote_reason="merge-group",
        )
        self.plan = {
            "schemaVersion": 1,
            "event": "merge_group",
            "repository": REPOSITORY,
            "pullRequest": 7,
            "baseCommit": self.validated_commit,
            "headCommit": self.validated_commit,
            "validationCommit": self.validated_commit,
            "validationTree": self.final_tree,
            "mergeReady": True,
            "remoteBuildAuthorized": True,
            "remoteBuildAuthorizationReason": "merge-group",
            "androidEvidenceRequired": False,
            "fullRequested": False,
            "full": full,
            "unknownPaths": unknown,
            "changedPaths": ["product.txt"],
            "lanes": lanes,
        }
        self.write_json(self.plan_path, self.plan)
        for lane in LANES:
            for filename in INPUT_NAMES.values():
                path = self.plan_root / "inventories" / lane / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{lane}:{filename}\n", encoding="utf-8")

        self.lanes_root = self.root / "lanes"
        for lane in required_lanes(self.plan):
            lane_root = self.lanes_root / lane
            actions = ",".join(
                action for action in ("build", "metadata", "test")
                if self.plan["lanes"][lane][action]
            )
            create_receipt(Namespace(
                plan=self.plan_path,
                lane=lane,
                output=lane_root,
                workflow_path=".github/workflows/ci.yml",
                artifact_name=f"codex-agent-ci-{lane}-{self.final_tree}",
                run_id=41,
                run_attempt=2,
                runner=["os=Linux", "arch=X64"],
                toolchain=["java=25", f"validationActions={actions}"],
                artifact=[],
                evidence=[],
            ))
        self.lane_root = self.lanes_root / "android"
        self.aggregate_path = self.root / "validation-receipt.json"
        aggregate(Namespace(
            plan=self.plan_path,
            receipts=self.lanes_root,
            output=self.aggregate_path,
        ))
        self.plan_zip = self.zip_tree(self.plan_root, self.root / "plan.zip")
        self.aggregate_zip = self.root / "aggregate.zip"
        self.m11_root = self.root / "m11"
        self.m11_root.mkdir()
        for name in M11_VALIDATION_FILES:
            self.write_json(self.m11_root / name, {"artifact": name})
        self.native_wrapper_root = self.root / "native-wrapper-release"
        for language in ("python", "csharp", "rust", "cpp", "dart"):
            (self.native_wrapper_root / "packages" / language).mkdir(parents=True, exist_ok=True)
            package = self.native_wrapper_root / "packages" / language / f"{language}.package"
            package.write_text(language, encoding="utf-8")
            toolchain = (
                self.native_wrapper_root / "packages" / language /
                f"codex-agent-{language}-package-toolchain.tsv"
            )
            toolchain.write_text("tool\tversion\ntest\t1\n", encoding="utf-8")
            self.write_json(self.m11_root / f"{language}-parity.json", {
                "schema": 4,
                "result": "passed",
                "phase": "M11",
                "language": language,
                "artifacts": [
                    {
                        "id": f"{language}-package/{path.name}",
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                    for path in sorted((package, toolchain))
                ],
            })
        self.rebuild_aggregate_zip(M11_VALIDATION_FILES)
        self.write_json(self.native_wrapper_root / "evidence/evidence.json", {"result": "passed"})
        self.write_json(self.native_wrapper_root / "sdks/sdks.json", {"targets": 5})
        self.native_wrapper_zip = self.zip_tree(
            self.native_wrapper_root,
            self.root / "native-wrapper-packages.zip",
        )
        self.lane_zip = self.zip_tree(self.lane_root, self.root / "lane.zip")
        self.run = {
            "id": 71,
            "run_attempt": 3,
            "event": "merge_group",
            "conclusion": "success",
            "path": ".github/workflows/ci.yml",
            "head_sha": self.validated_commit,
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @staticmethod
    def write_json(path: Path, value: dict[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    @staticmethod
    def zip_tree(root: Path, destination: Path) -> Path:
        with zipfile.ZipFile(destination, "w") as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(root))
        return destination

    def rebuild_aggregate_zip(self, m11_names: set[str]) -> None:
        with zipfile.ZipFile(self.aggregate_zip, "w") as archive:
            archive.write(self.plan_path, "impact-plan.json")
            archive.write(self.aggregate_path, "validation-receipt.json")
            for name in sorted(m11_names):
                archive.write(self.m11_root / name, name)

    def aggregate_fixture(self, destination: Path, m11_names: set[str]) -> Path:
        destination.mkdir()
        shutil.copyfile(self.plan_path, destination / "impact-plan.json")
        shutil.copyfile(self.aggregate_path, destination / "validation-receipt.json")
        for name in m11_names:
            shutil.copyfile(self.m11_root / name, destination / name)
        return destination

    @staticmethod
    def digest(path: Path) -> str:
        return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"

    def source_artifacts(self) -> dict[str, dict[str, object]]:
        result = {
            f"codex-agent-ci-plan-{self.final_tree}": {
                "id": 1,
                "name": f"codex-agent-ci-plan-{self.final_tree}",
                "archive_download_url": "https://example.invalid/plan.zip",
                "digest": self.digest(self.plan_zip),
            },
            f"codex-agent-ci-validation-{self.final_tree}": {
                "id": 2,
                "name": f"codex-agent-ci-validation-{self.final_tree}",
                "archive_download_url": "https://example.invalid/aggregate.zip",
                "digest": self.digest(self.aggregate_zip),
            },
            f"codex-agent-native-wrapper-packages-{self.final_tree}": {
                "id": 3,
                "name": f"codex-agent-native-wrapper-packages-{self.final_tree}",
                "archive_download_url": "https://example.invalid/native-wrapper-packages.zip",
                "digest": self.digest(self.native_wrapper_zip),
            },
        }
        result.update({
            f"codex-agent-ci-{lane}-{self.final_tree}": {
                "id": index + 3,
                "name": f"codex-agent-ci-{lane}-{self.final_tree}",
                "archive_download_url": "https://example.invalid/lane.zip",
                "digest": self.digest(self.lane_zip),
            }
            for index, lane in enumerate(LANES)
        })
        return result

    def download(self, url: str, _token: str) -> bytes:
        values = {
            "https://example.invalid/plan.zip": self.plan_zip.read_bytes(),
            "https://example.invalid/aggregate.zip": self.aggregate_zip.read_bytes(),
            "https://example.invalid/lane.zip": self.lane_zip.read_bytes(),
            "https://example.invalid/native-wrapper-packages.zip": self.native_wrapper_zip.read_bytes(),
        }
        return values[url]

    def discover(self, output: Path) -> dict[str, object]:
        def runs(_api: str, _repository: str, workflow: str, _event: str, _token: str):
            return [] if workflow == "promote.yml" else [self.run]

        with (
            patch("promote.workflow_runs", side_effect=runs),
            patch("promote.api_json", return_value={"tree": {"sha": self.final_tree}}),
            patch("promote.artifacts_for_run", return_value=self.source_artifacts()),
            patch("reuse.api_request", side_effect=self.download),
        ):
            return discover(Namespace(
                token="token",
                repo=self.root,
                final_commit=self.final_commit,
                api_url=API_URL,
                repository=REPOSITORY,
                output=output,
                github_output=None,
            ))

    def test_equal_tree_promotes_without_rebuilding_and_validates_lane(self) -> None:
        output = self.root / "promotion"
        result = self.discover(output)
        self.assertFalse(result["already_promoted"])
        self.assertEqual(71, result["validation_run_id"])
        matrix = json.loads(result["matrix"])
        # 9.5.1: retired Runtime lanes are never promoted.
        self.assertEqual(list(PROMOTED_LANES), [item["lane"] for item in matrix["include"]])
        promotion = json.loads((output / "promotion-plan.json").read_text())
        self.assertTrue(RETIRED_LANES.isdisjoint(promotion["lanes"]))
        with self.assertRaisesRegex(ValueError, "complete lane set"):
            validate_promotion_plan({**promotion, "lanes": {**promotion["lanes"], "portable": promotion["lanes"]["android"]}})

        downloaded = self.root / "downloaded-lane"
        safe_extract(self.lane_zip, downloaded)
        receipt = validate_lane(Namespace(
            promotion_plan=output / "promotion-plan.json",
            plan=output / "plan/impact-plan.json",
            aggregate=output / "source/validation-receipt.json",
            root=downloaded,
            lane="android",
        ))
        self.assertEqual(41, receipt["runId"])

        promotion_receipt = create_promotion_receipt(Namespace(
            promotion_plan=output / "promotion-plan.json",
            output=output / "source/promotion-receipt.json",
            run_id=81,
            run_attempt=4,
        ))
        self.assertEqual(self.final_commit, promotion_receipt["finalCommit"])
        self.assertEqual(self.final_tree, promotion_receipt["validatedTree"])
        self.assertEqual(71, promotion_receipt["validationRunId"])
        self.assertEqual(41, promotion_receipt["lanes"]["android"]["sourceRunId"])

    def test_source_validation_accepts_only_exact_base_or_complete_m11_root_sets(self) -> None:
        plan_root = self.root / "validated-plan"
        shutil.copytree(self.plan_root, plan_root)
        for label, names in (("base", set()), ("m11", M11_VALIDATION_FILES)):
            with self.subTest(label=label):
                result = validate_source_artifacts(
                    plan_root,
                    self.aggregate_fixture(self.root / f"aggregate-{label}", names),
                    REPOSITORY,
                    self.validated_commit,
                    self.final_tree,
                )
                self.assertEqual(names, set(result[-1]))

    def test_promotion_rejects_nonexact_or_unauthorized_remote_build_plans(self) -> None:
        original = dict(self.plan)
        mutations = {
            "unauthorized": {
                "remoteBuildAuthorized": False,
                "remoteBuildAuthorizationReason": "merge-group-event-required",
            },
            "wrong-type": {"remoteBuildAuthorized": "true"},
            "wrong-reason": {"remoteBuildAuthorizationReason": "pull-request-final"},
            "missing-reason": {"remoteBuildAuthorizationReason": None},
        }
        for label, changes in mutations.items():
            with self.subTest(label=label):
                self.plan = original | changes
                if changes.get("remoteBuildAuthorizationReason") is None:
                    self.plan.pop("remoteBuildAuthorizationReason")
                self.write_json(self.plan_path, self.plan)
                with self.assertRaises(ValueError):
                    validate_plan(
                        self.plan_path,
                        REPOSITORY,
                        self.validated_commit,
                        self.final_tree,
                    )
        self.plan = original
        self.write_json(self.plan_path, self.plan)

    def test_source_validation_rejects_partial_extra_nested_and_symlink_sets(self) -> None:
        plan_root = self.root / "strict-plan"
        shutil.copytree(self.plan_root, plan_root)
        fixtures = {
            "partial": self.aggregate_fixture(
                self.root / "aggregate-partial", {next(iter(M11_VALIDATION_FILES))}
            ),
            "extra": self.aggregate_fixture(self.root / "aggregate-extra", M11_VALIDATION_FILES),
            "nested": self.aggregate_fixture(self.root / "aggregate-nested", set()),
            "symlink": self.aggregate_fixture(self.root / "aggregate-symlink", M11_VALIDATION_FILES),
        }
        (fixtures["extra"] / "unexpected.json").write_text("{}\n", encoding="utf-8")
        nested = fixtures["nested"] / "nested"
        nested.mkdir()
        shutil.copyfile(self.m11_root / "canonical-api.json", nested / "canonical-api.json")
        symlink = fixtures["symlink"] / "canonical-api.json"
        symlink.unlink()
        symlink.symlink_to(self.m11_root / "canonical-api.json")
        for label, root in fixtures.items():
            with self.subTest(label=label), self.assertRaisesRegex(
                ValueError, "missing, partial, nested, or unexpected"
            ):
                validate_source_artifacts(
                    plan_root,
                    root,
                    REPOSITORY,
                    self.validated_commit,
                    self.final_tree,
                )

    def test_native_wrapper_packages_are_bound_exactly_to_m11_receipts(self) -> None:
        packages = self.native_wrapper_root / "packages"
        validate_native_wrapper_packages(packages, self.m11_root)
        for label, mutate in (
            ("missing", lambda root: (root / "python/python.package").unlink()),
            ("extra", lambda root: (root / "csharp/unexpected.bin").write_text("x")),
            ("tampered", lambda root: (root / "rust/rust.package").write_text("tampered")),
        ):
            with self.subTest(label=label):
                changed = self.root / f"native-wrapper-{label}"
                shutil.copytree(packages, changed)
                mutate(changed)
                with self.assertRaisesRegex(ValueError, "package bytes do not match"):
                    validate_native_wrapper_packages(changed, self.m11_root)

    def test_missing_current_m11_bundle_fails_when_any_owner_lane_is_active(self) -> None:
        self.rebuild_aggregate_zip(set())
        with self.assertRaisesRegex(ValueError, "M11 bundle while owner lanes are active"):
            self.discover(self.root / "active-without-m11")

    def test_full_initial_promotion_does_not_wait_for_a_predecessor(self) -> None:
        with (
            patch("promote.immediate_first_parent") as first_parent,
            patch("promote.wait_for_predecessor_promotion") as wait,
        ):
            self.discover(self.root / "full-initial")
        first_parent.assert_not_called()
        wait.assert_not_called()

    def test_incremental_discovery_carries_only_from_its_immediate_first_parent(self) -> None:
        changed = ["codex-agent-runtime-android/src/test/kotlin/Test.kt"]
        lanes, full, unknown = _legacy_lane_states(
            CI_ROOT.parent,
            changed,
            force_full=False,
            remote_authorized=True,
            remote_reason="merge-group",
        )
        self.plan.update(
            changedPaths=changed,
            lanes=lanes,
            full=full,
            unknownPaths=unknown,
        )
        self.write_json(self.plan_path, self.plan)
        selected_receipts = self.root / "selected-lanes"
        shutil.copytree(self.lanes_root / "android", selected_receipts / "android")
        aggregate(Namespace(
            plan=self.plan_path,
            receipts=selected_receipts,
            output=self.aggregate_path,
        ))
        self.zip_tree(self.plan_root, self.plan_zip)
        self.rebuild_aggregate_zip(set())

        predecessor = "b" * 40
        absent = set(PROMOTED_LANES) - {"android"}
        carried = {
            lane: {
                "sourceKind": "promotion",
                "sourceRunId": 81,
                "sourceRunAttempt": 1,
                "sourceArtifactName": f"codex-agent-promoted-{lane}-{predecessor}",
                "sourcePromotionRunId": 81,
                "sourcePromotionCommit": predecessor,
                "promotedArtifactName": f"codex-agent-promoted-{lane}-{self.final_commit}",
            }
            for lane in absent
        }
        def carried_with_m11(*arguments, **_keywords):
            destination = arguments[-2]
            native_destination = arguments[-1]
            destination.mkdir(parents=True)
            for name in M11_VALIDATION_FILES:
                shutil.copyfile(self.m11_root / name, destination / name)
            shutil.copytree(self.native_wrapper_root / "packages", native_destination)
            return carried

        with (
            patch("promote.immediate_first_parent", return_value=predecessor) as first_parent,
            patch("promote.wait_for_predecessor_promotion", side_effect=carried_with_m11) as wait,
        ):
            self.discover(self.root / "incremental")
        first_parent.assert_called_once_with(API_URL, REPOSITORY, self.final_commit, "token")
        self.assertEqual(predecessor, wait.call_args.args[2])
        self.assertEqual(self.final_commit, wait.call_args.args[3])
        self.assertEqual(absent, wait.call_args.args[5])
        self.assertEqual(self.root.resolve(), wait.call_args.kwargs["repository_root"])
        self.assertEqual(
            M11_VALIDATION_FILES,
            {
                path.name
                for path in (self.root / "incremental/source").iterdir()
                if path.name in M11_VALIDATION_FILES
            },
        )
        promotion = json.loads(
            (self.root / "incremental/promotion-plan.json").read_text(encoding="utf-8")
        )
        self.assertEqual(predecessor, promotion["lanes"]["consumer-desktop"]["sourcePromotionCommit"])

    def test_pending_predecessor_does_not_fall_back_to_an_older_promotion(self) -> None:
        older_run = {
            "id": 80,
            "run_attempt": 1,
            "event": "push",
            "conclusion": "success",
            "path": ".github/workflows/promote.yml",
            "head_branch": "main",
            "head_sha": "a" * 40,
        }
        with (
            patch("promote.workflow_runs", return_value=[older_run]),
            patch("promote.artifacts_for_run") as artifacts,
        ):
            result = predecessor_promotion_sources(
                API_URL,
                REPOSITORY,
                "b" * 40,
                "c" * 40,
                self.plan_path,
                {"android"},
                "token",
            )
        self.assertIsNone(result)
        artifacts.assert_not_called()

    def test_delayed_predecessor_success_is_retried_before_the_next_promotion(self) -> None:
        carried = {"android": {"sourceKind": "promotion"}}
        with (
            patch("promote.predecessor_promotion_sources", side_effect=[None, carried]) as source,
            patch("promote.time.monotonic", side_effect=[100.0, 100.0]),
            patch("promote.time.sleep") as sleep,
        ):
            result = wait_for_predecessor_promotion(
                API_URL,
                REPOSITORY,
                "b" * 40,
                "c" * 40,
                self.plan_path,
                {"android"},
                "token",
                timeout_seconds=30,
                poll_seconds=5,
            )
        self.assertEqual(carried, result)
        self.assertEqual(2, source.call_count)
        sleep.assert_called_once_with(5)

    def test_predecessor_wait_times_out_precisely(self) -> None:
        with (
            patch("promote.predecessor_promotion_sources", return_value=None),
            patch("promote.time.monotonic", side_effect=[100.0, 110.0]),
            patch("promote.time.sleep") as sleep,
            self.assertRaisesRegex(
                TimeoutError,
                "Timed out after 10 seconds.*immediate first parent b{40}.*android",
            ),
        ):
            wait_for_predecessor_promotion(
                API_URL,
                REPOSITORY,
                "b" * 40,
                "c" * 40,
                self.plan_path,
                {"android"},
                "token",
                timeout_seconds=10,
                poll_seconds=5,
            )
        sleep.assert_not_called()

    def wait_past(self, retained_commits: set[str], parents: dict[str, str | None],
                  publishing: dict[str, dict[str, object]], **kwargs: object):
        log = io.StringIO()
        with (
            patch("promote.predecessor_promotion_sources",
                  side_effect=lambda _api, _repo, commit, *_rest: publishing.get(commit)) as source,
            patch("promote.verified_retained_promotion",
                  side_effect=lambda _api, _repo, commit, _token, _root: commit in retained_commits) as verified,
            patch("promote.immediate_first_parent",
                  side_effect=lambda _api, _repo, commit, _token: parents[commit]) as parent,
            patch("promote.time.monotonic", side_effect=[100.0, 100.0]),
            patch("promote.time.sleep"),
            contextlib.redirect_stderr(log),
        ):
            try:
                return wait_for_predecessor_promotion(
                    API_URL, REPOSITORY, "b" * 40, "c" * 40, self.plan_path, {"android"}, "token",
                    timeout_seconds=0, poll_seconds=5, repository_root=CI_ROOT.parent, **kwargs,
                ), source, verified, parent, log.getvalue()
            finally:
                self.walk_log = log.getvalue()

    def test_verified_retained_predecessor_is_walked_past_to_the_nearest_publishing_promotion(self) -> None:
        carried = {"android": {"sourceKind": "promotion", "sourcePromotionCommit": "a" * 40}}
        result, source, verified, parent, log = self.wait_past(
            {"b" * 40}, {"b" * 40: "a" * 40}, {"a" * 40: carried})
        self.assertEqual(carried, result)
        self.assertEqual(["b" * 40, "a" * 40], [call.args[2] for call in source.call_args_list])
        # The carried lanes still pass every predecessor check against the commit they come from.
        self.assertEqual(("c" * 40, self.plan_path, {"android"}), source.call_args_list[1].args[3:6])
        verified.assert_called_once_with(API_URL, REPOSITORY, "b" * 40, "token", CI_ROOT.parent)
        parent.assert_called_once_with(API_URL, REPOSITORY, "b" * 40, "token")
        self.assertTrue(log.startswith("[route:promote:predecessor-retained] "), log)

    def test_unverified_predecessor_is_never_walked_past(self) -> None:
        with self.assertRaisesRegex(TimeoutError, "immediate first parent b{40}; required"):
            self.wait_past(set(), {"b" * 40: "a" * 40}, {"a" * 40: {"android": {}}})
        self.assertEqual("", self.walk_log)

    def test_retained_walk_is_bounded_and_needs_a_predecessor(self) -> None:
        chain = [f"{index:x}" * 40 for index in range(10)]
        parents = {commit: parent for commit, parent in zip(["b" * 40, *chain], chain)}
        with self.assertRaisesRegex(ValueError, "More than 8 consecutive retained promotions"):
            self.wait_past({"b" * 40, *chain}, parents, {chain[-1]: {"android": {}}})
        with self.assertRaisesRegex(ValueError, "has no predecessor promotion.*full merge-group validation"):
            self.wait_past({"b" * 40}, {"b" * 40: None}, {})

    def test_walk_is_off_without_a_repository_root(self) -> None:
        with (
            patch("promote.predecessor_promotion_sources", return_value=None),
            patch("promote.verified_retained_promotion") as verified,
            patch("promote.time.monotonic", side_effect=[100.0, 100.0]),
            self.assertRaises(TimeoutError),
        ):
            wait_for_predecessor_promotion(API_URL, REPOSITORY, "b" * 40, "c" * 40, self.plan_path,
                                           {"android"}, "token", timeout_seconds=0, poll_seconds=5)
        verified.assert_not_called()

    def test_schema1_path_is_unchanged_when_its_aggregate_exists(self) -> None:
        artifacts = self.source_artifacts()
        artifacts[f"codex-agent-merge-group-retained-validation-{self.final_tree}-attempt-3"] = {
            "id": 99, "name": f"codex-agent-merge-group-retained-validation-{self.final_tree}-attempt-3",
            "archive_download_url": "https://example.invalid/never.zip", "digest": "sha256:" + "0" * 64,
        }
        log = io.StringIO()
        with (
            patch("promote.workflow_runs", side_effect=lambda *_: [] if _[2] == "promote.yml" else [self.run]),
            patch("promote.api_json", return_value={"tree": {"sha": self.final_tree}}),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch("reuse.api_request", side_effect=self.download),
            patch("producer_scope.verify_retained_bundle", side_effect=AssertionError("retained path used")),
            contextlib.redirect_stderr(log),
        ):
            result = discover(Namespace(
                token="token", repo=self.root, final_commit=self.final_commit, api_url=API_URL,
                repository=REPOSITORY, output=self.root / "promotion", github_output=None,
            ))
        self.assertEqual(
            {"already_promoted", "has_lanes", "matrix", "validation_run_id", "promoted_aggregate"}, set(result))
        self.assertEqual(f"codex-agent-promoted-validation-{self.final_commit}", result["promoted_aggregate"])
        self.assertEqual("", log.getvalue())
        self.assertTrue((self.root / "promotion/promotion-plan.json").is_file())
        self.assertFalse((self.root / "promotion/retained-promotion.json").exists())


    def test_tree_mismatch_and_missing_lane_artifact_fail_closed(self) -> None:
        with (
            patch("promote.workflow_runs", return_value=[self.run]),
            patch("promote.api_json", return_value={"tree": {"sha": "0" * 40}}),
            self.assertRaisesRegex(ValueError, "No successful merge-group validation"),
        ):
            selected_validation_run(API_URL, REPOSITORY, self.final_tree, "token")

        artifacts = self.source_artifacts()
        del artifacts[f"codex-agent-ci-android-{self.final_tree}"]
        with (
            patch("promote.already_promoted", return_value=False),
            patch("promote.selected_validation_run", return_value=self.run),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch("reuse.api_request", side_effect=self.download),
            self.assertRaisesRegex(ValueError, "source artifacts are missing"),
        ):
            discover(Namespace(
                token="token",
                repo=self.root,
                final_commit=self.final_commit,
                api_url=API_URL,
                repository=REPOSITORY,
                output=self.root / "missing",
                github_output=None,
            ))

    def test_complete_prior_promotion_is_idempotent(self) -> None:
        output = self.root / "promotion"
        self.discover(output)
        prior_run = {
            "id": 81,
            "run_attempt": 4,
            "event": "push",
            "conclusion": "success",
            "path": ".github/workflows/promote.yml",
            "head_branch": "main",
            "head_sha": self.final_commit,
        }
        create_promotion_receipt(Namespace(
            promotion_plan=output / "promotion-plan.json",
            output=output / "source/promotion-receipt.json",
            run_id=81,
            run_attempt=4,
        ))
        promoted_zip = self.zip_tree(output / "source", self.root / "promoted.zip")
        inventory_zip = self.zip_tree(output / "plan", self.root / "promoted-inventories.zip")
        promoted_native_zip = self.zip_tree(
            output / "native-wrapper-packages",
            self.root / "promoted-native-wrapper-packages.zip",
        )
        with zipfile.ZipFile(promoted_zip) as archive:
            self.assertEqual(PROMOTED_VALIDATION_FILES, set(archive.namelist()))
        promoted_aggregate = f"codex-agent-promoted-validation-{self.final_commit}"
        promoted_inventories = f"codex-agent-promoted-inventories-{self.final_commit}"
        artifacts = {
            promoted_aggregate: {
                "id": 11,
                "name": promoted_aggregate,
                "archive_download_url": "https://example.invalid/promoted.zip",
                "digest": self.digest(promoted_zip),
            },
            promoted_inventories: {
                "id": 12,
                "name": promoted_inventories,
                "archive_download_url": "https://example.invalid/promoted-inventories.zip",
                "digest": self.digest(inventory_zip),
            },
            f"codex-agent-promoted-native-wrapper-packages-{self.final_commit}": {
                "id": 13,
                "name": f"codex-agent-promoted-native-wrapper-packages-{self.final_commit}",
                "archive_download_url": "https://example.invalid/promoted-native-wrapper-packages.zip",
                "digest": self.digest(promoted_native_zip),
            },
        }
        artifacts.update({
            f"codex-agent-promoted-{lane}-{self.final_commit}": {
                "id": index + 13,
                "name": f"codex-agent-promoted-{lane}-{self.final_commit}",
                "archive_download_url": "https://example.invalid/promoted-lane.zip",
            }
            for index, lane in enumerate(LANES)
        })
        with (
            patch("promote.workflow_runs", return_value=[prior_run]),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch(
                "reuse.api_request",
                side_effect=lambda url, _token: (
                    inventory_zip.read_bytes()
                    if url.endswith("promoted-inventories.zip")
                    else promoted_native_zip.read_bytes()
                    if url.endswith("promoted-native-wrapper-packages.zip")
                    else promoted_zip.read_bytes()
                ),
            ),
        ):
            self.assertTrue(already_promoted(
                API_URL,
                REPOSITORY,
                self.final_commit,
                self.final_tree,
                "token",
            ))

    def test_missing_lanes_carry_only_from_inventory_compatible_promotion(self) -> None:
        output = self.root / "promotion"
        self.discover(output)
        prior_run = {
            "id": 81,
            "run_attempt": 4,
            "event": "push",
            "conclusion": "success",
            "path": ".github/workflows/promote.yml",
            "head_branch": "main",
            "head_sha": self.final_commit,
        }
        create_promotion_receipt(Namespace(
            promotion_plan=output / "promotion-plan.json",
            output=output / "source/promotion-receipt.json",
            run_id=81,
            run_attempt=4,
        ))
        promoted_zip = self.zip_tree(output / "source", self.root / "prior.zip")
        inventory_zip = self.zip_tree(output / "plan", self.root / "prior-inventories.zip")
        promoted_native_zip = self.zip_tree(
            output / "native-wrapper-packages",
            self.root / "prior-native-wrapper-packages.zip",
        )
        artifacts = {
            f"codex-agent-promoted-validation-{self.final_commit}": {
                "id": 11,
                "name": f"codex-agent-promoted-validation-{self.final_commit}",
                "archive_download_url": "https://example.invalid/prior.zip",
                "digest": self.digest(promoted_zip),
            },
            f"codex-agent-promoted-inventories-{self.final_commit}": {
                "id": 12,
                "name": f"codex-agent-promoted-inventories-{self.final_commit}",
                "archive_download_url": "https://example.invalid/prior-inventories.zip",
                "digest": self.digest(inventory_zip),
            },
            f"codex-agent-promoted-native-wrapper-packages-{self.final_commit}": {
                "id": 13,
                "name": f"codex-agent-promoted-native-wrapper-packages-{self.final_commit}",
                "archive_download_url": "https://example.invalid/prior-native-wrapper-packages.zip",
                "digest": self.digest(promoted_native_zip),
            },
        }
        artifacts.update({
            f"codex-agent-promoted-{lane}-{self.final_commit}": {
                "id": index + 13,
                "name": f"codex-agent-promoted-{lane}-{self.final_commit}",
                "archive_download_url": "https://example.invalid/prior-lane.zip",
            }
            for index, lane in enumerate(LANES)
        })
        requested = {"consumer-common", "ios-package"}
        carried_m11 = self.root / "carried-m11"
        carried_native = self.root / "carried-native-wrapper-packages"
        with (
            patch("promote.workflow_runs", return_value=[prior_run]),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch("promote.api_json", return_value={"tree": {"sha": self.final_tree}}),
            patch(
                "reuse.api_request",
                side_effect=lambda url, _token: (
                    inventory_zip.read_bytes()
                    if url.endswith("prior-inventories.zip")
                    else promoted_native_zip.read_bytes()
                    if url.endswith("prior-native-wrapper-packages.zip")
                    else promoted_zip.read_bytes()
                ),
            ),
        ):
            carried = predecessor_promotion_sources(
                API_URL,
                REPOSITORY,
                self.final_commit,
                "f" * 40,
                output / "plan/impact-plan.json",
                requested,
                "token",
                carried_m11,
                carried_native,
            )
        self.assertEqual(requested, set(carried))
        self.assertTrue(all(item["sourceKind"] == "promotion" for item in carried.values()))
        self.assertTrue(all(item["sourceRunId"] == 81 for item in carried.values()))
        self.assertEqual(M11_VALIDATION_FILES, {path.name for path in carried_m11.iterdir()})
        for name in M11_VALIDATION_FILES:
            self.assertEqual((output / "source" / name).read_bytes(), (carried_m11 / name).read_bytes())
        self.assertEqual(
            {"python", "csharp", "rust", "cpp", "dart"},
            {path.name for path in carried_native.iterdir()},
        )

        (output / "plan/inventories/contracts/metadata-inputs.git-tree").write_text(
            "different M8 owner inventory\n",
            encoding="utf-8",
        )
        rejected_m11 = self.root / "rejected-m11"
        with (
            patch("promote.workflow_runs", return_value=[prior_run]),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch("promote.api_json", return_value={"tree": {"sha": self.final_tree}}),
            patch(
                "reuse.api_request",
                side_effect=lambda url, _token: (
                    inventory_zip.read_bytes()
                    if url.endswith("prior-inventories.zip")
                    else promoted_native_zip.read_bytes()
                    if url.endswith("prior-native-wrapper-packages.zip")
                    else promoted_zip.read_bytes()
                ),
            ),
            self.assertRaisesRegex(ValueError, "incompatible.*contracts"),
        ):
            predecessor_promotion_sources(
                API_URL,
                REPOSITORY,
                self.final_commit,
                "f" * 40,
                output / "plan/impact-plan.json",
                requested,
                "token",
                rejected_m11,
                self.root / "rejected-native-wrapper-packages",
            )
        self.assertFalse(rejected_m11.exists())

        carried_plan_path = output / "carried-plan.json"
        carried_plan = json.loads((output / "promotion-plan.json").read_text(encoding="utf-8"))
        for lane, item in carried.items():
            item["promotedArtifactName"] = f"codex-agent-promoted-{lane}-{self.final_commit}"
        carried_plan["lanes"].update(carried)
        self.write_json(carried_plan_path, carried_plan)
        carried_lane = self.root / "carried-lane"
        shutil.copytree(self.lanes_root / "consumer-common", carried_lane)
        lane_receipt_path = carried_lane / "lane-receipt.json"
        lane_receipt = json.loads(lane_receipt_path.read_text(encoding="utf-8"))
        lane_receipt.update(
            event="pull_request",
            pullRequest=2,
            baseCommit="1" * 40,
            headCommit="2" * 40,
            validationCommit="3" * 40,
            validationTree="4" * 40,
        )
        self.write_json(lane_receipt_path, lane_receipt)
        validated = validate_lane(Namespace(
            promotion_plan=carried_plan_path,
            plan=output / "plan/impact-plan.json",
            aggregate=output / "source/validation-receipt.json",
            root=carried_lane,
            lane="consumer-common",
        ))
        self.assertEqual(2, validated["pullRequest"])

        (output / "plan/inventories/consumer-common/production-inputs.git-tree").write_text(
            "different final-tree inventory\n",
            encoding="utf-8",
        )
        with (
            patch("promote.workflow_runs", return_value=[prior_run]),
            patch("promote.artifacts_for_run", return_value=artifacts),
            patch("promote.api_json", return_value={"tree": {"sha": self.final_tree}}),
            patch(
                "reuse.api_request",
                side_effect=lambda url, _token: (
                    inventory_zip.read_bytes()
                    if url.endswith("prior-inventories.zip")
                    else promoted_zip.read_bytes()
                ),
            ),
            self.assertRaisesRegex(ValueError, "Lane-publishing first-parent promotion.*incompatible"),
        ):
            predecessor_promotion_sources(
                API_URL,
                REPOSITORY,
                self.final_commit,
                "f" * 40,
                output / "plan/impact-plan.json",
                {"consumer-common"},
                "token",
            )


MERGE_GROUP_RUN, MERGE_GROUP_ATTEMPT = 46300000009, 2
FINAL_COMMIT = "d" * 40
GATE_STARTED, GATE_COMPLETED, UPLOADED = "2026-11-28T12:00:00Z", "2026-11-28T12:09:00Z", "2026-11-28T12:08:00Z"


class RetainedPromotionTest(unittest.TestCase):
    """Promote of a retained-path (A') merge group: the merge gate's own re-verifier, or fail closed."""

    def setUp(self) -> None:
        self.scratch = Path(tempfile.mkdtemp(prefix="retained-promotion-test-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        plan = self.scratch / "impact-plan.json"
        plan.write_bytes(retained.raw(retained.current_plan()))
        reused = self.scratch / "reused-retained-validation"
        outputs = scope.discover_retained_pr_validation(
            plan, reused, environ=dict(retained.ENVIRON), repository_root=retained.ROOT,
            trusted_workflow_sha=retained.TRUSTED, api=retained.FakeAPI(), log=lambda _line: None)
        self.assertEqual("true", outputs["reused"])
        staged = self.scratch / "merge-group-retained-validation"
        scope.stage_merge_group_retained_validation(
            reused, plan, staged, repository_root=retained.ROOT, environ=retained.ENVIRON,
            trusted_workflow_sha=retained.TRUSTED, source_run_id=retained.RUN,
            source_run_attempt=retained.ATTEMPT, verifier=retained.FakeAPI())
        self.members = {path.name: path.read_bytes() for path in staged.iterdir()}
        self.tree = retained.TREE
        self.verifier = retained.FakeAPI()
        self.run = {
            "id": MERGE_GROUP_RUN, "run_attempt": MERGE_GROUP_ATTEMPT, "event": "merge_group",
            "status": "completed", "conclusion": "success", "path": ".github/workflows/ci.yml",
            "head_sha": retained.QUEUE, "head_branch": f"gh-readonly-queue/main/pr-{retained.PR}-{retained.QUEUE}",
        }
        self.attempt = {**self.run, "referenced_workflows": [
            {"path": scope.PRODUCT_VALIDATION_REFERENCE, "ref": scope.REUSE_AUTHORITY_REF, "sha": retained.TRUSTED}]}
        self.jobs = [
            {"id": 1, "name": "product-validation / plan", "run_id": MERGE_GROUP_RUN,
             "run_attempt": MERGE_GROUP_ATTEMPT, "head_sha": retained.QUEUE, "status": "completed",
             "conclusion": "success", "started_at": "2026-11-28T11:00:00Z", "completed_at": "2026-11-28T11:10:00Z"},
            {"id": 2, "name": scope.RETAINED_GATE_JOB, "run_id": MERGE_GROUP_RUN,
             "run_attempt": MERGE_GROUP_ATTEMPT, "head_sha": retained.QUEUE, "status": "completed",
             "conclusion": "success", "started_at": GATE_STARTED, "completed_at": GATE_COMPLETED},
        ]
        self.output = self.scratch / "promotion"
        self.log = ""

    def archive(self) -> bytes:
        return retained.archive(self.members)

    def artifact(self, attempt: int = MERGE_GROUP_ATTEMPT, tree: str | None = None) -> dict[str, object]:
        data = self.archive()
        name = f"codex-agent-merge-group-retained-validation-{tree or self.tree}-attempt-{attempt}"
        return {"id": 9001, "name": name, "expired": False, "size_in_bytes": len(data),
                "digest": retained.digest(data), "created_at": UPLOADED,
                "archive_download_url": "https://example.invalid/retained.zip",
                "workflow_run": {"id": MERGE_GROUP_RUN, "head_sha": retained.QUEUE}}

    def discover(self, artifacts: dict[str, dict[str, object]] | None = None,
                 final_tree: str | None = None) -> dict[str, object]:
        final_tree = final_tree or self.tree
        if artifacts is None:
            artifact = self.artifact(tree=final_tree)
            artifacts = {str(artifact["name"]): artifact}

        def api_json(url: str, _token: str) -> object:
            if url == f"{API_URL}/repos/{REPOSITORY}/git/commits/{retained.QUEUE}":
                return {"tree": {"sha": final_tree}}
            if url == f"{API_URL}/repos/{REPOSITORY}/actions/runs/{MERGE_GROUP_RUN}/attempts/{MERGE_GROUP_ATTEMPT}":
                return json.loads(json.dumps(self.attempt))
            raise AssertionError(f"unexpected read {url}")

        def api_items(url: str, key: str, _token: str) -> list[dict[str, object]]:
            self.assertEqual(
                (f"{API_URL}/repos/{REPOSITORY}/actions/runs/{MERGE_GROUP_RUN}/attempts/{MERGE_GROUP_ATTEMPT}/jobs",
                 "jobs"), (url, key))
            return json.loads(json.dumps(self.jobs))

        verifier = self.verifier

        def verify_attestation(_reads, subject, bundle, *, signer_digest, source_digest):
            return verifier.verify_attestation(subject, bundle, signer_digest=signer_digest,
                                               source_digest=source_digest)

        log = io.StringIO()
        try:
            with (
                patch("promote.git_oid", side_effect=lambda _root, _revision, kind:
                      FINAL_COMMIT if kind == "commit" else final_tree),
                patch("promote.workflow_runs", side_effect=lambda *arguments:
                      [] if arguments[2] == "promote.yml" else [dict(self.run)]),
                patch("promote.api_json", side_effect=api_json),
                patch("promote.api_items", side_effect=api_items),
                patch("promote.artifacts_for_run", return_value=artifacts),
                patch("reuse.api_request", side_effect=lambda _url, _token: self.archive()),
                patch.object(scope.GitHubReads, "verify_attestation", new=verify_attestation),
                contextlib.redirect_stderr(log),
            ):
                return discover(Namespace(
                    token="token", repo=retained.ROOT, final_commit=FINAL_COMMIT, api_url=API_URL,
                    repository=REPOSITORY, output=self.output, github_output=None,
                ))
        finally:
            self.log = log.getvalue()

    def assertRouted(self, reason: str, **kwargs: object) -> None:
        with self.assertRaises(ValueError):
            self.discover(**kwargs)
        lines = self.log.splitlines()
        self.assertTrue(any(line.startswith(f"[route:promote:{reason}] ") for line in lines), lines)
        self.assertFalse(any(line.startswith("[route:promote:applied]") for line in lines), lines)
        self.assertFalse(self.output.exists() and any(self.output.iterdir()))

    def test_retained_record_is_accepted_only_after_the_same_reverification(self) -> None:
        result = self.discover()
        self.assertEqual({"already_promoted": False, "has_lanes": False, "matrix": '{"include":[]}',
                          "validation_run_id": MERGE_GROUP_RUN, "promoted_aggregate": "",
                          "validation_kind": "retained"}, result)
        self.assertTrue(self.log.splitlines()[-1].startswith("[route:promote:applied] "))
        # Both subjects natively verified, pinned to the attempt's reviewed workflow and the tested commit.
        self.assertEqual([(retained.TRUSTED, retained.MERGE)] * 2, self.verifier.verified)
        record = json.loads((self.output / "retained-promotion.json").read_text())
        self.assertEqual((FINAL_COMMIT, self.tree, retained.QUEUE, MERGE_GROUP_RUN, MERGE_GROUP_ATTEMPT,
                          retained.TRUSTED, retained.PR, retained.RUN, retained.ATTEMPT),
                         (record["finalCommit"], record["finalTree"], record["validatedCommit"],
                          record["validationRunId"], record["validationRunAttempt"], record["trustedWorkflowSha"],
                          record["pullRequest"], record["sourceRunId"], record["sourceRunAttempt"]))
        self.assertEqual(set(self.members), {path.name for path in (self.output / "retained-validation").iterdir()})
        self.assertFalse((self.output / "promotion-plan.json").exists())

    def test_missing_retained_or_schema1_artifact_fails_closed(self) -> None:
        with self.assertRaisesRegex(ValueError, "is missing artifacts"):
            self.discover(artifacts={})
        self.assertTrue(self.log.startswith("[route:promote:artifact-missing] "), self.log)
        del self.members["current-validation-contributions.bundle.jsonl"]
        self.assertRouted("artifact-content")

    def test_failed_attestation_fails_closed(self) -> None:
        def refuse(*_arguments: object, **_pins: object) -> object:
            raise ValueError("gh attestation verify exited 1: no matching attestation")

        self.verifier.verify_attestation = refuse
        self.assertRouted("attestation")

    def test_bundle_signed_over_other_bytes_fails_its_attestation(self) -> None:
        name = "current-validation-contributions.bundle.jsonl"
        forged = retained.signed_bundle(retained.CONTRIBUTIONS_NAME, b"other bytes")
        self.members[name] = forged
        pointer = json.loads(self.members["source.json"])
        pointer["contributions"]["bundleSha256"] = retained.digest(forged)
        self.members["source.json"] = retained.raw(pointer)
        self.assertRouted("attestation")

    def test_wrong_tree_fails_closed(self) -> None:
        self.assertRouted("tree", final_tree="2" * 40)

    def test_wrong_attempt_fails_closed(self) -> None:
        earlier = self.artifact(attempt=1)
        self.assertRouted("attempt", artifacts={str(earlier["name"]): earlier})
        self.attempt["run_attempt"] = 1
        self.assertRouted("attempt")
        self.attempt["run_attempt"] = MERGE_GROUP_ATTEMPT
        self.jobs[1]["run_attempt"] = 1
        self.assertRouted("jobs")
        self.jobs[1]["run_attempt"] = MERGE_GROUP_ATTEMPT
        self.jobs[1]["completed_at"] = "2026-11-28T12:07:00Z"
        self.assertRouted("artifact-window")

    def test_attempt_publisher_and_scope_must_match_the_reverified_record(self) -> None:
        self.attempt["referenced_workflows"][0]["sha"] = "8" * 40
        self.assertRouted("bundle")
        self.attempt["referenced_workflows"] = []
        self.assertRouted("workflow")
        self.attempt["referenced_workflows"] = [
            {"path": scope.PRODUCT_VALIDATION_REFERENCE, "ref": scope.REUSE_AUTHORITY_REF, "sha": retained.TRUSTED}]
        self.attempt["head_branch"] = f"gh-readonly-queue/main/pr-38-{retained.QUEUE}"
        self.assertRouted("consumer")

    def reverify(self, artifacts: dict[str, dict[str, object]] | None = None,
                 promote_runs: list[dict[str, object]] | None = None) -> bool:
        """``verified_retained_promotion`` of FINAL_COMMIT, read through the same fixture."""
        if artifacts is None:
            artifact = self.artifact()
            artifacts = {str(artifact["name"]): artifact}
        if promote_runs is None:
            promote_runs = [{"id": 77, "run_attempt": 1, "event": "push", "conclusion": "success",
                             "path": ".github/workflows/promote.yml", "head_branch": "main",
                             "head_sha": FINAL_COMMIT}]

        def api_json(url: str, _token: str) -> object:
            if url in (f"{API_URL}/repos/{REPOSITORY}/git/commits/{FINAL_COMMIT}",
                       f"{API_URL}/repos/{REPOSITORY}/git/commits/{retained.QUEUE}"):
                return {"tree": {"sha": self.tree}}
            if url == f"{API_URL}/repos/{REPOSITORY}/actions/runs/{MERGE_GROUP_RUN}/attempts/{MERGE_GROUP_ATTEMPT}":
                return json.loads(json.dumps(self.attempt))
            raise AssertionError(f"unexpected read {url}")

        verifier = self.verifier

        def verify_attestation(_reads, subject, bundle, *, signer_digest, source_digest):
            return verifier.verify_attestation(subject, bundle, signer_digest=signer_digest,
                                               source_digest=source_digest)

        log = io.StringIO()
        try:
            with (
                patch("promote.workflow_runs", side_effect=lambda *arguments:
                      [dict(run) for run in promote_runs] if arguments[2] == "promote.yml" else [dict(self.run)]),
                patch("promote.api_json", side_effect=api_json),
                patch("promote.api_items", side_effect=lambda *_arguments: json.loads(json.dumps(self.jobs))),
                patch("promote.artifacts_for_run", return_value=artifacts),
                patch("reuse.api_request", side_effect=lambda _url, _token: self.archive()),
                patch.object(scope.GitHubReads, "verify_attestation", new=verify_attestation),
                contextlib.redirect_stderr(log),
            ):
                return verified_retained_promotion(API_URL, REPOSITORY, FINAL_COMMIT, "token", retained.ROOT)
        finally:
            self.log = log.getvalue()

    def test_retained_predecessor_is_recognised_only_by_the_same_attested_reverification(self) -> None:
        self.assertTrue(self.reverify())
        self.assertEqual([(retained.TRUSTED, retained.MERGE)] * 2, self.verifier.verified)
        self.assertEqual("", self.log)

    def test_retained_predecessor_needs_its_successful_main_promotion(self) -> None:
        for runs in ([], [{"id": 77, "run_attempt": 1, "event": "push", "conclusion": "failure",
                           "path": ".github/workflows/promote.yml", "head_branch": "main",
                           "head_sha": FINAL_COMMIT}]):
            with self.subTest(runs=runs):
                self.assertFalse(self.reverify(promote_runs=runs))
        self.assertEqual([], self.verifier.verified)

    def test_schema1_or_marker_only_predecessor_is_not_retained(self) -> None:
        artifact = self.artifact()
        aggregate = {"id": 5, "name": f"codex-agent-ci-validation-{self.tree}"}
        handoff = {"id": 6, "name": f"codex-agent-promotion-handoff-{FINAL_COMMIT}-77"}
        for artifacts in ({str(artifact["name"]): artifact, aggregate["name"]: aggregate},
                          {handoff["name"]: handoff}):
            with self.subTest(artifacts=sorted(artifacts)), \
                    patch("promote.verify_retained_run", side_effect=AssertionError("re-verified")):
                self.assertFalse(self.reverify(artifacts=artifacts))

    def test_retained_predecessor_that_fails_reverification_fails_closed(self) -> None:
        def refuse(*_arguments: object, **_pins: object) -> object:
            raise ValueError("gh attestation verify exited 1: no matching attestation")

        self.verifier.verify_attestation = refuse
        with self.assertRaisesRegex(ValueError, "does not re-verify \\(attestation\\).*full merge-group"):
            self.reverify()
        self.assertTrue(self.log.startswith("[route:promote:predecessor-attestation] "), self.log)
        self.verifier = retained.FakeAPI()
        self.attempt["referenced_workflows"][0]["sha"] = "8" * 40
        with self.assertRaisesRegex(ValueError, "\\(bundle\\)"):
            self.reverify()
        earlier = self.artifact(attempt=1)
        with self.assertRaisesRegex(ValueError, "\\(attempt\\)"):
            self.reverify(artifacts={str(earlier["name"]): earlier})

    def test_route_lines_cannot_inject(self) -> None:
        from promote import route_line
        line = route_line("bad\nreason", "detail\n::error::x\u2028")
        self.assertTrue(line.startswith("[route:promote:error] "))
        self.assertNotIn("\n", line)
        self.assertNotIn("\u2028", line)


class PromotionWorkflowTest(unittest.TestCase):
    def test_retained_promotion_installs_pinned_gh_and_skips_schema1_jobs(self) -> None:
        text = collapse((CI_ROOT.parent / ".github/workflows/promote.yml").read_text(encoding="utf-8"))
        self.assertIn("permissions:\n  actions: read\n  contents: read\n\njobs:", text)
        discover_job = text.split("\n  discover:\n", 1)[1].split("\n  lanes:\n", 1)[0]
        self.assertNotIn("permissions", discover_job)
        install = ("      - id: native-gh\n"
                   "        run: bash .github/actions/restore-reuse-qualification/install-gh.sh\n")
        self.assertIn(install, discover_job)
        # The pinned gh is mandatory: no continue-on-error anywhere in discover, and the job fails
        # unless the supported install put exactly gh 2.102.0 first on PATH.
        self.assertNotIn("continue-on-error", discover_job)
        require = ("      - name: Require the pinned gh\n        env:\n"
                   "          SUPPORTED: ${{ steps.native-gh.outputs.supported }}\n        run: |\n"
                   "          test \"$SUPPORTED\" = true\n          version=\"$(gh --version)\"\n"
                   "          [[ \"${version%%$'\\n'*}\" == 'gh version 2.102.0 '* ]]\n")
        self.assertIn(require, discover_job)
        self.assertLess(discover_job.index(install), discover_job.index(require))
        self.assertLess(discover_job.index(require), discover_job.index("      - id: discover\n"))
        for line in discover_job.splitlines():
            self.assertFalse(line.strip().startswith("if:") and "native-gh" in line, line)
        self.assertIn("validation_kind: ${{ steps.discover.outputs.validation_kind }}", discover_job)
        for job in ("cache-seeds", "aggregate"):
            section = text.split(f"\n  {job}:\n", 1)[1].split("\n    needs:", 1)[0]
            self.assertIn("needs.discover.outputs.validation_kind != 'retained'", section)
        lanes = text.split("\n  lanes:\n", 1)[1].split("\n    needs:", 1)[0]
        self.assertIn("needs.discover.outputs.has_lanes == 'true'", lanes)
        script = (CI_ROOT.parent / ".github/actions/restore-reuse-qualification/install-gh.sh").read_text()
        self.assertIn("gh_2.102.0_linux_amd64.tar.gz", script)
        self.assertIn("set -euo pipefail", script)
        self.assertIn("bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386", script)


if __name__ == "__main__":
    unittest.main()
