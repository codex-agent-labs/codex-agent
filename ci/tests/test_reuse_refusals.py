"""reuse.api_request describes every GitHub refusal and retries only documented rate limits."""

import email.message
import io
import unittest
import urllib.error
from unittest import mock

import reuse

URL = 'https://api.github.com/repos/a/b/actions/runs?page=1'


def refusal(status, body=b'', **headers):
    message = email.message.Message()
    for name, value in headers.items():
        message[name.replace('_', '-')] = value
    return urllib.error.HTTPError(URL, status, 'refused', message, io.BytesIO(body))


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ReuseRefusalTest(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch('sys.stderr', new_callable=io.StringIO)
        self.stderr = quiet.start()
        self.addCleanup(quiet.stop)

    def run_with(self, outcomes):
        opener = mock.Mock()
        opener.open.side_effect = outcomes
        with mock.patch.object(reuse.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(reuse.time, 'sleep') as sleep, \
                mock.patch.object(reuse.time, 'time', return_value=1000):
            try:
                return reuse.api_request(URL, 't'), sleep.call_args_list, opener.open.call_count
            except urllib.error.HTTPError as error:
                return error, sleep.call_args_list, opener.open.call_count

    def test_documented_rate_limits_wait_and_retry(self):
        for error, wait in ((refusal(403, retry_after='30'), 31.0),
                            (refusal(429, x_ratelimit_remaining='0', x_ratelimit_reset='1100'), 105.0),
                            (refusal(403, b'{"message":"You have exceeded a secondary rate limit"}'), 60.0)):
            with self.subTest(code=error.code, wait=wait):
                result, sleeps, calls = self.run_with([error, _Response(b'{}')])
                self.assertEqual(b'{}', result)
                self.assertEqual([mock.call(wait)], sleeps)
                self.assertEqual(2, calls)

    def test_other_refusals_raise_at_once_and_are_described(self):
        for error in (refusal(403, b'{"message":"Resource not accessible by integration"}',
                              x_github_request_id='ABC'),
                      refusal(404), refusal(401)):
            with self.subTest(code=error.code):
                result, sleeps, calls = self.run_with([error])
                self.assertIs(error, result)
                self.assertEqual(([], 1), (sleeps, calls))
        line = self.stderr.getvalue()
        self.assertIn('github-refusal status=403 path=/repos/a/b/actions/runs', line)
        self.assertIn('Resource not accessible by integration', line)
        self.assertIn('"x-github-request-id": "ABC"', line)
        self.assertNotIn('page=1', line)

    def test_rate_limit_retries_are_bounded_and_waits_capped(self):
        errors = [refusal(429, retry_after='99999') for _ in range(reuse.RATE_LIMIT_ATTEMPTS)]
        result, sleeps, calls = self.run_with(errors)
        self.assertIs(errors[-1], result)
        self.assertEqual(reuse.RATE_LIMIT_ATTEMPTS, calls)
        self.assertEqual([mock.call(900)] * (reuse.RATE_LIMIT_ATTEMPTS - 1), sleeps)

    def test_a_not_found_exact_sha_read_retries_briefly_then_raises(self):
        sha_a, sha_b = 'a' * 40, 'b' * 40
        for path in (f'compare/{sha_a}...{sha_b}', f'commits/{sha_a}', f'git/trees/{sha_b}'):
            with self.subTest(path=path):
                url = f'https://api.github.com/repos/a/b/{path}?per_page=1'
                error = urllib.error.HTTPError(url, 404, 'nf', email.message.Message(), io.BytesIO(b''))
                self.assertEqual(15.0, reuse.describe_refusal(error, url))
        for path in ('compare/main...' + sha_b, f'commits/{sha_a}/pulls', 'pulls/40', f'compare/{sha_a}...main'):
            with self.subTest(path=path):
                url = f'https://api.github.com/repos/a/b/{path}'
                error = urllib.error.HTTPError(url, 404, 'nf', email.message.Message(), io.BytesIO(b''))
                self.assertIsNone(reuse.describe_refusal(error, url))
        immutable = f'https://api.github.com/repos/a/b/compare/{sha_a}...{sha_b}?per_page=1'
        persistent = [urllib.error.HTTPError(immutable, 404, 'nf', email.message.Message(), io.BytesIO(b''))
                      for _ in range(reuse.RATE_LIMIT_ATTEMPTS)]
        opener = mock.Mock()
        opener.open.side_effect = persistent
        with mock.patch.object(reuse.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(reuse.time, 'sleep') as sleep, self.assertRaises(urllib.error.HTTPError):
            reuse.api_request(immutable, 't')
        self.assertEqual(reuse.RATE_LIMIT_ATTEMPTS, opener.open.call_count)
        self.assertEqual([mock.call(15.0)] * (reuse.RATE_LIMIT_ATTEMPTS - 1), sleep.call_args_list)

    def test_a_lost_connection_or_server_error_is_repeated_a_bounded_number_of_times(self):
        # S71 job 145894847852: one DNS failure ended a worker; S70 saw GitHub 502s.
        for error in (urllib.error.URLError(OSError(8, 'nodename nor servname provided')),
                      ConnectionResetError(), TimeoutError(), refusal(502), refusal(503)):
            with self.subTest(error=type(error).__name__):
                result, sleeps, calls = self.run_with([error, _Response(b'{}')])
                self.assertEqual((b'{}', [mock.call(5.0)], 2), (result, sleeps, calls))
        opener = mock.Mock()
        opener.open.side_effect = [urllib.error.URLError('down')] * reuse.RATE_LIMIT_ATTEMPTS
        with mock.patch.object(reuse.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(reuse.time, 'sleep') as sleep, self.assertRaises(urllib.error.URLError):
            reuse.api_request(URL, 't')
        self.assertEqual(reuse.RATE_LIMIT_ATTEMPTS, opener.open.call_count)
        self.assertEqual([mock.call(5.0), mock.call(15.0), mock.call(30.0)], sleep.call_args_list)
        self.assertIn('github-network-retry attempt=1 error=URLError', self.stderr.getvalue())

    def test_a_redirected_transport_refusal_never_prints_its_body_or_location(self):
        blob = 'https://productionresultssa1.blob.core.windows.net/x/y?sig=SECRETSIG&se=1'
        error = urllib.error.HTTPError(blob, 403, 'refused', email.message.Message(),
                                       io.BytesIO(b'<Error>signature SECRETSIG mismatch</Error>'))
        self.assertIsNone(reuse.describe_refusal(error, URL))
        line = self.stderr.getvalue()
        self.assertIn('github-refusal status=403 path=transport ', line)
        for leak in ('SECRETSIG', 'productionresultssa1', '/x/y', 'sig=', 'mismatch'):
            self.assertNotIn(leak, line)


if __name__ == '__main__':
    unittest.main()
