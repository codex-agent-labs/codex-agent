"""A job page GitHub cannot build in time is read in smaller parts, with the same result."""

import email.message
import io
import json
import unittest
import urllib.error
import urllib.parse
from unittest import mock

import producer_scope
import reuse
import runtime_reference_transport as transport


class JobListingPartsTest(unittest.TestCase):
    """A job page GitHub cannot build in time is read in smaller parts, with the same result."""

    RUN = 'https://api.github.com/repos/a/b/actions/runs/7'

    def setUp(self):
        quiet = mock.patch('sys.stderr', new_callable=io.StringIO)
        self.stderr = quiet.start()
        self.addCleanup(quiet.stop)

    def github(self, jobs, *, largest, change=None, status=502):
        """Serve ``jobs`` like GitHub, refusing every page larger than ``largest``."""
        self.reads = []

        def read(url, token):
            self.reads.append(url)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            size, page = int(query['per_page'][0]), int(query['page'][0])
            if size > largest:
                raise urllib.error.HTTPError(url, status, 'refused', email.message.Message(), io.BytesIO(b''))
            rows, total = jobs[(page - 1) * size:page * size], len(jobs)
            if change is not None:
                rows, total = change(len(self.reads), rows, total)
            return json.dumps({'total_count': total, 'jobs': rows}).encode()
        return mock.patch.object(reuse, 'api_request', side_effect=read)

    def test_every_job_is_returned_once_and_in_order(self):
        for count in (0, 1, 19, 20, 99, 100, 101, 126, 200, 240):
            jobs = [{'id': n + 1, 'name': f'job {n}'} for n in range(count)]
            for largest in (100, 20, 4):
                for suffix in ('/attempts/3/jobs', '/jobs', '/jobs?filter=latest', '/jobs?filter=all'):
                    with self.subTest(count=count, largest=largest, suffix=suffix), \
                            self.github(jobs, largest=largest):
                        self.assertEqual(jobs, transport.paginated_items(self.RUN + suffix, 'jobs', 't'))
                        if largest == 100:
                            self.assertTrue(all('per_page=100&' in url for url in self.reads))

    def test_a_good_page_is_never_split_and_an_outage_stays_one_failure(self):
        jobs = [{'id': n + 1} for n in range(126)]
        with self.github(jobs, largest=100):
            self.assertEqual(126, len(transport.paginated_items(self.RUN + '/attempts/1/jobs', 'jobs', 't')))
        self.assertEqual(2, len(self.reads))
        with self.github(jobs, largest=0), self.assertRaises(urllib.error.HTTPError) as caught:
            transport.api_json(self.RUN + '/attempts/1/jobs?per_page=100&page=1', 't')
        self.assertEqual((502, 3), (caught.exception.code, len(self.reads)))

    def test_other_reads_and_other_refusals_are_never_split(self):
        for url, status in ((self.RUN + '/artifacts?per_page=100&page=1', 502),
                            ('https://api.github.com/repos/a/b/actions/runs?per_page=100&page=1', 502),
                            (self.RUN + '/attempts/3/jobs?per_page=100', 502),
                            (self.RUN + '/attempts/3/jobs?per_page=100&page=1', 404),
                            (self.RUN + '/attempts/3/jobs?per_page=100&page=1', 403),
                            (self.RUN + '/attempts/3/jobs?per_page=100&page=1', 503),
                            ('https://example.com/repos/a/b/actions/runs/7/jobs?per_page=100&page=1', 502)):
            error = urllib.error.HTTPError(url, status, 'refused', email.message.Message(), io.BytesIO(b''))
            with self.subTest(url=url, status=status), \
                    mock.patch.object(reuse, 'api_request', side_effect=error) as request, \
                    self.assertRaises(urllib.error.HTTPError) as caught:
                transport.api_json(url, 't')
            self.assertIs(error, caught.exception)
            self.assertEqual(1, request.call_count)

    def test_a_listing_that_changes_between_parts_is_refused(self):
        jobs = [{'id': n + 1} for n in range(90)]
        changes = {
            'total grows': lambda n, rows, total: (rows, total + (n > 3)),
            'short part': lambda n, rows, total: (rows[:-1] if n == 3 else rows, total),
            'repeated job': lambda n, rows, total: ([{'id': 1}, *rows[1:]] if n == 3 else rows, total),
        }
        for name, change in changes.items():
            with self.subTest(name), self.github(jobs, largest=20, change=change), \
                    self.assertRaises(ConnectionError):
                transport.api_json(self.RUN + '/attempts/3/jobs?per_page=100&page=1', 't')
        malformed = {
            'no total': lambda n, rows, total: (rows, None),
            'no rows': lambda n, rows, total: (None, total),
            'no identity': lambda n, rows, total: ([{} for _ in rows], total),
        }
        for name, change in malformed.items():
            with self.subTest(name), self.github(jobs, largest=20, change=change), self.assertRaises(ValueError):
                transport.api_json(self.RUN + '/attempts/3/jobs?per_page=100&page=1', 't')

    def test_the_merge_reader_uses_parts_for_jobs_only(self):
        root = f'{producer_scope.GITHUB_API}/repos/{producer_scope.REPOSITORY}/actions/runs/7/attempts/3/'
        jobs = [{'id': n + 1} for n in range(126)]
        reader = producer_scope.GitHubReads('t')
        with self.github(jobs, largest=20):
            self.assertEqual(jobs, reader.items('actions/runs/7/attempts/3/jobs', 'jobs'))
        self.assertEqual(root + 'jobs?per_page=100&page=1', self.reads[0])
        with mock.patch('reuse.paginated_items', return_value=['row']) as ordinary:
            self.assertEqual(['row'], reader.items('actions/runs/7/artifacts', 'artifacts'))
        self.assertEqual(1, ordinary.call_count)
