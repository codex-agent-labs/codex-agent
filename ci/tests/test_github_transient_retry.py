"""A single transient GitHub API failure must not fail a campaign or merge-group run (S43 node-js)."""
import ast
import io
from pathlib import Path
import unittest
from unittest import mock
import urllib.error

import ci.producer_scope as scope
import ci.product_reuse as reuse

CI = Path(__file__).resolve().parents[1]


def _http(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "x", {}, io.BytesIO(b""))


class ProducerScopeReadsRetry(unittest.TestCase):
    def test_a_transient_failure_is_retried_until_the_read_succeeds(self):
        answers = [_http(500), ConnectionResetError(), TimeoutError(), {"ok": True}]
        def call():
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        sleeps = []
        self.assertEqual(scope._retry_transient_github(call, sleep=sleeps.append), {"ok": True})
        self.assertEqual(sleeps, [1, 2, 4])

    def test_a_definite_answer_is_never_retried(self):
        for error in (_http(404), _http(403), _http(401), ValueError("bad body")):
            sleeps = []
            with self.subTest(error=error), self.assertRaises(type(error)):
                scope._retry_transient_github(lambda: (_ for _ in ()).throw(error), sleep=sleeps.append)
            self.assertEqual(sleeps, [])
            if isinstance(error, urllib.error.HTTPError):
                error.close()

    def test_retries_are_bounded(self):
        calls = []
        def call():
            calls.append(1)
            raise _http(502)
        sleeps = []
        with self.assertRaises(urllib.error.HTTPError) as raised:
            scope._retry_transient_github(call, sleep=sleeps.append)
        raised.exception.close()
        self.assertEqual(len(calls), len(scope._TRANSIENT_GITHUB_DELAYS_SECONDS) + 1)
        self.assertLessEqual(sum(sleeps), 120)

    def test_every_github_read_goes_through_the_retry(self):
        reads = scope.GitHubReads("token")
        with mock.patch("reuse.api_json", side_effect=[_http(503), {"id": 1}]) as api, \
                mock.patch("time.sleep"):
            self.assertEqual(reads.json("actions/runs/1"), {"id": 1})
        self.assertEqual(api.call_count, 2)
        with mock.patch("reuse.paginated_items", side_effect=[_http(500), [1]]) as items, \
                mock.patch("time.sleep"):
            self.assertEqual(reads.items("actions/runs", "workflow_runs"), [1])
        self.assertEqual(items.call_count, 2)
        with mock.patch("reuse.download_artifact_to_file", side_effect=[TimeoutError(), None]) as download, \
                mock.patch("time.sleep"):
            reads.download({"id": 1}, Path("unused"), 1)
        self.assertEqual(download.call_count, 2)


class ProductReuseAssociationRetry(unittest.TestCase):
    def test_the_pull_request_association_array_is_retried(self):
        fetch = reuse._association_fetch("https://api.github.com", scope.REPOSITORY, "token")
        with mock.patch("reuse.api_request", side_effect=[_http(500), b"[]"]) as request, \
                mock.patch.object(reuse.time, "sleep"):
            self.assertEqual(fetch("commits/" + "a" * 40 + "/pulls"), [])
        self.assertEqual(request.call_count, 2)

    def test_no_product_reuse_function_reads_the_raw_request_outside_the_retried_helper(self):
        tree = ast.parse((CI / "product_reuse.py").read_text())
        users = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
                 for inner in ast.walk(node)
                 if isinstance(inner, ast.ImportFrom) and inner.module == "reuse"
                 and any(alias.name == "api_request" for alias in inner.names)}
        self.assertEqual(users, {"_api_json_array"})


if __name__ == "__main__":
    unittest.main()
