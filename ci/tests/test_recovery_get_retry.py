"""Recovery retries transport failures, never failed content authentication."""
import hashlib
from http.client import IncompleteRead
import io
import json
import socket
import ssl
from pathlib import Path
import tempfile
import unittest
import urllib.error
from unittest import mock

import ci.product_reuse as recovery
import reuse


class RecoveryGetRetryTest(unittest.TestCase):
    def test_android_evidence_downloads_retry_transport_only(self):
        import sdk_android_evidence_capture
        import sdk_android_firebase_capture
        artifact = dict(archive_download_url="https://api.github.com/artifact/zip",
                        digest="sha256:" + hashlib.sha256(b"ok").hexdigest())
        for module in (sdk_android_evidence_capture, sdk_android_firebase_capture):
            with self.subTest(module=module), mock.patch.object(reuse, "api_request",
                    side_effect=[TimeoutError(), b"ok", b"bad"]) as read, mock.patch.object(recovery.time, "sleep") as sleep:
                self.assertEqual(b"ok", module.download_artifact(artifact, "token"))
                with self.assertRaisesRegex(ValueError, "digest mismatch"):
                    module.download_artifact(artifact, "token")
                self.assertEqual(3, read.call_count)
                sleep.assert_called_once_with(1)

    def test_metadata_retries_only_failed_page_and_retains_exact_request(self):
        prefix = [{'id': number} for number in range(100)]
        calls = []
        def request(url, token):
            calls.append((url, token))
            if url.endswith('page=1'):
                return {'jobs': prefix}
            if len(calls) <= 5:
                raise urllib.error.HTTPError(url, 502, 'transient gateway', {}, io.BytesIO())
            return {'jobs': [{'id': 100}]}
        with mock.patch('runtime_reference_transport.reuse.api_json', side_effect=request), \
                mock.patch.object(recovery.time, 'sleep') as sleep:
            self.assertEqual(prefix + [{'id': 100}], recovery.paginated_items(
                'https://api.github.com/repos/a/b/actions/jobs', 'jobs', 'exact-token'))
        self.assertEqual(1, sum(url.endswith('page=1') for url, _ in calls))
        self.assertEqual(5, sum(url.endswith('page=2') for url, _ in calls))
        self.assertEqual({'exact-token'}, {token for _, token in calls})
        self.assertEqual([mock.call(1), mock.call(2), mock.call(4), mock.call(8)], sleep.call_args_list)

    def test_metadata_retry_budget_is_bounded_and_denials_still_fail_immediately(self):
        for status, attempts in ((502, 12), (401, 1), (403, 1), (404, 1)):
            with self.subTest(status=status), \
                    mock.patch('runtime_reference_transport.reuse.api_json') as request, \
                    mock.patch.object(recovery.time, 'sleep') as sleep:
                request.side_effect = lambda url, token: (_ for _ in ()).throw(
                    urllib.error.HTTPError(url, status, 'failure', {}, io.BytesIO()))
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    recovery.api_json('https://api.github.com/repos/a/b/actions/jobs', 'exact-token')
                caught.exception.close()
                self.assertEqual(attempts, request.call_count)
                self.assertEqual([mock.call(delay) for delay in (1, 2, 4, 8, 16, 30, 30, 60, 120, 180, 300)]
                                 if attempts == 12 else [], sleep.call_args_list)

    def secondary_limited(self, errors, *, final=None):
        """Retried api_json against a sequence of errors, then ``final`` (or raise)."""
        responses = list(errors)
        def request(url, token):
            if responses:
                raise responses.pop(0)
            return final
        with mock.patch('runtime_reference_transport.reuse.api_json', side_effect=request) as call, \
                mock.patch.object(recovery, '_uniform', return_value=0.0), \
                mock.patch.object(recovery.time, 'sleep') as sleep:
            try:
                result = recovery.api_json('https://api.github.com/repos/a/b/actions/runs/1', 'exact-token')
            except urllib.error.HTTPError as error:
                error.close()
                result = error
        return result, call.call_count, [args.args[0] for args in sleep.call_args_list]

    @staticmethod
    def limited(status, url='https://api.github.com/repos/a/b/actions/runs/1', **headers):
        return urllib.error.HTTPError(url, status, 'limited', headers, io.BytesIO(b'private body'))

    def test_secondary_rate_limit_backs_off_and_is_bounded(self):
        result, calls, sleeps = self.secondary_limited([self.limited(429) for _ in range(2)], final={'ok': 1})
        self.assertEqual(({'ok': 1}, 3, [60.0, 120.0]), (result, calls, sleeps))
        result, calls, sleeps = self.secondary_limited([self.limited(429) for _ in range(9)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((4, [60.0, 120.0, 240.0]), (calls, sleeps))

    def test_secondary_rate_limit_honours_bounded_retry_after(self):
        for status in (429, 403):
            with self.subTest(status=status):
                result, calls, sleeps = self.secondary_limited(
                    [self.limited(status, **{'retry-after': '37'})], final={'ok': 1})
                self.assertEqual(({'ok': 1}, 2, [37.0]), (result, calls, sleeps))
        for headers in ({'retry-after': '301'}, {'retry-after': 'soon'}):
            with self.subTest(headers=headers):
                result, calls, sleeps = self.secondary_limited([self.limited(429, **headers)], final={'ok': 1})
                self.assertIsInstance(result, urllib.error.HTTPError)
                self.assertEqual((1, []), (calls, sleeps))

    def test_secondary_rate_limit_requires_the_github_api_origin(self):
        for url in ('https://example.com/repos/a/b', 'http://api.github.com/repos/a/b'):
            with self.subTest(url=url):
                result, calls, sleeps = self.secondary_limited([self.limited(429, url=url)], final={'ok': 1})
                self.assertIsInstance(result, urllib.error.HTTPError)
                self.assertEqual((1, []), (calls, sleeps))

    def test_secondary_rate_limit_covers_a_bare_429_from_signed_github_transport_hosts(self):
        # S50: artifact bytes come from signed redirects that also answer 429.
        for url in ('https://productionresultssa7.blob.core.windows.net/actions-results/a?sig=x',
                    'https://pipelines.actions.githubusercontent.com/a'):
            with self.subTest(url=url):
                result, calls, sleeps = self.secondary_limited([self.limited(429, url=url)], final={'ok': 1})
                self.assertEqual(({'ok': 1}, 2, [60.0]), (result, calls, sleeps))
        for url, status in (('https://productionresultssa7.blob.core.windows.net/a', 403),
                            ('https://blob.core.windows.net.example.com/a', 429),
                            ('http://productionresultssa7.blob.core.windows.net/a', 429),
                            ('https://user@productionresultssa7.blob.core.windows.net/a', 429),
                            ('https://productionresultssa7.blob.core.windows.net:8443/a', 429)):
            with self.subTest(url=url, status=status):
                result, calls, sleeps = self.secondary_limited(
                    [self.limited(status, url=url, **{'retry-after': '5'})], final={'ok': 1})
                self.assertIsInstance(result, urllib.error.HTTPError)
                self.assertEqual((1, []), (calls, sleeps))

    @staticmethod
    def exhausted(reset, url='https://api.github.com/repos/a/b/actions/runs/1', **extra):
        headers = {'x-ratelimit-limit': '5000', 'x-ratelimit-remaining': '0',
                   'x-ratelimit-used': '5000', 'x-ratelimit-reset': str(reset), **extra}
        return urllib.error.HTTPError(url, 403, 'denied', headers, io.BytesIO(b'private body'))

    def clocked(self, responses, *, jitter=0.0, backoff=20.0, start=1000):
        """Run one retried call against fake responses and a fake clock that sleeps advance."""
        clock = {'now': start}
        errors = [value for value in responses if isinstance(value, BaseException)]
        for error in errors:
            if isinstance(error, urllib.error.HTTPError):
                self.addCleanup(error.close)
        operation = mock.Mock(side_effect=list(responses))

        def uniform(low, high):
            self.assertIn((low, high), {recovery._RATE_LIMIT_JITTER, recovery._RATE_LIMIT_STALE_BACKOFF})
            return jitter if (low, high) == recovery._RATE_LIMIT_JITTER else backoff

        def sleep(seconds):
            clock['now'] += seconds

        with mock.patch.object(recovery.time, 'time', side_effect=lambda: clock['now']), \
                mock.patch.object(recovery.time, 'sleep', side_effect=sleep) as slept, \
                mock.patch.object(recovery, '_uniform', side_effect=uniform), \
                mock.patch.object(recovery.sys, 'stderr', new_callable=io.StringIO) as log:
            try:
                result = recovery._retry_github_get(operation)('exact-url', token='secret-token')
            except urllib.error.HTTPError as error:
                result = error
        return result, operation, [call.args[0] for call in slept.call_args_list], log.getvalue()

    def test_primary_exhaustion_waits_for_reset_plus_margin_and_jitter_without_changing_request(self):
        error = self.exhausted(1120)
        result, operation, sleeps, log = self.clocked([error, {'id': 1}], jitter=7.5)
        self.assertEqual({'id': 1}, result)
        self.assertEqual([mock.call('exact-url', token='secret-token')] * 2, operation.call_args_list)
        self.assertEqual([120 + 5 + 7.5], sleeps)
        self.assertIn('github-api-rate-limit: waiting 132.500s for primary quota reset (wait 1/3)', log)
        self.assertNotIn('secret-token', log)
        self.assertNotIn('private body', log)
        self.assertNotIn(error.url, log)
        diagnostics = [json.loads(line.removeprefix('github-api-error '))
                       for line in log.splitlines() if line.startswith('github-api-error ')]
        self.assertEqual([{'status': 403, 'messageKind': 'unclassified',
            'rateLimit': {name: int(value) for name, value in error.headers.items()}}], diagnostics)

    def test_same_reset_re_403_backs_off_and_re_reads_the_reset(self):
        # S20: woke at reset + margin and saw the old window (same reset epoch) again.
        result, operation, sleeps, log = self.clocked(
            [self.exhausted(1120), self.exhausted(1120), {'id': 1}], jitter=0.0, backoff=17.0)
        self.assertEqual({'id': 1}, result)
        self.assertEqual(3, operation.call_count)
        self.assertEqual([125.0, 17.0], sleeps)
        self.assertIn('waiting 17.000s for primary quota reset (wait 2/3, reset not advanced)', log)
        self.assertEqual(2, log.count('github-api-rate-limit: waiting'))

    def test_advanced_reset_waits_for_the_new_window(self):
        result, operation, sleeps, log = self.clocked(
            [self.exhausted(1120), self.exhausted(1400), {'id': 1}], jitter=3.0)
        self.assertEqual({'id': 1}, result)
        self.assertEqual(3, operation.call_count)
        # Woke at 1000 + 128 = 1128; the advanced reset 1400 is 272 s away.
        self.assertEqual([128.0, 272.0 + 5 + 3.0], sleeps)
        self.assertNotIn('reset not advanced', log)

    def test_rate_limit_waits_are_capped_per_call(self):
        responses = [self.exhausted(1120)] * 4 + [{'id': 1}]
        result, operation, sleeps, log = self.clocked(responses, backoff=15.0)
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual(4, operation.call_count)
        self.assertEqual([125.0, 15.0, 15.0], sleeps)
        self.assertEqual(3, log.count('github-api-rate-limit: waiting'))
        self.assertIn('(wait 3/3, reset not advanced)', log)

    def test_primary_429_at_cap_does_not_restart_as_a_secondary_limit(self):
        def limit():
            error = self.exhausted(1120)
            error.code = 429
            return error
        result, calls, sleeps, _ = self.clocked([limit() for _ in range(4)] + ["unexpected"])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual((4, [125, 20, 20]), (calls.call_count, sleeps))

    def test_repeated_reset_does_not_undercut_retry_after(self):
        result, _, sleeps, _ = self.clocked([self.exhausted(1120),
            self.exhausted(1120, **{'retry-after': '90'}), "ok"])
        self.assertEqual("ok", result)
        self.assertEqual([125, 90], sleeps)

    def test_total_rate_limit_wait_per_call_is_bounded(self):
        # D22: a full window wait (3600 s) is admitted; another full window after it is refused.
        result, operation, sleeps, log = self.clocked(
            [self.exhausted(4600), self.exhausted(8200), {'id': 1}], jitter=0.0)
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual(2, operation.call_count)
        self.assertEqual([3605.0], sleeps)
        self.assertEqual(1, log.count('github-api-rate-limit: waiting'))
        self.assertLessEqual(sum(sleeps), recovery._RATE_LIMIT_TOTAL_WAIT)

    def test_non_rate_limit_403_still_raises_immediately_even_after_a_wait(self):
        denied = urllib.error.HTTPError('https://api.github.com/repos/a/b/actions/runs/1', 403, 'denied',
                                        {'x-ratelimit-remaining': '4000'}, None)
        result, operation, sleeps, _ = self.clocked([denied, {'id': 1}])
        self.assertIs(denied, result)
        self.assertEqual(1, operation.call_count)
        self.assertEqual([], sleeps)
        result, operation, sleeps, _ = self.clocked([self.exhausted(1120), denied, {'id': 1}])
        self.assertIs(denied, result)
        self.assertEqual(2, operation.call_count)
        self.assertEqual([125.0], sleeps)

    def test_stale_reset_from_an_earlier_window_never_authorizes_a_first_wait(self):
        result, operation, sleeps, _ = self.clocked([self.exhausted(900), {'id': 1}])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual(1, operation.call_count)
        self.assertEqual([], sleeps)

    def test_other_denials_and_unbounded_or_untrusted_resets_never_authorize_wait(self):
        headers = {'x-ratelimit-limit': '5000', 'x-ratelimit-remaining': '0',
                   'x-ratelimit-used': '5000', 'x-ratelimit-reset': '1120'}
        cases = [(401, 'https://api.github.com/x', headers),
                 (403, 'https://api.github.com.evil.invalid/x', headers),
                 (403, 'http://api.github.com/x', headers),
                 (403, 'https://secret@api.github.com/x', headers)]
        for field, value in [('x-ratelimit-limit', '0'), ('x-ratelimit-remaining', '1'),
                             ('x-ratelimit-used', '4999'), ('x-ratelimit-reset', '9999999'),
                             ('x-ratelimit-reset', '990'), ('x-ratelimit-reset', '-1'),
                             ('x-ratelimit-reset', '１２３'), ('retry-after', '7200'),
                             ('retry-after', 'malformed')]:
            cases.append((403, 'https://api.github.com/x', dict(headers, **{field: value})))
        for code, url, values in cases:
            with self.subTest(code=code, url=url, headers=values), \
                    mock.patch.object(recovery.time, 'time', return_value=1000), \
                    mock.patch.object(recovery.time, 'sleep') as sleep, \
                    mock.patch.object(recovery, 'report_api_error') as report:
                error = urllib.error.HTTPError(url, code, 'denied', values, None)
                self.addCleanup(error.close)
                operation = mock.Mock(side_effect=error)
                with self.assertRaises(urllib.error.HTTPError):
                    recovery._retry_github_get(operation)()
                operation.assert_called_once()
                sleep.assert_not_called()
                report.assert_not_called()
        error = urllib.error.HTTPError('https://api.github.com/x', 429, 'limited',
                                      dict(headers, **{'retry-after': '200'}), None)
        self.addCleanup(error.close)
        with mock.patch.object(recovery.time, 'time', return_value=1000):
            with mock.patch.object(recovery, '_uniform', return_value=0):
                self.assertEqual(205, recovery._RateLimitBudget().delay(error))

    def test_failed_original_transfer_reports_identity_without_retry_or_admission(self):
        digest = "sha256:" + "a" * 64
        failure = ValueError("GitHub artifact transport digest or size mismatch")
        with mock.patch.object(recovery, "download_artifact_to_file", side_effect=failure) as download:
            with self.assertRaisesRegex(ValueError, "original artifact 71, expected 23 bytes / " + digest):
                recovery._download_contract_ci_upload_bytes(
                    {"id": 71}, "secret-token", Path("unused.zip"), 1024, digest, 23)
            download.assert_called_once()

    def test_timeout_retries_are_bounded_and_authentication_errors_do_not_retry(self):
        for error, calls in ((TimeoutError("read timed out"), 4),
                             (IncompleteRead(b"", 105405), 4),
                             (ConnectionResetError(104, "Connection reset by peer"), 4),
                             (urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")), 4),
                             (urllib.error.URLError(TimeoutError("read timed out")), 4),
                             (urllib.error.URLError(socket.gaierror(8, "nodename nor servname provided")), 4),
                             (urllib.error.URLError(ssl.SSLCertVerificationError("certificate rejected")), 1),
                             (urllib.error.URLError("unknown transport failure"), 1),
                             (urllib.error.HTTPError("https://example.invalid", 500, "internal server error", {}, None), 4),
                             (urllib.error.HTTPError("https://example.invalid", 503, "unavailable", {}, None), 4),
                             (ValueError("digest mismatch"), 1),
                             (urllib.error.HTTPError("https://example.invalid", 403, "denied", {}, None), 1)):
            with self.subTest(error=type(error).__name__), mock.patch.object(recovery.time, "sleep") as sleep:
                if isinstance(error, urllib.error.HTTPError):
                    self.addCleanup(error.close)
                operation = mock.Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    recovery._retry_github_get(operation)()
                self.assertEqual(calls, operation.call_count)
                self.assertEqual([mock.call(1), mock.call(2), mock.call(4)] if calls == 4 else [],
                                 sleep.call_args_list)

    def test_stream_timeout_discards_partial_file_and_reverifies_complete_retry(self):
        contents = b"original immutable bytes"
        artifact = {"id": 71, "size_in_bytes": len(contents),
                    "digest": "sha256:" + hashlib.sha256(contents).hexdigest(),
                    "archive_download_url": "https://api.github.com/repos/codex-agent-labs/codex-agent/actions/artifacts/71/zip"}
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.side_effect = [contents[:2], IncompleteRead(b"", len(contents) - 2)]
        opener = mock.Mock()
        opener.open.side_effect = [response, io.BytesIO(contents)]
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(reuse.urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(recovery.time, "sleep") as sleep:
            destination = Path(temporary) / "original.zip"
            recovery.download_artifact_to_file(artifact, "test-token", destination, max_bytes=1024)
            self.assertEqual(contents, destination.read_bytes())
            self.assertEqual(2, opener.open.call_count)
            sleep.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
