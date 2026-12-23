"""Static, build-free guards for the main-scoped Gradle dependency cache warmer."""
from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest


REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY / "ci"))

from products import selection  # noqa: E402


WARMER_PATH = ".github/workflows/cache-warm.yml"
WARMER = REPOSITORY / WARMER_PATH
SETUP_KMP = REPOSITORY / ".github/actions/setup-kmp/action.yml"
PRODUCT_VALIDATION = REPOSITORY / ".github/workflows/product-validation.yml"
HASH = ("hashFiles('**/*.gradle.kts', 'gradle/**/*.toml', "
        "'gradle/wrapper/gradle-wrapper.properties', 'gradle.properties')")
CACHE_PATH = "~/.gradle/caches/modules-2"
SEED_SITES = {".github/actions/setup-kmp/action.yml", ".github/actions/sdk-ios-package-worker/action.yml"}
SHA = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s@]+)@([^\s#]+)(?:\s*#.*)?$", re.MULTILINE)


def _step(text: str, marker: str) -> str:
    start = text.index(marker)
    following = text.find("\n    - ", start + len(marker))
    nested = text.find("\n      - ", start + len(marker))
    ends = [end for end in (following, nested) if end != -1]
    return text[start:min(ends)] if ends else text[start:]


class CacheWarmWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.warmer = WARMER.read_text(encoding="utf-8")
        self.kmp = SETUP_KMP.read_text(encoding="utf-8")
        self.validation = PRODUCT_VALIDATION.read_text(encoding="utf-8")

    def test_warmer_leaves_time_after_the_last_refusal_sleep(self):
        # S113b lost main's Linux entry when the warmer stopped after twelve refused attempts.
        from products import gradle_bootstrap as seed
        seconds = sum(seed._SEED_MIRROR_DELAY if i % 2 == 0 else delay
                      for i, delay in enumerate(seed._SEED_REFUSAL_DELAYS))
        limit = int(re.search(r"(?m)^    timeout-minutes: (\d+)$", self.warmer)[1])
        self.assertGreaterEqual(limit * 60, seconds + 10 * 60)
        self.assertLess(limit, 45)  # arm.sh polls the warmer for 45 minutes

    def test_triggers_are_main_push_daily_schedule_and_dispatch_only(self) -> None:
        triggers = self.warmer.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        self.assertEqual(
            "  push:\n    branches: [main]\n  schedule:\n    - cron: '23 4 * * *'\n  workflow_dispatch:\n",
            triggers,
        )
        for forbidden in ("pull_request", "pull_request_target", "workflow_call", "workflow_run",
                          "merge_group", "repository_dispatch"):
            self.assertNotIn(forbidden, self.warmer)
        # A dispatch on another branch would only fill that branch's scope and the budget.
        self.assertIn("    if: github.ref == 'refs/heads/main'\n", self.warmer)

    def test_permissions_are_contents_read_only_without_secrets_or_oidc(self) -> None:
        self.assertIn("\npermissions:\n  contents: read\n\nconcurrency:\n", self.warmer)
        self.assertEqual(1, self.warmer.count("permissions:"))
        for forbidden in ("secrets.", "id-token", "actions: write", "contents: write",
                          "write-all", "github.token", "GITHUB_TOKEN"):
            self.assertNotIn(forbidden, self.warmer)
        self.assertIn("persist-credentials: false", self.warmer)

    def test_saved_key_and_path_equal_both_restore_sites(self) -> None:
        # setup-kmp computes the main key; the warmer saves under that very output.
        self.assertIn(
            f'gradle="gradle-main-dependencies-v1-$RUNNER_OS-$RUNNER_ARCH-${{{{ {HASH} }}}}"', self.kmp)
        self.assertIn("  gradle-main-cache-key:\n    value: ${{ steps.cache-keys.outputs.gradle-main-key }}\n",
                      self.kmp)
        kmp_read = _step(self.kmp, "    - id: gradle-main-read\n")
        self.assertIn(f"path: {CACHE_PATH}\n", kmp_read)
        self.assertIn("key: ${{ steps.cache-keys.outputs.gradle-main-key }}", kmp_read)

        # product-validation spells the same key with expression contexts.
        restore = self.validation.split(
            "      - name: Restore dependency-only Gradle cache for test consumers\n", 1)[1]
        restore = restore.split("\n      - ", 1)[0]
        self.assertIn(f"path: {CACHE_PATH}\n", restore)
        self.assertIn(
            "key: gradle-main-dependencies-v1-${{ runner.os }}-${{ runner.arch }}-${{ " + HASH + " }}",
            restore,
        )

        self.assertIn("      - id: kmp\n        uses: ./.github/actions/setup-kmp\n", self.warmer)
        save = self.warmer.split("        uses: actions/cache/save@", 1)[1]
        self.assertIn(f"path: {CACHE_PATH}\n", save)
        self.assertIn("key: ${{ steps.kmp.outputs.gradle-main-cache-key }}\n", save)
        lookup = _step(self.warmer, "      - id: existing\n")
        self.assertIn(f"path: {CACHE_PATH}\n", lookup)
        self.assertIn("key: ${{ steps.kmp.outputs.gradle-main-cache-key }}\n", lookup)
        self.assertIn("lookup-only: true", lookup)
        self.assertEqual(2, self.warmer.count("actions/cache/save@"))
        self.assertNotIn("actions/cache@", self.warmer)

    def test_seed_bundle_key_covers_every_file_the_strict_sdk_seed_reads(self) -> None:
        bootstrap = (REPOSITORY / "ci/products/gradle_bootstrap.py").read_text(encoding="utf-8")
        seed = bootstrap.split("def seed_sdk_gradle_dependencies(", 1)[1].split("\ndef ", 1)[0]
        # The seed reads exactly the Git blobs named in its `for relative in (...)` tuples.
        read = {path for group in re.findall(r"for relative in \((.*?)\):", seed, re.S)
                for path in re.findall(r'"([^"]+)"', group)}
        self.assertEqual(2, seed.count("git_regular_blob_bytes(root, revision, relative"))
        self.assertEqual(2, seed.count("git_regular_blob_bytes("))
        self.assertGreaterEqual(len(read), 4)
        key = _step(self.kmp, "    - id: gradle-seed-key\n")
        hashed = set(re.findall(r"'([^']+)'", key.split("hashFiles(", 1)[1].split(")", 1)[0]))
        self.assertEqual(read | {"gradle/wrapper/gradle-wrapper.properties", "gradle.properties"}, hashed)
        for path in hashed:
            self.assertTrue((REPOSITORY / path).is_file(), path)

    def test_every_site_restores_the_same_exact_key_and_then_asks_for_the_offline_seed(self) -> None:
        keys = set()
        for path in SEED_SITES:
            with self.subTest(site=path):
                text = (REPOSITORY / path).read_text(encoding="utf-8")
                key = _step(text, "    - id: gradle-seed-key\n")
                keys.add(key.split("run: |\n", 1)[1].split("GITHUB_OUTPUT", 1)[0])
                restore = _step(text, "    - id: gradle-seed-read\n")
                self.assertIn("uses: actions/cache/restore@0057852bfaa89a56745cba8c7296529d2fc39830", restore)
                self.assertIn(f"path: {CACHE_PATH}\n", restore)
                self.assertIn("key: ${{ steps.gradle-seed-key.outputs.key }}", restore)
                self.assertNotIn("restore-keys", text)
                hint = text.split("CODEX_SDK_MODULE_CACHE_RESTORED=true")[0].rsplit("    - ", 1)[1]
                self.assertIn("steps.gradle-seed-read.outputs.cache-hit == 'true'", hint)
                self.assertLess(text.index("id: gradle-seed-read"), text.index("CODEX_SDK_MODULE_CACHE_RESTORED"))
        self.assertEqual(1, len(keys), keys)

    def test_product_workers_restore_exactly_one_entry_with_the_bundle_first(self) -> None:
        for marker in ("    - id: gradle-seed-key\n", "    - id: gradle-seed-read\n"):
            self.assertIn("if: inputs.product-worker == 'true'\n", _step(self.kmp, marker))
        self.assertIn("if: inputs.product-worker != 'true' || steps.gradle-seed-read.outputs.cache-hit != 'true'\n",
                      _step(self.kmp, "    - id: gradle-main-read\n"))
        self.assertLess(self.kmp.index("id: gradle-seed-read"), self.kmp.index("id: gradle-main-read"))
        self.assertIn("  gradle-seed-cache-key:\n    value: ${{ steps.gradle-seed-key.outputs.key }}\n", self.kmp)

    def test_every_worker_that_seeds_restores_the_bundle(self) -> None:
        workers = sorted((REPOSITORY / ".github/actions").glob("sdk-*-worker/action.yml"))
        workers += [REPOSITORY / ".github/actions" / name / "action.yml"
                    for name in ("sdk-native-prepare", "run-runtime-product-phase")]
        self.assertGreaterEqual(len(workers), 15)
        for action in workers:
            text = action.read_text(encoding="utf-8")
            with self.subTest(worker=action.parent.name):
                if "uses: ./.github/actions/setup-kmp" in text:
                    call = text.split("uses: ./.github/actions/setup-kmp", 1)[1].split("\n    - ", 1)[0]
                    self.assertIn("product-worker: 'true'", call)
                elif action.parent.name == "sdk-native-package-worker":
                    self.assertNotIn("setup-java", text)  # Packages imported bytes; runs no Gradle.
                else:
                    self.assertIn(action.relative_to(REPOSITORY).as_posix(), SEED_SITES)

    def test_warmer_saves_both_entries_from_one_clean_online_seed(self) -> None:
        lookup = _step(self.warmer, "      - id: existing-seed\n")
        self.assertIn("key: ${{ steps.kmp.outputs.gradle-seed-cache-key }}\n", lookup)
        self.assertIn("lookup-only: true", lookup)
        resolve = _step(self.warmer, "      - name: Resolve the pinned build dependencies with strict verification\n")
        order = [resolve.index(text) for text in (
            'rm -rf "$HOME/.gradle/caches/modules-2"', "unset CODEX_SDK_MODULE_CACHE_RESTORED",
            'if [ -e "$HOME/.gradle/caches/modules-2" ]; then', "seed_sdk_gradle_dependencies(root")]
        self.assertEqual(sorted(order), order)
        # Every lookup whose miss leads to a save must also lead to a fresh seed.
        main = "env.KEEP_MAIN == 'true' && steps.existing.outputs.cache-hit != 'true'"
        bundle = "steps.existing-seed.outputs.cache-hit != 'true'"
        self.assertIn(f"        if: ({main}) || {bundle}\n", resolve)
        saves = [step for step in self.warmer.split("\n      - ") if "uses: actions/cache/save@" in step]
        self.assertEqual([(main, "gradle-main-cache-key"), (bundle, "gradle-seed-cache-key")],
                         [(re.match(r"if: (.*)", step)[1], re.search(r"outputs\.(gradle-\S+)", step)[1])
                          for step in saves])
        self.assertIn("""    continue-on-error: ${{ !contains(fromJSON('["ubuntu-24.04", "macos-26"]'), matrix.image) }}\n""",
                      self.warmer)  # The two images campaigns depend on still fail the run.
        self.assertIn("""KEEP_MAIN: ${{ contains(fromJSON('["ubuntu-24.04", "macos-26"]'), matrix.image) }}""", self.warmer)

    def test_no_prefix_restore_at_either_restore_site_or_in_the_warmer(self) -> None:
        for text in (self.kmp, self.validation, self.warmer):
            self.assertNotIn("restore-keys", text)

    def test_warm_is_one_strict_resolution_from_a_clean_home_and_builds_nothing(self) -> None:
        self.assertIn("seed_sdk_gradle_dependencies(", self.warmer)
        self.assertIn('if [ -e "$HOME/.gradle/caches/modules-2" ]; then', self.warmer)
        self.assertIn("product-worker: 'true'", self.warmer)
        self.assertIn("cache-read-only: 'true'", self.warmer)
        self.assertNotIn("~/.konan", self.warmer)
        for forbidden in ("./gradlew ", "--offline", "xcodebuild", "cargo ", "swift "):
            self.assertNotIn(forbidden, self.warmer)
        bootstrap = (REPOSITORY / "ci/products/gradle_bootstrap.py").read_text(encoding="utf-8")
        seed = bootstrap.split("def seed_sdk_gradle_dependencies(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn('"--dependency-verification=strict"', seed)
        self.assertIn("SDK seed requires metadata verification", seed)

    def test_runners_cover_every_product_worker_image(self) -> None:
        self.assertIn("        image: [ubuntu-24.04, ubuntu-24.04-arm, macos-26, macos-26-intel, windows-2025]\n",
                      self.warmer)
        self.assertIn("    runs-on: ${{ matrix.image }}\n", self.warmer)

    def test_every_action_is_pinned_to_a_sha_already_used_by_existing_jobs(self) -> None:
        existing = "\n".join(
            path.read_text(encoding="utf-8")
            for path in sorted((REPOSITORY / ".github").rglob("*.yml"))
            if path != WARMER
        )
        pins = SHA.findall(self.warmer)
        self.assertEqual(
            {"actions/checkout", "actions/cache/restore", "actions/cache/save"},
            {name for name, _ in pins},
        )
        for name, ref in pins:
            with self.subTest(action=name):
                self.assertRegex(ref, r"^[0-9a-f]{40}$")
                repository = "/".join(name.split("/")[:2])
                self.assertIn(f"{repository}", existing)
                self.assertIn(f"@{ref}", existing)

    def test_warmer_is_registered_control_only_outside_every_phase_inventory(self) -> None:
        self.assertEqual(set(), selection._classify(WARMER_PATH))
        self.assertTrue(selection._is_control_only(WARMER_PATH))
        self.assertEqual(frozenset(), selection._inventory_owners(WARMER_PATH))
        for instance in sorted(selection.ALL_INSTANCES, key=repr):
            self.assertNotIn(WARMER_PATH, selection.phase_inventory_paths((WARMER_PATH,), instance))

    def test_warmer_is_not_in_the_reviewed_reusable_workflow_closure(self) -> None:
        # Nothing calls it, so it never enters .reuse/workflow-publication.json.
        for path in sorted((REPOSITORY / ".github").rglob("*.yml")):
            self.assertNotIn("workflows/cache-warm.yml", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
