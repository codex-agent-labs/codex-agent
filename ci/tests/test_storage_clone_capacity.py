"""Phase 9.1 storage controls: clone-first copies, fallback, retirement and headroom.

Clones and preflights are capacity controls only; every test checks that exact
bytes, modes and source/destination guards are unchanged by the chosen path.
"""
import errno
import io
import json
import os
from contextlib import nullcontext, redirect_stderr
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_reference_transport as transport
from runtime_reference_transport import _copy_exact, measured, count
from products import inventory, restore
from products.inventory import publish_regular_tree as byte_publish_regular_tree
from products.inventory import regular_file_inventory, sha256_bytes
from products.restore import (
    clone_publish_regular_tree as publish_regular_tree, clone_snapshot_regular_tree as snapshot_regular_tree,
)

CLONES = restore._native_clone_operation() is not None and transport.native_clone_capable(tempfile.gettempdir())


def _unsupported(*_args):
    raise OSError(errno.ENOTSUP, "fixture: clone unsupported")


def _counted(function, *args, **kwargs):
    """Run under one measurement and return its inclusive counters."""
    holder = {}

    @measured
    def operation():
        holder["result"] = function(*args, **kwargs)
        holder["counters"] = transport._MEASUREMENTS.get()[-1]

    with mock.patch.dict(os.environ, {"CODEX_AGENT_THROUGHPUT_TRACE": "1"}), redirect_stderr(io.StringIO()):
        operation()
    return holder["counters"]


class StorageTreeTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="storage-clone-test-")).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.source = self.root / "source"
        (self.source / "nested").mkdir(parents=True)
        (self.source / "large.bin").write_bytes(os.urandom(3 * 1024 * 1024 + 17))
        (self.source / "nested/tool").write_bytes(b"#!/bin/sh\n")
        (self.source / "nested/tool").chmod(0o755)
        (self.source / "nested/private").write_bytes(b"private")
        (self.source / "nested/private").chmod(0o600)

    def _modes(self, root):
        return {str(path.relative_to(root)): stat.S_IMODE(path.stat().st_mode)
                for path in sorted(root.rglob("*")) if path.is_file()}

    def _assert_independent(self, destination):
        self.assertEqual(regular_file_inventory(self.source), regular_file_inventory(destination))
        self.assertEqual(self._modes(self.source), self._modes(destination))
        for path in destination.rglob("*"):
            if path.is_file():
                original = self.source / path.relative_to(destination)
                self.assertEqual(1, path.stat().st_nlink)
                self.assertNotEqual(original.stat().st_ino, path.stat().st_ino)
        before = regular_file_inventory(self.source)
        target = destination / "large.bin"
        target.chmod(0o600)
        with target.open("r+b") as handle:
            handle.write(b"mutated")
        self.assertEqual(before, regular_file_inventory(self.source))

    @unittest.skipUnless(CLONES, "native clones unavailable on this volume")
    def test_snapshot_clones_from_creation_and_isolates_writes(self):
        destination = self.root / "snapshot"
        counters = _counted(snapshot_regular_tree, self.source, destination)
        self.assertEqual(3, counters.get("treeCloneFiles"))
        self.assertNotIn("treeCopyBytes", counters)
        self._assert_independent(destination)

    def test_unsupported_clone_uses_verified_byte_copy_with_same_result(self):
        destination = self.root / "fallback"
        with mock.patch.object(restore, "_native_clone_operation", return_value=_unsupported):
            counters = _counted(snapshot_regular_tree, self.source, destination)
        self.assertEqual(3, counters.get("treeCopyFiles"))
        self.assertEqual(3, counters.get("cloneFallbacks"))
        self.assertNotIn("treeCloneFiles", counters)
        self._assert_independent(destination)

    def test_platform_without_clones_uses_byte_copy(self):
        destination = self.root / "portable"
        with mock.patch.object(restore, "_native_clone_operation", return_value=None):
            counters = _counted(publish_regular_tree, self.source, destination,
                                expected_inventory=regular_file_inventory(self.source))
        # Delegates to the unchanged inventory byte-copy publisher.
        self.assertNotIn("treeCloneFiles", counters)
        self._assert_independent(destination)

    def test_clone_publication_equals_byte_publication(self):
        inventory_rows = regular_file_inventory(self.source)
        publish_regular_tree(self.source, self.root / "cloned", expected_inventory=inventory_rows)
        byte_publish_regular_tree(self.source, self.root / "copied", expected_inventory=inventory_rows)
        self.assertEqual(regular_file_inventory(self.root / "copied"), regular_file_inventory(self.root / "cloned"))
        self.assertEqual(self._modes(self.root / "copied"), self._modes(self.root / "cloned"))
        with self.assertRaisesRegex(ValueError, "must not exist"):
            publish_regular_tree(self.source, self.root / "cloned")
        with self.assertRaisesRegex(ValueError, "overlap"):
            publish_regular_tree(self.source, self.source / "inside")

    def test_integrity_and_permission_errors_are_not_fallbacks(self):
        for code in (errno.EIO, errno.EACCES, errno.ENOSPC, errno.EEXIST):
            def failing(*_args, code=code):
                raise OSError(code, "fixture failure")
            with self.subTest(code=code), \
                    mock.patch.object(restore, "_native_clone_operation", return_value=failing), \
                    self.assertRaises(OSError) as raised:
                snapshot_regular_tree(self.source, self.root / f"failed-{code}")
            self.assertEqual(code, raised.exception.errno)

    def test_aliasing_clone_is_rejected(self):
        def hardlink(source, parent, name, _mode):
            inode = os.fstat(source).st_ino
            path = next(path for path in self.source.rglob("*") if path.stat().st_ino == inode)
            os.link(path, name, dst_dir_fd=parent)
        with mock.patch.object(restore, "_native_clone_operation", return_value=hardlink), \
                self.assertRaisesRegex(ValueError, "not an independent regular file|source changed"):
            # A hardlink alias also bumps the source ctime; either guard must refuse it.
            snapshot_regular_tree(self.source, self.root / "aliased")
        # With an unchanged source identity the alias itself is still rejected.
        def same_identity_alias(source, parent, name, _mode):
            hardlink(source, parent, name, _mode)
        descriptor, metadata = inventory._open_regular_file(self.source / "large.bin", "fixture")
        parent = os.open(self.root, os.O_RDONLY)
        try:
            with mock.patch.object(restore, "_native_clone_operation", return_value=same_identity_alias), \
                    mock.patch.object(restore, "_stat_identity", return_value=(0,)), \
                    self.assertRaisesRegex(ValueError, "not an independent regular file"):
                restore._clone_regular_file(descriptor, metadata, parent, "alias.bin", 0o600)
        finally:
            os.close(parent)
            os.close(descriptor)

    @unittest.skipUnless(CLONES, "native clones unavailable on this volume")
    def test_source_mutation_during_clone_is_rejected(self):
        real = restore._native_clone_operation()

        def mutating(source, parent, name, mode):
            real(source, parent, name, mode)
            if name == "large.bin":
                with (self.source / "large.bin").open("ab") as handle:
                    handle.write(b"late")
        with mock.patch.object(restore, "_native_clone_operation", return_value=mutating), \
                self.assertRaisesRegex(ValueError, "changed"):
            snapshot_regular_tree(self.source, self.root / "mutated")

    def test_symlink_and_pinned_inventory_guards_remain(self):
        (self.source / "link").symlink_to("large.bin")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            snapshot_regular_tree(self.source, self.root / "symlinked")
        (self.source / "link").unlink()
        wrong = [dict(row, sha256=sha256_bytes(b"other")) if row["relativePath"] == "large.bin" else row
                 for row in regular_file_inventory(self.source)]
        with self.assertRaisesRegex(ValueError, "pinned inventory"):
            publish_regular_tree(self.source, self.root / "pinned", expected_inventory=wrong)
        self.assertFalse((self.root / "pinned").exists())

    def test_hardlinked_source_yields_independent_copy(self):
        os.link(self.source / "nested/private", self.root / "outside-alias")
        destination = self.root / "from-hardlink"
        snapshot_regular_tree(self.source, destination)
        self.assertEqual(1, (destination / "nested/private").stat().st_nlink)
        self.assertEqual(b"private", (destination / "nested/private").read_bytes())


class StorageFileTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="storage-file-test-")).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.payload = os.urandom(2 * 1024 * 1024 + 5)
        self.source = self.root / "source.bin"
        self.source.write_bytes(self.payload)
        self.record = {"bytes": len(self.payload), "sha256": sha256_bytes(self.payload)}

    def test_copy_exact_clone_and_fallback_are_identical(self):
        expected_mode = transport._created_file_mode()
        results = {}
        for name, operation in (("native", None), ("fallback", _unsupported)):
            target = self.root / name / "copy.bin"
            patcher = (mock.patch.object(restore, "_native_clone_operation", return_value=operation)
                       if operation is not None else nullcontext())
            with patcher:
                results[name] = _counted(_copy_exact, self.source, target, self.record)
            self.assertEqual(self.payload, target.read_bytes())
            self.assertEqual(expected_mode, stat.S_IMODE(target.stat().st_mode))
            self.assertEqual(1, target.stat().st_nlink)
            self.assertNotEqual(self.source.stat().st_ino, target.stat().st_ino)
        self.assertEqual(1, results["fallback"].get("verifiedCopies"))
        if CLONES:
            self.assertEqual({"verifiedCloneBytes": len(self.payload), "verifiedClones": 1}, results["native"])

    def test_copy_exact_directory_descriptor_mode_and_digest_gate(self):
        parent = self.root / "cache"
        parent.mkdir()
        descriptor = os.open(parent, os.O_RDONLY)
        try:
            _copy_exact(self.source, parent / "member", self.record, destination_directory=descriptor)
            with self.assertRaisesRegex(ValueError, "digest differs"):
                _copy_exact(self.source, parent / "wrong", {**self.record, "sha256": sha256_bytes(b"x")},
                            destination_directory=descriptor)
            with self.assertRaises(FileExistsError):
                _copy_exact(self.source, parent / "member", self.record, destination_directory=descriptor)
        finally:
            os.close(descriptor)
        self.assertEqual(0o600, stat.S_IMODE((parent / "member").stat().st_mode))
        self.assertEqual(self.payload, (parent / "member").read_bytes())

    def test_inventory_module_is_unchanged_phase_input(self):
        # inventory.py is a phase input for 53 product phases: clone-first
        # storage must stay opt-in through products.restore only.
        self.assertFalse(hasattr(inventory, "_native_clone_operation"))
        self.assertFalse(hasattr(inventory, "_clone_regular_file"))

    def test_restore_object_snapshot_clone_and_fallback(self):
        for name, operation in (("native", None), ("fallback", _unsupported)):
            target = self.root / f"{name}.zip"
            if operation is None:
                identity = restore._snapshot_archive(self.source, target)
            else:
                with mock.patch.object(restore, "_native_clone_operation", return_value=operation):
                    identity = restore._snapshot_archive(self.source, target)
            self.assertEqual(self.record, identity)
            self.assertEqual(self.payload, target.read_bytes())
            self.assertEqual(0o600, stat.S_IMODE(target.stat().st_mode))
            with self.assertRaises(FileExistsError):
                restore._snapshot_archive(self.source, target)


