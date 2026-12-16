import contextlib
import hashlib
from http.client import IncompleteRead
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
import urllib.error
import zipfile
from unittest import mock

from ci.products import toolchain_capture_bootstrap as bootstrap
from ci.products.inventory import sha256_file
from ci.products.toolchain_capture_bootstrap import prepare


def _provision_probe(command, *, check, env):
    assert check is True
    assert command[3] == "-Xcheck-dependencies"
    assert Path(command[4]).read_text(encoding="utf-8") == "fun main() = Unit\n"
    assert command[5] == "-output"
    assert Path(command[6]).parent == Path(command[4]).parent
    (Path(env["KONAN_DATA_DIR"]) / "dependencies").mkdir()


class CaptureBootstrapTest(unittest.TestCase):
    def test_windows_capture_uses_pinned_zip_and_dependency_only_launcher(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            plugin = root / "plugin.jar"
            plugin.write_bytes(b"pinned Kotlin plugin")
            archive = root / "native.zip"
            prefix = "kotlin-native-prebuilt-windows-x86_64-2.3.10"
            with zipfile.ZipFile(archive, "w") as target:
                for relative, data in (
                    ("bin/konanc.bat", b"@echo off\r\n"),
                    ("konan/compiler.fingerprint", b"1234567890abcdef"),
                    ("konan/konan.properties", b"dependenciesUrl=https://download.jetbrains.com/kotlin/native\n"),
                    ("konan/lib/kotlin-native-compiler-embeddable.jar", b"compiler"),
                ):
                    target.writestr(f"{prefix}/{relative}", data)
            plugin_name = "kotlin-gradle-plugin-2.3.10-gradle813.jar"
            archive_name = "kotlin-native-prebuilt-2.3.10-windows-x86_64.zip"
            metadata = (
                "<verification-metadata><components><component>"
                f'<artifact name="{plugin_name}"><sha256 value="{sha256_file(plugin)[7:]}"/></artifact>'
                f'<artifact name="{archive_name}"><sha256 value="{sha256_file(archive)[7:]}"/></artifact>'
                "</component></components></verification-metadata>"
            ).encode()
            authorities = {
                "gradle/libs.versions.toml": b'[versions]\nkotlin = "2.3.10"\n',
                "runtime/gradle/verification-metadata.xml": metadata,
            }
            with mock.patch.dict(os.environ, {"RUNNER_OS": "Windows", "RUNNER_ARCH": "X64"}), \
                    mock.patch("ci.products.toolchain_capture_bootstrap.git_regular_blob_bytes",
                               side_effect=lambda _, __, path, *, max_bytes: authorities[path]), \
                    mock.patch("ci.products.toolchain_capture_bootstrap.subprocess.run",
                               side_effect=_provision_probe) as run:
                paths = prepare(root, "a" * 40, "windows-x64", root / "out", root / "konan",
                                plugin_source=plugin, archive_source=archive)
            self.assertEqual(archive_name, Path(paths["archive"]).name)
            self.assertEqual("mingw_x64", paths["konanTarget"])
            self.assertEqual((str(Path(paths["compiler"]) / "bin/konanc.bat"),
                              "-target", "mingw_x64", "-Xcheck-dependencies"),
                             run.call_args.args[0][:4])
            self.assertTrue(run.call_args.kwargs["check"])

    def test_pinned_inputs_precede_dependency_only_compiler_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            plugin = root / "plugin.jar"
            plugin.write_bytes(b"pinned Kotlin plugin")
            archive = root / "native.tar.gz"
            prefix = "kotlin-native-prebuilt-linux-x86_64-2.3.10"
            with tarfile.open(archive, "w:gz") as target:
                for relative, data in (
                    ("bin/konanc", b"#!/bin/sh\n"),
                    ("konan/compiler.fingerprint", b"1234567890abcdef"),
                    ("konan/konan.properties", b"dependenciesUrl=https://download.jetbrains.com/kotlin/native\n"),
                    ("konan/lib/kotlin-native-compiler-embeddable.jar", b"compiler"),
                ):
                    entry = tarfile.TarInfo(f"{prefix}/{relative}")
                    entry.size = len(data)
                    entry.mode = 0o755 if relative == "bin/konanc" else 0o644
                    target.addfile(entry, io.BytesIO(data))
            plugin_name = "kotlin-gradle-plugin-2.3.10-gradle813.jar"
            archive_name = "kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz"
            metadata = (
                "<verification-metadata><components><component>"
                f'<artifact name="{plugin_name}"><sha256 value="{sha256_file(plugin)[7:]}"/></artifact>'
                f'<artifact name="{archive_name}"><sha256 value="{sha256_file(archive)[7:]}"/></artifact>'
                "</component></components></verification-metadata>"
            ).encode()
            authorities = {
                "gradle/libs.versions.toml": b'[versions]\nkotlin = "2.3.10"\n',
                "runtime/gradle/verification-metadata.xml": metadata,
            }
            output = root / "out"
            konan = root / "konan"
            with mock.patch.dict(os.environ, {"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64"}), \
                    mock.patch("ci.products.toolchain_capture_bootstrap.git_regular_blob_bytes",
                               side_effect=lambda _, __, path, *, max_bytes: authorities[path]), \
                    mock.patch("ci.products.toolchain_capture_bootstrap.subprocess.run",
                               side_effect=_provision_probe) as run:
                paths = prepare(root, "a" * 40, "linux-x64", output, konan,
                                plugin_source=plugin, archive_source=archive)
                self.assertEqual(archive_name, Path(paths["archive"]).name)
                self.assertEqual(plugin_name, Path(paths["plugin"]).name)
                self.assertTrue(Path(paths["compiler"]).joinpath("bin/konanc").is_file())
                command = run.call_args.args[0]
                self.assertEqual((str(Path(paths["compiler"]) / "bin/konanc"),
                                  "-target", "linux_x64", "-Xcheck-dependencies"), command[:4])
                self.assertEqual(str(konan), run.call_args.kwargs["env"]["KONAN_DATA_DIR"])
                self.assertTrue(run.call_args.kwargs["check"])

                run.side_effect = lambda *_args, **_kwargs: None
                with self.assertRaisesRegex(ValueError, "dependency root.*missing or unsafe"):
                    prepare(root, "a" * 40, "linux-x64", root / "empty-deps",
                            root / "empty-konan", plugin_source=plugin, archive_source=archive)

                tampered = root / "tampered.tar.gz"
                tampered.write_bytes(archive.read_bytes() + b"x")
                with self.assertRaisesRegex(ValueError, "Git-pinned SHA-256"):
                    prepare(root, "a" * 40, "linux-x64", root / "rejected", root / "rejected-konan",
                            plugin_source=plugin, archive_source=tampered)
                self.assertFalse((root / "rejected-konan" / prefix).exists())

                linked = root / "linked-konan"
                linked.mkdir()
                actual_dependencies = root / "actual-dependencies"
                actual_dependencies.mkdir()
                try:
                    (linked / "dependencies").symlink_to(actual_dependencies, target_is_directory=True)
                except (OSError, NotImplementedError):
                    self.skipTest("Directory symlinks are unavailable on this host")
                with self.assertRaisesRegex(ValueError, "dependency root.*unsafe"):
                    prepare(root, "a" * 40, "linux-x64", root / "linked-rejected", linked,
                            plugin_source=plugin, archive_source=archive)
                self.assertFalse((linked / prefix).exists())

                redirected = root / "redirected-konan"
                redirected.symlink_to(root / "actual-konan", target_is_directory=True)
                with self.assertRaisesRegex(ValueError, "data path.*unsafe"):
                    prepare(root, "a" * 40, "linux-x64", root / "ancestor-rejected",
                            redirected / "nested", plugin_source=plugin, archive_source=archive)
                self.assertFalse((root / "actual-konan").exists())


CENTRAL_URL = bootstrap.MAVEN + "/kotlin-native-prebuilt/2.3.10/kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz"
MIRROR_URL = ("https://maven-central.storage-download.googleapis.com/maven2/org/jetbrains/kotlin/"
              "kotlin-native-prebuilt/2.3.10/kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz")
PINNED = b"pinned Kotlin/Native archive bytes"
PINNED_SHA256 = "sha256:" + hashlib.sha256(PINNED).hexdigest()


class _Response(io.BytesIO):
    status = 200


class _Truncated(io.BytesIO):
    status = 200

    def read(self, *_args):
        raise IncompleteRead(b"pinned", 100)


def _refused(url, code):
    return urllib.error.HTTPError(url, code, "refused", {}, None)


class OfficialFetchTest(unittest.TestCase):
    """S84 runtime-linux-x64: one Maven Central 429 must not stop a Runtime worker."""

    def fetch(self, outcomes, *, clock=None):
        calls, sleeps = [], []

        def opener(url, timeout):
            self.assertEqual(120, timeout)
            calls.append(url)
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        destination = Path(directory.name) / "archive.tar.gz"
        stderr = io.StringIO()
        with mock.patch.object(bootstrap, "urlopen", side_effect=opener), \
                mock.patch.object(bootstrap, "_sleep", side_effect=sleeps.append), \
                mock.patch.object(bootstrap, "_monotonic", side_effect=clock or (lambda: 0.0)), \
                contextlib.redirect_stderr(stderr):
            try:
                bootstrap._pinned_file(CENTRAL_URL, destination, PINNED_SHA256, None)
                error = None
            except ValueError as raised:
                error = raised
            except urllib.error.HTTPError as raised:
                error = raised
        return calls, sleeps, destination, stderr.getvalue(), error

    def test_healthy_fetch_reads_central_only(self):
        calls, sleeps, destination, log, error = self.fetch([_Response(PINNED)])
        self.assertIsNone(error)
        self.assertEqual([CENTRAL_URL], calls)
        self.assertEqual([], sleeps)
        self.assertEqual(PINNED, destination.read_bytes())
        self.assertEqual("", log)

    def test_central_throttle_reads_the_mirror_at_once(self):
        calls, sleeps, destination, log, error = self.fetch([_refused(CENTRAL_URL, 429), _Response(PINNED)])
        self.assertIsNone(error)
        self.assertEqual([CENTRAL_URL, MIRROR_URL], calls)
        self.assertEqual([], sleeps)
        self.assertEqual(PINNED, destination.read_bytes())
        self.assertIn("toolchain-bootstrap: repo.maven.apache.org refused "
                      "kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz (attempt 1/9): HTTP 429", log)

    def test_both_refusing_waits_then_retries_central_first(self):
        calls, sleeps, destination, log, error = self.fetch([
            _refused(CENTRAL_URL, 429), _refused(MIRROR_URL, 503),
            urllib.error.URLError(TimeoutError("timed out")), _refused(MIRROR_URL, 404),
            _Response(PINNED)])
        self.assertIsNone(error)
        self.assertEqual([CENTRAL_URL, MIRROR_URL] * 2 + [CENTRAL_URL], calls)
        self.assertEqual([30, 60], sleeps)
        self.assertEqual(PINNED, destination.read_bytes())
        self.assertIn("retrying kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz in 30s", log)

    def test_truncated_transfer_leaves_no_partial_bytes_and_retries(self):
        calls, sleeps, destination, _log, error = self.fetch([_Truncated(), _Response(PINNED)])
        self.assertIsNone(error)
        self.assertEqual([CENTRAL_URL, MIRROR_URL], calls)
        self.assertEqual(PINNED, destination.read_bytes())

    def test_missing_central_artifact_is_never_retried(self):
        calls, sleeps, destination, _log, error = self.fetch([_refused(CENTRAL_URL, 404)])
        self.assertIsInstance(error, urllib.error.HTTPError)
        error.close()
        self.assertEqual([CENTRAL_URL], calls)
        self.assertEqual([], sleeps)
        self.assertFalse(destination.exists())

    def test_mirror_bytes_are_still_checked_against_the_pin(self):
        calls, _sleeps, destination, _log, error = self.fetch([_refused(CENTRAL_URL, 429), _Response(PINNED + b"x")])
        self.assertRegex(str(error), "Git-pinned SHA-256")
        self.assertEqual([CENTRAL_URL, MIRROR_URL], calls)

    def test_persistent_refusal_stops_within_the_deadline(self):
        outcomes = [_refused(CENTRAL_URL, 429) for _ in range(2 * (len(bootstrap._REFUSAL_DELAYS) + 1))]
        calls, sleeps, destination, _log, error = self.fetch(outcomes)
        self.assertRegex(str(error), "refused kotlin-native-prebuilt-2.3.10-linux-x86_64.tar.gz on every attempt")
        self.assertEqual(list(bootstrap._REFUSAL_DELAYS), sleeps)
        self.assertEqual(2 * (len(bootstrap._REFUSAL_DELAYS) + 1), len(calls))
        self.assertLessEqual(sum(sleeps), bootstrap._REFUSAL_DEADLINE_SECONDS)
        self.assertFalse(destination.exists())

    def test_deadline_cuts_the_schedule_short(self):
        clock = iter([0.0, 0.0, 1790.0])
        outcomes = [_refused(CENTRAL_URL, 429) for _ in range(4)]
        calls, sleeps, _destination, _log, error = self.fetch(outcomes, clock=lambda: next(clock))
        self.assertRegex(str(error), "on every attempt")
        self.assertEqual([30], sleeps)
        self.assertEqual(4, len(calls))

    def test_only_maven_central_urls_are_fetched(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(bootstrap, "urlopen") as opener:
            with self.assertRaisesRegex(ValueError, "must be a Maven Central URL"):
                bootstrap._pinned_file("https://example.invalid/x.tar.gz", Path(directory) / "x",
                                       PINNED_SHA256, None)
            opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
