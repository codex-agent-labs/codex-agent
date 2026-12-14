"""S93: bounded retry for fetching one pinned public commit (product_reuse._fetch_pinned_commit).

Run 49285326456 lost a ~20 h campaign in setup: a hosted macOS runner could not reach github.com for minutes and
the pinned-commit fetch gave up after one 2 s retry. Every caller fetches one fixed commit and then checks its exact
tree, so retrying never widens what is accepted; these tests pin the policy and that stderr is never echoed.
"""

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import product_reuse  # noqa: E402


def failure(stderr=b"", code=128):
    return subprocess.CalledProcessError(code, ["git", "fetch"], stderr=stderr)


class PinnedCommitFetchTest(unittest.TestCase):
    def drive(self, outcomes):
        calls = []

        def operation():
            calls.append(1)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with mock.patch.object(product_reuse.time, "sleep") as sleep, \
                contextlib.redirect_stderr(io.StringIO()) as log:
            try:
                result = product_reuse._fetch_pinned_commit(operation)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                result = error
        rows = [json.loads(line.split("pinned-commit-fetch ", 1)[1]) for line in log.getvalue().splitlines()]
        return result, len(calls), [call.args[0] for call in sleep.call_args_list], rows, log.getvalue()

    def test_s93_outage_sequence_is_outlasted_with_backoff(self):
        secret = b"fatal: unclassified answer Authorization: secret-value ::error::injected\nfatal: early EOF"
        result, calls, sleeps, rows, log = self.drive([
            subprocess.TimeoutExpired(["git"], 120), failure(b"fatal: unclassified answer secret-value"),
            failure(secret), b"fetched"])
        self.assertEqual(b"fetched", result)
        self.assertEqual(4, calls)
        self.assertEqual([5, 30, 90], sleeps)
        self.assertEqual(["transport-timeout", "unknown", "transport-interrupted"], [row["failure"] for row in rows])
        self.assertEqual([[], [], ["early eof"]], [row["signals"] for row in rows])
        self.assertEqual([None, 128, 128], [row["exitCode"] for row in rows])
        for leaked in ("secret-value", "::error::", "unclassified", "Authorization"):
            self.assertNotIn(leaked, log)

    def test_transport_families_retry_once_then_succeed(self):
        for raw, kind in ((b"fatal: unable to access: Failed to connect to github.com port 443: Couldn't connect to "
                           b"server", "transport-connect"),
                          (b"Could not resolve host: github.com", "transport-connect"),
                          (b"error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly", "transport-interrupted"),
                          (b"fatal: the remote end hung up unexpectedly", "transport-interrupted"),
                          (b"Connection reset by peer", "transport-reset"),
                          (b"Operation too slow. Less than 1000 bytes/sec", "transport-timeout"),
                          (b"fatal: unable to access: The requested URL returned error: 502", "http-transient"),
                          (b"The requested URL returned error: 429", "http-transient"),
                          ("text-mode stderr: early EOF", "transport-interrupted")):
            with self.subTest(raw=raw):
                result, calls, sleeps, rows, _ = self.drive([failure(raw), b"ok"])
                self.assertEqual((b"ok", 2, [5]), (result, calls, sleeps))
                self.assertEqual([kind], [row["failure"] for row in rows])
                self.assertTrue(rows[0]["retry"])

    def test_permanent_answers_fail_at_once(self):
        for raw, kind in ((b"remote: Repository not found. Connection reset by peer", "authentication"),
                          (b"fatal: Authentication failed", "authentication"),
                          (b"SSL certificate problem: unable to get local issuer", "certificate"),
                          (b"fatal: remote error: upload-pack: not our ref aaaa\nearly EOF", "object-unavailable"),
                          (b"The requested URL returned error: 404", "http-permanent"),
                          (b"The requested URL returned error: 503\nThe requested URL returned error: 403",
                           "http-permanent")):
            with self.subTest(raw=raw):
                error = failure(raw)
                result, calls, sleeps, rows, _ = self.drive([error, b"never"])
                self.assertIs(error, result)
                self.assertEqual((1, []), (calls, sleeps))
                self.assertEqual([(kind, False)], [(row["failure"], row["retry"]) for row in rows])

    def test_a_failure_that_never_clears_is_raised_after_the_bounded_backoff(self):
        for error in (failure(b"unclassified"), subprocess.TimeoutExpired(["git"], 120), failure(b"early EOF")):
            with self.subTest(error=error):
                result, calls, sleeps, rows, _ = self.drive([error] * 4)
                self.assertIs(error, result)
                self.assertEqual((4, [5, 30, 90]), (calls, sleeps))
                self.assertEqual([True, True, True, False], [row["retry"] for row in rows])
                self.assertEqual([1, 2, 3, 4], [row["attempt"] for row in rows])

    def test_non_git_errors_and_success_are_untouched(self):
        result, calls, sleeps, rows, _ = self.drive([b"first"])
        self.assertEqual((b"first", 1, [], []), (result, calls, sleeps, rows))
        with mock.patch.object(product_reuse.time, "sleep") as sleep, self.assertRaises(OSError):
            product_reuse._fetch_pinned_commit(lambda: (_ for _ in ()).throw(OSError("no git binary")))
        sleep.assert_not_called()

    def test_signal_list_and_policy_are_fixed_in_code(self):
        self.assertEqual((5, 30, 90), product_reuse._PINNED_FETCH_BACKOFF_SECONDS)
        self.assertEqual(frozenset({"authentication", "certificate", "object-unavailable", "http-permanent"}),
                         product_reuse._PINNED_FETCH_PERMANENT)
        self.assertTrue(all(type(signal) is bytes and signal == signal.lower()
                            for signal in product_reuse._PINNED_FETCH_SIGNALS))


if __name__ == "__main__":
    unittest.main()