class HeadroomTest(unittest.TestCase):
    PACKAGE = 19_941_206_953  # authenticated P upload size in run 44833963449

    def test_budget_reproduces_observed_byte_copy_peak_and_covers_simulator(self):
        device_copy = transport.sdk_ios_worker_required_free_bytes(
            "ios-arm64", package_archive_bytes=self.PACKAGE, clones=False)
        # Without clones the measured budget exceeds the 88.47e9 free at the
        # failing context's start, so the worker would have refused up front.
        self.assertGreater(device_copy, 88_465_334_272)
        self.assertGreater(device_copy - transport._HEADROOM_RESERVE, 85_672_030_208)
        for target in ("ios-arm64", "ios-simulator-arm64"):
            cloned = transport.sdk_ios_worker_required_free_bytes(
                target, package_archive_bytes=self.PACKAGE, binary_archive_bytes=4 * 10**9, clones=True)
            copied = transport.sdk_ios_worker_required_free_bytes(
                target, package_archive_bytes=self.PACKAGE, binary_archive_bytes=4 * 10**9, clones=False)
            self.assertLess(cloned, copied)
        self.assertGreaterEqual(
            transport.sdk_ios_worker_required_free_bytes("ios-simulator-arm64", package_archive_bytes=self.PACKAGE,
                                                         binary_archive_bytes=8 * 10**9, clones=True),
            transport.sdk_ios_worker_required_free_bytes("ios-arm64", package_archive_bytes=self.PACKAGE,
                                                         binary_archive_bytes=8 * 10**9, clones=True))
        with self.assertRaisesRegex(ValueError, "exact iOS validation target"):
            transport.sdk_ios_worker_required_free_bytes("macos", package_archive_bytes=1, clones=True)

    def test_preflight_refuses_before_expensive_work_and_reports_measurement(self):
        expensive = mock.Mock()
        output = io.StringIO()
        usage = mock.Mock(free=2_793_304_064)
        with mock.patch.object(transport.shutil, "disk_usage", return_value=usage), redirect_stderr(output):
            with self.assertRaisesRegex(ValueError, "Insufficient free space for ios-validation.*Refusing"):
                transport.require_volume_headroom(tempfile.gettempdir(), 80 * 1024**3, stage="ios-validation")
                expensive()
        expensive.assert_not_called()
        record = json.loads(output.getvalue().strip().removeprefix("volume-headroom "))
        self.assertEqual({"stage": "ios-validation", "freeBytes": 2_793_304_064,
                          "requiredFreeBytes": 80 * 1024**3, "sufficient": False},
                         {key: record[key] for key in ("stage", "freeBytes", "requiredFreeBytes", "sufficient")})
        with mock.patch.object(transport.shutil, "disk_usage", return_value=mock.Mock(free=90 * 1024**3)), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(90 * 1024**3, transport.require_volume_headroom(
                tempfile.gettempdir(), 80 * 1024**3, stage="ios-validation"))

    def test_worker_and_capture_preflights_choose_clone_or_copy_budget(self):
        roots = [tempfile.gettempdir(), tempfile.gettempdir()]
        seen = []

        def record(root, required, *, stage):
            seen.append((stage, required))
            return 1
        with mock.patch.object(transport, "require_volume_headroom", side_effect=record):
            with mock.patch.object(transport, "native_clone_capable", return_value=True):
                transport.sdk_ios_worker_preflight("ios-simulator-arm64", roots)
                transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="package")
            with mock.patch.object(transport, "native_clone_capable", return_value=False):
                transport.sdk_ios_worker_preflight("ios-simulator-arm64", roots)
                transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="package")
        self.assertEqual(["sdk-ios-validation-ios-simulator-arm64", "apple-package-capture",
                          "sdk-ios-validation-ios-simulator-arm64-byte-copy", "apple-package-capture-byte-copy"],
                         [stage for stage, _ in seen])
        self.assertLess(seen[0][1], seen[2][1])
        self.assertEqual(2 * self.PACKAGE + transport._HEADROOM_RESERVE, seen[1][1])
        self.assertEqual(4 * self.PACKAGE + transport._HEADROOM_RESERVE, seen[3][1])
        with self.assertRaisesRegex(ValueError, "existing workspace"):
            transport.sdk_ios_worker_preflight("ios-arm64", [Path(tempfile.gettempdir()) / "missing-p91"])

    def test_compact_capture_budgets_only_the_archive_regardless_of_clones(self):
        roots = [tempfile.gettempdir(), tempfile.gettempdir()]
        seen = []

        def record(root, required, *, stage):
            seen.append((stage, required))
            return 1
        with mock.patch.object(transport, "require_volume_headroom", side_effect=record):
            for clones in (True, False):
                with mock.patch.object(transport, "native_clone_capable", return_value=clones):
                    transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="binary",
                                                      compact=True)
        self.assertEqual([("apple-binary-compact-capture", 2 * self.PACKAGE + transport._HEADROOM_RESERVE)] * 2,
                         seen)
        with self.assertRaisesRegex(ValueError, "boolean"):
            transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="binary", compact=1)

    def test_held_capture_budgets_archive_snapshot_and_exact_extraction_regardless_of_clones(self):
        roots = [tempfile.gettempdir(), tempfile.gettempdir()]
        seen = []

        def record(root, required, *, stage):
            seen.append((stage, required))
            return 1
        with mock.patch.object(transport, "require_volume_headroom", side_effect=record):
            for clones in (True, False):
                with mock.patch.object(transport, "native_clone_capable", return_value=clones):
                    transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="package", held=True)
            transport.apple_extraction_preflight(roots[0], 123, phase="package")
        self.assertEqual([("apple-package-held-capture", 2 * self.PACKAGE + transport._HEADROOM_RESERVE)] * 2
                         + [("apple-package-held-extraction", 123 + transport._HEADROOM_RESERVE)], seen)
        # S81 shape: a 56.3 GB Linux collector fits the held 2S budget for the measured 19.94 GB P.
        s81 = 19_941_060_050
        self.assertGreater(56_297_459_712, 2 * s81 + transport._HEADROOM_RESERVE)
        self.assertLess(56_297_459_712, 4 * s81 + transport._HEADROOM_RESERVE)
        for flags in ({"held": 1}, {"compact": True, "held": True}):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "Held|held"):
                transport.apple_capture_preflight(roots[0], roots[1], self.PACKAGE, phase="package", **flags)
        with self.assertRaises(ValueError):
            transport.apple_extraction_preflight(roots[0], -1, phase="package")

    def test_held_verification_budgets_the_measured_s89_linux_work_after_the_archive_is_gone(self):
        root = tempfile.gettempdir()
        seen = []

        def record(path, required, *, stage):
            seen.append((stage, required))
            return 1
        with mock.patch.object(transport, "require_volume_headroom", side_effect=record):
            for clones in (False, True):
                with mock.patch.object(transport, "native_clone_capable", return_value=clones):
                    transport.apple_held_verification_preflight(root, phase="package")
        self.assertEqual([("apple-package-held-verification-byte-copy", 66 * 1024**3),
                          ("apple-package-held-verification", 41 * 1024**3)], seen)
        # S89 sdk-collect-5: 56,291,389,440 B used inside the replay's final comparison, which still had at
        # most both product archives (3,708,723,377 + 3,708,281,334 B) to extract and then only reads.
        self.assertLess(56_291_389_440 + 3_708_723_377 + 3_708_281_334,
                        transport.apple_held_verification_bytes(clones=False))
        required = transport.apple_held_verification_bytes(clones=False) + transport._HEADROOM_RESERVE
        # The S89 collector could not hold it; after the measured reclaim (probe 48824911045, du KiB) it can,
        # even without the iOS-collector-only Android SDK and .NET.
        unused, ios_only = (3833300 + 1405840 + 3629616 + 1399328 + 701440 + 885488 + 470196 + 711004
                            + 813536 + 538932 + 320256) * 1024, (11562136 + 6584580) * 1024
        self.assertLess(56_291_389_440, required)
        self.assertGreaterEqual(56_291_389_440 + unused, required)
        self.assertGreaterEqual(56_291_389_440 + unused + ios_only - required, 19 * 10**9)
        for value in (1, None, "false"):
            with self.subTest(clones=value), self.assertRaises(ValueError):
                transport.apple_held_verification_bytes(clones=value)
        with self.assertRaisesRegex(ValueError, "held"):
            transport.apple_capture_preflight(root, root, self.PACKAGE, phase="package", environ={})

    def test_every_held_admission_check_reclaims_its_own_exact_budget_first(self):
        root, environ, order = tempfile.gettempdir(), {"GITHUB_JOB": "sdk-collect-5"}, []
        with mock.patch.object(transport, "reclaim_hosted_toolchains",
                               side_effect=lambda path, required, *, stage, environ: order.append(
                                   ("reclaim", stage, required, environ))), \
                mock.patch.object(transport, "require_volume_headroom",
                                  side_effect=lambda path, required, *, stage: order.append(("require", stage, required))), \
                mock.patch.object(transport, "native_clone_capable", return_value=False):
            transport.apple_capture_preflight(root, root, self.PACKAGE, phase="package", held=True, environ=environ)
            transport.apple_extraction_preflight(root, 123, phase="package", environ=environ)
            transport.apple_held_verification_preflight(root, phase="package", environ=environ)
        budgets = [("apple-package-held-capture", 2 * self.PACKAGE + transport._HEADROOM_RESERVE),
                   ("apple-package-held-extraction", 123 + transport._HEADROOM_RESERVE),
                   ("apple-package-held-verification-byte-copy", 66 * 1024**3)]
        self.assertEqual([step for stage, required in budgets
                          for step in (("reclaim", stage, required, environ), ("require", stage, required))], order)

    def test_hosted_reclaim_removes_android_and_dotnet_only_on_ios_collectors(self):
        hosted = {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted"}
        unused = list(transport._UNUSED_HOSTED_LINUX_TOOLCHAINS)
        android_dotnet = ["/usr/local/lib/android", "/usr/share/dotnet"]
        self.assertEqual(android_dotnet, list(transport._IOS_COLLECTOR_TOOLCHAINS))
        self.assertFalse(set(android_dotnet) & set(unused))
        cases = [({**hosted, "GITHUB_JOB": job, "SDK_FAMILY": family}, unused + android_dotnet)
                 for job, family in (("sdk-collect-5", "ios-package"), ("sdk-collect-9", "ios-validation"),
                                     ("sdk-collect-10", "ios-metadata"))]
        cases += [({**hosted, "GITHUB_JOB": "sdk-completion"}, unused),
                  ({**hosted, "GITHUB_JOB": "sdk-completion", "SDK_FAMILY": "ios-package"}, unused),
                  ({**hosted, "GITHUB_JOB": "sdk-collect-5", "SDK_FAMILY": "ios-validation"}, unused),
                  ({**hosted, "GITHUB_JOB": "sdk-collect-14", "SDK_FAMILY": "core-metadata"}, unused),
                  (hosted, unused)]
        for environ, removed in cases:
            free = [10]

            def run(command, check):
                self.assertTrue(check)
                free[0] = 1000
            with self.subTest(environ=environ), redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(transport.shutil, "disk_usage",
                                      side_effect=lambda path: mock.Mock(free=free[0])), \
                    mock.patch.object(transport.subprocess, "run", side_effect=run) as remove:
                self.assertEqual(1000, transport.reclaim_hosted_toolchains("/", 100, stage="s",
                                                                                 environ=environ))
                self.assertEqual([mock.call(["sudo", "-n", "rm", "-rf", "--", *removed], check=True)],
                                 remove.call_args_list)
                report = json.loads(err.getvalue().split("hosted-toolchain-reclaim ", 1)[1])
                self.assertEqual({"stage": "s", "job": environ.get("GITHUB_JOB"), "runnerOs": "Linux",
                                  "beforeFreeBytes": 10, "afterFreeBytes": 1000, "requiredFreeBytes": 100,
                                  "reclaimed": True, "removed": removed}, report)
        # Enough space, another runner, a macOS job that is not an iOS job, or no environment: nothing is removed.
        for environ, free_bytes in ((hosted, 100), ({**hosted, "RUNNER_OS": "macOS"}, 10),
                                    ({**hosted, "RUNNER_OS": "macOS", "GITHUB_JOB": "runtime-aggregate"}, 10),
                                    ({**hosted, "RUNNER_OS": "Windows", "GITHUB_JOB": "sdk-collect-5",
                                      "SDK_FAMILY": "ios-package"}, 10),
                                    ({**hosted, "RUNNER_ENVIRONMENT": "self-hosted"}, 10), (None, 10)):
            with self.subTest(environ=environ), redirect_stderr(io.StringIO()), \
                    mock.patch.object(transport.shutil, "disk_usage", return_value=mock.Mock(free=free_bytes)), \
                    mock.patch.object(transport.subprocess, "run") as remove:
                transport.reclaim_hosted_toolchains("/", 100, stage="s", environ=environ)
                remove.assert_not_called()
        for bad in ({"required_bytes": -1, "stage": "s"}, {"required_bytes": 1, "stage": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                transport.reclaim_hosted_toolchains("/", bad["required_bytes"], stage=bad["stage"],
                                                          environ=hosted)

    def test_s95_hosted_reclaim_evicts_hydrated_evidence_last_and_only_while_short(self):
        # S95 sdk-collect-5 (run 49450360981): every toolchain was gone and the held iOS verification still had
        # 66.71e9 of 70.87e9 B. The job's untrusted hydrated-evidence blobs go last, and only while still short.
        import hydrated_evidence
        environ = {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted",
                   "GITHUB_JOB": "sdk-collect-5", "SDK_FAMILY": "ios-package", "RUNNER_TEMP": "/runner/temp"}
        toolchains = list(transport._UNUSED_HOSTED_LINUX_TOOLCHAINS + transport._IOS_COLLECTOR_TOOLCHAINS)
        blobs = Path("/runner/temp/hydrated-evidence/blobs")
        for after_toolchains, evicted, after_eviction, removed, returned in (
                (100, blobs, None, toolchains, 100),             # Toolchains suffice: the cache stays.
                (10, blobs, 1000, toolchains + [str(blobs)], 1000),
                (10, None, None, toolchains, 10)):                # Nothing stored: still short, honestly.
            free, order = [5], []

            def run(command, check):
                order.append("toolchains")
                free[0] = after_toolchains

            def evict(root, environment):
                order.append("evict")
                self.assertEqual(("/", environ), (root, environment))
                if after_eviction is not None:
                    free[0] = after_eviction
                return evicted
            with self.subTest(after_toolchains=after_toolchains, evicted=evicted), \
                    redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(transport.shutil, "disk_usage", side_effect=lambda path: mock.Mock(free=free[0])), \
                    mock.patch.object(transport.subprocess, "run", side_effect=run), \
                    mock.patch.object(hydrated_evidence, "evict", side_effect=evict):
                self.assertEqual(returned, transport.reclaim_hosted_toolchains("/", 100, stage="s", environ=environ))
                self.assertEqual(["toolchains"] + (["evict"] if after_toolchains < 100 else []), order)
                report = json.loads(err.getvalue().split("hosted-toolchain-reclaim ", 1)[1])
                self.assertEqual((5, returned, removed), (report["beforeFreeBytes"], report["afterFreeBytes"],
                                                          report["removed"]))
        # Never outside a hosted runner the reclaim serves, and never when the budget already fits.
        for other, free_bytes in (({**environ, "RUNNER_ENVIRONMENT": "self-hosted"}, 10),
                                  ({**environ, "RUNNER_OS": "Windows"}, 10), (environ, 100)):
            with self.subTest(other=other), redirect_stderr(io.StringIO()), \
                    mock.patch.object(transport.shutil, "disk_usage", return_value=mock.Mock(free=free_bytes)), \
                    mock.patch.object(transport.subprocess, "run"), \
                    mock.patch.object(hydrated_evidence, "evict") as evict:
                transport.reclaim_hosted_toolchains("/", 100, stage="s", environ=other)
                evict.assert_not_called()

    def test_s92_sdk_completion_reclaims_android_and_dotnet_only_after_unused_and_without_retained_consumers(self):
        # S92 decision: in a full requalification no retained consumer is elected, so sdk-completion uses neither
        # Android nor .NET; with one elected, both stay (gradlew with ANDROID_HOME runs while the package is held).
        hosted = {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "RUNNER_ENVIRONMENT": "github-hosted",
                  "GITHUB_JOB": "sdk-completion"}
        none = {"RETAINED_ANDROID": "false", "RETAINED_NODE_JS": "false", "RETAINED_CONSUMERS": "false"}
        self.assertEqual(tuple(none), transport._RETAINED_CONSUMER_FLAGS)
        unused = list(transport._UNUSED_HOSTED_LINUX_TOOLCHAINS)
        android_dotnet = list(transport._IOS_COLLECTOR_TOOLCHAINS)

        def drive(environ, frees, stage="s"):
            free = list(frees)
            with redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(transport.shutil, "disk_usage", side_effect=lambda path: mock.Mock(free=free[0])), \
                    mock.patch.object(transport.subprocess, "run",
                                      side_effect=lambda command, check: free.pop(0)) as remove:
                result = transport.reclaim_hosted_toolchains("/", 100, stage=stage, environ=environ)
            report = json.loads(err.getvalue().split("hosted-toolchain-reclaim ", 1)[1])
            return result, [call.args[0][5:] for call in remove.call_args_list], report["removed"]

        # Still short after the unused toolchains: Android and .NET go next, measured again after each stage.
        self.assertEqual((1000, [unused, android_dotnet], unused + android_dotnet),
                         drive({**hosted, **none}, [10, 50, 1000]))
        # The unused toolchains are enough: Android and .NET stay.
        self.assertEqual((1000, [unused], unused), drive({**hosted, **none}, [10, 1000]))
        # Any elected, missing or unexpected flag keeps them, however short the runner is.
        for flag in none:
            for value in ("true", "", "False", None):
                environ = {**hosted, **none, flag: value}
                if value is None:
                    del environ[flag]
                with self.subTest(flag=flag, value=value):
                    self.assertEqual((50, [unused], unused), drive(environ, [10, 50]))
        # Another job with the same flags never gets the sdk-completion stage.
        for job in ("sdk-collect-14", "runtime-aggregate", "sdk-catalog-x", "sdk-completion-full-reuse", "product-resume"):
            with self.subTest(job=job):
                self.assertEqual((50, [unused], unused), drive({**hosted, **none, "GITHUB_JOB": job}, [10, 50]))
        # S97 full verification runs before the iOS workers when the original package is recovered.
        stage = "apple-package-held-verification-byte-copy"
        for job, options in (
                ("product-resume", {"CODEX_AGENT_COLD_APPLE_WORKSPACE": "true"}),
                ("runtime-aggregate-continuation", {}), ("runtime-signing-prepare-aggregate", {}),
                ("sdk-collect-4", {"SDK_FAMILY": "native-package"}),
                ("sdk-collect-7", {"SDK_FAMILY": "native-validation"}),
                ("sdk-collect-8", {"SDK_FAMILY": "native-metadata"}),
                ("sdk-collect-11", {"SDK_FAMILY": "core-binary"}),
                ("sdk-collect-12", {"SDK_FAMILY": "core-package"}),
                ("sdk-collect-13", {"SDK_FAMILY": "core-validation"})):
            with self.subTest(job=job):
                env = {**hosted, "GITHUB_JOB": job, **options}
                self.assertEqual((1000, [unused, android_dotnet], unused + android_dotnet),
                                 drive(env, [10, 50, 1000], stage))
                self.assertEqual((1000, [unused], unused), drive(env, [10, 1000], stage))
                self.assertEqual((50, [unused], unused), drive(env, [10, 50]))
                if options:
                    self.assertEqual((50, [unused], unused),
                                     drive({**hosted, "GITHUB_JOB": job}, [10, 50], stage))
        # S93: the catalogs never run a consumer, so they free them in the same second stage, whatever the flags say.
        self.assertEqual(frozenset({"sdk-catalog", "sdk-partial-catalog"}), transport._CONSUMERLESS_REPLAY_JOBS)
        for job in sorted(transport._CONSUMERLESS_REPLAY_JOBS):
            catalog = {**hosted, "GITHUB_JOB": job}
            for flags in ({}, none, {"RETAINED_ANDROID": "true", "RETAINED_CONSUMERS": "true"}):
                with self.subTest(job=job, catalog_flags=flags):
                    self.assertEqual((1000, [unused, android_dotnet], unused + android_dotnet),
                                     drive({**catalog, **flags}, [10, 50, 1000]))
                    self.assertEqual((1000, [unused], unused), drive({**catalog, **flags}, [10, 1000]))
        # Off a hosted Linux runner nothing is ever removed.
        self.assertIsNone(transport.reclaim_hosted_toolchains(
            "/", 100, stage="s", environ={**catalog, "RUNNER_ENVIRONMENT": "self-hosted"}))

    def _fake_macos_applications(self, root):
        """The macos-26 20261207.0551 Xcode layout: real apps plus symlinked aliases and the default link."""
        applications = Path(root) / "Applications"
        applications.mkdir()
        for version in ("26.6", "26.5", "26.4.1", "26.0.1"):
            (applications / f"Xcode_{version}.app" / "Contents" / "Developer").mkdir(parents=True)
        for alias, target in (("Xcode_26.6.0.app", "Xcode_26.6.app"), ("Xcode.app", "Xcode_26.6.app"),
                              ("Xcode_26.5.0.app", "Xcode_26.5.app"), ("Xcode_26.4.app", "Xcode_26.4.1.app"),
                              ("Xcode_26.0.app", "Xcode_26.0.1.app")):
            (applications / alias).symlink_to(applications / target)
        return applications

    def test_hosted_macos_reclaim_is_staged_and_keeps_android_and_the_pinned_and_default_xcode(self):
        hosted = {"GITHUB_ACTIONS": "true", "RUNNER_OS": "macOS", "RUNNER_ENVIRONMENT": "github-hosted"}
        ios_jobs = {"sdk-ios-package", "sdk-ios-package-early", "sdk-ios-validation", "sdk-ios-metadata",
                    "sdk-ios-validation-retry-1", "sdk-ios-validation-retry-2",
                    "sdk-ios-metadata-retry-1", "sdk-ios-metadata-retry-2"}
        self.assertEqual(ios_jobs, set(transport._MACOS_IOS_JOBS))
        workflow = (Path(transport.__file__).parents[1] / ".github/workflows/product-validation.yml").read_text()
        for job in ios_jobs - {"sdk-ios-package"}:  # A lost-machine repeat is exactly as short of space (D85).
            self.assertIn(f"\n  {job}:\n", workflow)
        self.assertEqual(("/Users/runner/.dotnet",), transport._UNUSED_HOSTED_MACOS_IOS_TOOLCHAINS)
        with tempfile.TemporaryDirectory() as root:
            applications = self._fake_macos_applications(root)
            pinned = str(applications / "Xcode_26.6.app" / "Contents" / "Developer")
            unused_xcodes = [str(applications / name) for name in (
                "Xcode_26.0.1.app", "Xcode_26.4.1.app", "Xcode_26.5.app", "Xcode_26.0.app", "Xcode_26.4.app",
                "Xcode_26.5.0.app")]
            dotnet = ["/Users/runner/.dotnet"]
            # (environ, free after each removal, expected rm calls, expected free at the end)
            cases = []
            for job in sorted(ios_jobs):
                environ = {**hosted, "GITHUB_JOB": job, "DEVELOPER_DIR": pinned}
                cases.append((environ, [100], [dotnet], 100))                        # .NET is enough: Xcodes stay
                cases.append((environ, [50, 1000], [dotnet, unused_xcodes], 1000))  # still short: unused Xcodes go
            # An unclear pin keeps every Xcode: absent, an alias, outside /Applications, or not a Developer dir.
            for developer in (None, str(applications / "Xcode_26.6.0.app" / "Contents" / "Developer"),
                              "/opt/Xcode_26.6.app/Contents/Developer", str(applications / "Xcode_26.6.app"),
                              str(applications / "Xcode_26.7.app" / "Contents" / "Developer")):
                environ = {**hosted, "GITHUB_JOB": "sdk-ios-validation"}
                if developer is not None:
                    environ["DEVELOPER_DIR"] = developer
                cases.append((environ, [50], [dotnet], 50))
            for environ, frees, calls, final in cases:
                free, sequence = [10], iter(frees)

                def run(command, check):
                    self.assertTrue(check)
                    free[0] = next(sequence)
                with self.subTest(environ=environ, frees=frees), redirect_stderr(io.StringIO()) as err, \
                        mock.patch.object(transport, "_MACOS_APPLICATIONS", applications), \
                        mock.patch.object(transport.shutil, "disk_usage",
                                          side_effect=lambda path: mock.Mock(free=free[0])), \
                        mock.patch.object(transport.subprocess, "run", side_effect=run) as remove:
                    self.assertEqual(final, transport.reclaim_hosted_toolchains("/", 100, stage="s", environ=environ))
                    self.assertEqual([mock.call(["sudo", "-n", "rm", "-rf", "--", *paths], check=True) for paths in calls],
                                     remove.call_args_list)
                    removed = [path for paths in calls for path in paths]
                    report = json.loads(err.getvalue().split("hosted-toolchain-reclaim ", 1)[1])
                    self.assertEqual({"stage": "s", "job": environ["GITHUB_JOB"], "runnerOs": "macOS",
                                      "beforeFreeBytes": 10, "afterFreeBytes": final, "requiredFreeBytes": 100,
                                      "reclaimed": True, "removed": removed}, report)
                for kept in ("Xcode_26.6.app", "Xcode.app", "Xcode_26.6.0.app"):
                    self.assertNotIn(str(applications / kept), removed)
                self.assertFalse(any("Android" in path for path in removed))
            # When the image default is another Xcode than the pin, both stay.
            (applications / "Xcode.app").unlink()
            (applications / "Xcode.app").symlink_to(applications / "Xcode_26.5.app")
            with mock.patch.object(transport, "_MACOS_APPLICATIONS", applications):
                self.assertEqual(tuple(str(applications / name) for name in (
                    "Xcode_26.0.1.app", "Xcode_26.4.1.app", "Xcode_26.0.app", "Xcode_26.4.app")),
                    transport._unused_hosted_xcodes({"DEVELOPER_DIR": pinned}))
            # Enough space: nothing is removed and the Xcode list is not even computed.
            with redirect_stderr(io.StringIO()) as err, \
                    mock.patch.object(transport, "_unused_hosted_xcodes") as xcodes, \
                    mock.patch.object(transport.shutil, "disk_usage", return_value=mock.Mock(free=100)), \
                    mock.patch.object(transport.subprocess, "run") as remove:
                self.assertEqual(100, transport.reclaim_hosted_toolchains("/", 100, stage="s", environ={
                    **hosted, "GITHUB_JOB": "sdk-ios-validation", "DEVELOPER_DIR": pinned}))
                remove.assert_not_called()
                xcodes.assert_not_called()
                report = json.loads(err.getvalue().split("hosted-toolchain-reclaim ", 1)[1])
                self.assertEqual((False, []), (report["reclaimed"], report["removed"]))

    def test_ios_worker_preflight_reclaims_its_own_exact_budget_first(self):
        roots, environ, order = [tempfile.gettempdir(), tempfile.gettempdir()], {"GITHUB_JOB": "sdk-ios-validation"}, []
        with mock.patch.object(transport, "reclaim_hosted_toolchains",
                               side_effect=lambda path, required, *, stage, environ: order.append(
                                   ("reclaim", stage, required, environ))), \
                mock.patch.object(transport, "require_volume_headroom",
                                  side_effect=lambda path, required, *, stage: order.append(("require", stage, required))):
            for clones in (True, False):
                with mock.patch.object(transport, "native_clone_capable", return_value=clones):
                    transport.sdk_ios_worker_preflight("ios-simulator-arm64", roots, environ=environ)
        budgets = [("sdk-ios-validation-ios-simulator-arm64", transport.sdk_ios_worker_required_free_bytes(
                        "ios-simulator-arm64", package_archive_bytes=transport.MEASURED_IOS_PACKAGE_ARCHIVE_BYTES,
                        clones=True)),
                   ("sdk-ios-validation-ios-simulator-arm64-byte-copy", transport.sdk_ios_worker_required_free_bytes(
                        "ios-simulator-arm64", package_archive_bytes=transport.MEASURED_IOS_PACKAGE_ARCHIVE_BYTES,
                        clones=False))]
        self.assertEqual([step for stage, required in budgets
                          for step in (("reclaim", stage, required, environ), ("require", stage, required))], order)

    def test_clone_probe_reports_unsupported_hosts(self):
        with mock.patch.object(restore, "_native_clone_operation", return_value=None):
            self.assertFalse(transport.native_clone_capable(tempfile.gettempdir()))
        with mock.patch.object(restore, "_native_clone_operation", return_value=_unsupported):
            self.assertFalse(transport.native_clone_capable(tempfile.gettempdir()))


if __name__ == "__main__":
    unittest.main()
