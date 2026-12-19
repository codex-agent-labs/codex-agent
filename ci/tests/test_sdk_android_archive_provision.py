"""The Android archive provider publishes only candidate-Git-pinned bytes."""

import hashlib
from http.client import HTTPResponse
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from ci import sdk_android_archive_provision as provider


ROOT = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
ASSET = "codex-app-server-aarch64-unknown-linux-musl"
URL = f"https://github.com/openai/codex/releases/download/rust-v0.149.0/{ASSET}.tar.gz"


class Response(io.BytesIO):
    status = 200

    def __init__(self, payload, url=URL):
        super().__init__(payload)
        self.url = url

    def geturl(self):
        return self.url


class AndroidArchiveProvisionTest(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="android-archive-provider-", dir=ROOT / "build")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repository = self.base / "repository"
        self.repository.mkdir()
        self.plan = self.base / "plan.json"
        self.plan.write_bytes(b"authenticated plan fixture")
        self.destination = self.base / (ASSET + ".tar.gz")
        self.payload = b"original archive fixture"

    def pins(self, *, archive=None, version="0.149.0", binary="b" * 64):
        archive = self.payload if archive is None else archive
        return (f"codexAgent.codexVersion={version}\n"
                f"codexAgent.codexArchiveSha256={hashlib.sha256(archive).hexdigest()}\n"
                f"codexAgent.codexBinarySha256={binary}\n").encode()

    def run_provider(self, *, response=None, pins=None, plan=None):
        received = []
        self.download_urls = received
        def download(url):
            received.append(url)
            return response(url) if callable(response) else Response(self.payload) if response is None else response
        with patch.object(provider.product_reuse, "_validate_plan", return_value={
                "validationCommit": COMMIT, "remoteBuildAuthorized": True}) as validate, \
                patch.object(provider, "git_regular_blob_bytes", return_value=self.pins() if pins is None else pins) as git, \
                patch.object(provider, "_open_archive", side_effect=download):
            result = provider.provision(self.plan if plan is None else plan, self.destination,
                                        repository_root=self.repository)
        self.assertEqual(2, validate.call_count)
        validate.assert_any_call(self.plan if plan is None else plan, self.repository)
        git.assert_called_once_with(self.repository, COMMIT, "gradle.properties", max_bytes=1024 * 1024)
        return result, received

    def test_fixed_url_and_authenticated_git_hash_publish_exact_archive(self):
        result, urls = self.run_provider()
        self.assertEqual([URL], urls)
        self.assertEqual(self.destination, result)
        self.assertEqual(self.payload, result.read_bytes())

    def test_wrong_digest_and_redirect_publish_nothing(self):
        for response in (Response(b"wrong bytes"), Response(self.payload, "http://github.com/not-tls")):
            with self.subTest(response=response.geturl(), payload=response.getvalue()):
                with self.assertRaises(ValueError):
                    self.run_provider(response=response)
                self.assertFalse(self.destination.exists())
                self.assertEqual([URL], self.download_urls)

    def test_short_content_length_transfer_restarts_from_zero(self):
        # HTTPResponse.read(n) can return EOF without raising on a dropped transfer.
        socket = Mock()
        socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.payload) + self.payload[:3])
        response = HTTPResponse(socket)
        response.url = URL
        response.begin()
        replies = iter((response, Response(self.payload)))
        with patch.object(provider.time, "sleep") as sleep:
            result, urls = self.run_provider(response=lambda _: next(replies))
        self.assertEqual(self.payload, result.read_bytes())
        self.assertEqual([URL, URL], urls)
        sleep.assert_called_once_with(10)

    def test_staging_collision_is_not_a_network_failure(self):
        stage = self.base / "existing"
        stage.write_bytes(b"other")
        with patch.object(provider.time, "sleep") as sleep, self.assertRaises(FileExistsError):
            provider._download_archive(URL, stage, 1024, lambda _: Response(self.payload), provider._github_https)
        sleep.assert_not_called()
        self.assertEqual(b"other", stage.read_bytes())

    def test_refused_or_broken_downloads_are_repeated_but_wrong_answers_are_not(self):
        def refusal(code):
            return HTTPError(URL, code, "refused", {}, None)

        class Broken(Response):
            def read(self, *_):
                if self.tell():
                    raise ConnectionResetError("lost")
                return super().read(3)

        failures = [refusal(429), refusal(503), URLError("dns"), Broken(self.payload), Response(self.payload)]

        def answer(_url):
            value = failures.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        with patch.object(provider.time, "sleep") as sleep:
            result, urls = self.run_provider(response=answer)
        self.assertEqual(self.payload, result.read_bytes())
        self.assertEqual([URL] * 5, urls)
        self.assertEqual([10, 30, 60, 120], [call.args[0] for call in sleep.call_args_list])
        self.destination.unlink()
        with patch.object(provider.time, "sleep") as sleep:
            for failure, tries in ((refusal(404), 1), (refusal(429), len(provider._ARCHIVE_RETRY_DELAYS) + 1)):
                failures[:] = [failure] * 9
                with self.subTest(code=failure.code), self.assertRaises(HTTPError):
                    self.run_provider(response=answer)
                self.assertEqual(tries, len(self.download_urls))
                self.assertFalse(self.destination.exists())

    def test_cached_git_pinned_bytes_are_copied_and_rehashed_without_network(self):
        cache = self.base / "archive-cache"
        with patch.dict(os.environ, {"CODEX_SDK_ARCHIVE_CACHE": str(cache)}):
            self.run_provider()
            cached = next(cache.iterdir())
            self.assertNotEqual(cached.stat().st_ino, self.destination.stat().st_ino)
            self.destination.unlink()
            _, urls = self.run_provider()
            self.assertEqual([], urls)
            self.assertEqual(self.payload, self.destination.read_bytes())
            self.destination.unlink()
            cached.chmod(0o600)
            cached.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "Git pin"):
                self.run_provider()
            self.assertEqual([], self.download_urls)
            self.assertFalse(self.destination.exists())

    def test_plan_mutation_oversize_and_existing_destination_fail_closed(self):
        def mutate(_url):
            self.plan.write_bytes(b"changed during download")
            return Response(self.payload)
        with self.assertRaisesRegex(ValueError, "plan changed during download"):
            self.run_provider(response=mutate)
        self.assertFalse(self.destination.exists())
        self.plan.write_bytes(b"authenticated plan fixture")
        with patch.object(provider, "_MAX_ARCHIVE_BYTES", 4), self.assertRaisesRegex(ValueError, "size limit"):
            self.run_provider()
        self.assertFalse(self.destination.exists())
        self.destination.write_bytes(b"foreign archive")
        with self.assertRaisesRegex(ValueError, "fresh"):
            self.run_provider()
        self.assertEqual(b"foreign archive", self.destination.read_bytes())
        self.assertEqual([], self.download_urls)

    def test_all_digest_and_secret_checks_finish_before_publication(self):
        actual_hash = provider.sha256_file
        actual_secret_check = provider.require_no_signing_secret
        checks = []

        def checked_hash(*args, **kwargs):
            self.assertFalse(self.destination.exists())
            checks.append("digest")
            return actual_hash(*args, **kwargs)

        def checked_secret(*args, **kwargs):
            self.assertFalse(self.destination.exists())
            checks.append("secret")
            return actual_secret_check(*args, **kwargs)

        with patch.object(provider, "sha256_file", side_effect=checked_hash), \
                patch.object(provider, "require_no_signing_secret", side_effect=checked_secret):
            self.run_provider()
        self.assertEqual(1, checks.count("digest"))
        self.assertEqual(2, checks.count("secret"))
        self.assertEqual(self.payload, self.destination.read_bytes())

    def test_publication_failure_after_link_removes_only_our_inode(self):
        real_link = os.link

        def linked_then_failed(*args, **kwargs):
            real_link(*args, **kwargs)
            raise OSError("synthetic post-link failure")

        with patch.object(provider.os, "link", side_effect=linked_then_failed), \
                self.assertRaisesRegex(OSError, "post-link failure"):
            self.run_provider()
        self.assertFalse(self.destination.exists())

        def replaced_then_failed(*args, **kwargs):
            real_link(*args, **kwargs)
            self.destination.unlink()
            self.destination.write_bytes(b"foreign replacement")
            raise OSError("synthetic replacement failure")

        with patch.object(provider.os, "link", side_effect=replaced_then_failed), \
                self.assertRaisesRegex(OSError, "replacement failure"):
            self.run_provider()
        self.assertEqual(b"foreign replacement", self.destination.read_bytes())

    def test_post_link_location_check_failure_rolls_back_our_inode(self):
        real_stat = os.stat
        failed = []

        def failed_location_check(path, *args, **kwargs):
            if ((path == self.destination.name and kwargs.get("dir_fd") is not None
                    or path == self.destination) and not failed):
                try:
                    real_stat(self.destination, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    failed.append(True)
                    raise ValueError("synthetic post-link location failure")
            return real_stat(path, *args, **kwargs)

        with patch.object(provider.os, "stat", side_effect=failed_location_check), \
                patch.object(provider.os, "lstat", side_effect=lambda path, **kwargs:
                    failed_location_check(path, follow_symlinks=False, **kwargs)), \
                self.assertRaisesRegex(ValueError, "location failure"):
            self.run_provider()
        self.assertEqual([True], failed)
        self.assertFalse(self.destination.exists())

    def test_windows_publication_reuses_held_parents_and_preserves_foreign_files(self):
        # Exercises the Windows branch locally; the hosted diagnostic uses real handles.
        with patch.object(provider, "_is_windows", return_value=True):
            self.test_fixed_url_and_authenticated_git_hash_publish_exact_archive()
            self.destination.unlink()
            self.test_publication_failure_after_link_removes_only_our_inode()
            self.destination.unlink()
            self.test_post_link_location_check_failure_rolls_back_our_inode()
            self.destination.write_bytes(b"foreign")
            source = self.base / "staged"
            source.write_bytes(self.payload)
            with self.assertRaises(FileExistsError):
                provider._publish_archive(source, self.destination)
            self.assertEqual(b"foreign", self.destination.read_bytes())

    def test_windows_publication_rejects_a_linked_source(self):
        source = self.base / "linked"
        payload = self.base / "payload"
        payload.write_bytes(self.payload)
        source.symlink_to(payload)
        with patch.object(provider, "_is_windows", return_value=True), self.assertRaises(ValueError):
            provider._publish_archive(source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_unauthorized_plan_unsafe_location_and_malformed_git_pin_do_not_download(self):
        with patch.object(provider.product_reuse, "_validate_plan", return_value={
                "validationCommit": COMMIT, "remoteBuildAuthorized": False}), \
                patch.object(provider, "_open_archive") as download, \
                self.assertRaisesRegex(ValueError, "authorized"):
            provider.provision(self.plan, self.destination, repository_root=self.repository)
        download.assert_not_called()
        with patch.object(provider, "_open_archive") as download, self.assertRaisesRegex(ValueError, "external"):
            provider.provision(self.plan, self.repository / "inside", repository_root=self.repository)
        download.assert_not_called()
        with self.assertRaises(ValueError):
            self.run_provider(pins=self.pins(version="bad/version"))
        self.assertEqual([], self.download_urls)

    def test_redirects_cannot_leave_github_https(self):
        redirect = provider._GithubRedirect()
        for url in ("http://github.com/archive", "https://example.com/archive",
                    "https://github.com:8443/archive"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                redirect.redirect_request(Request(URL), None, 302, "moved", {}, url)


if __name__ == "__main__":
    unittest.main()
