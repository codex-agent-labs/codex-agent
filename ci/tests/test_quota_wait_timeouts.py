"""Pin that every github.token-reading job on the PR path outlives one primary-quota reset wait.

S22 retry 46183220932: retained-native-macos-x64 waited 2016 s for the 5000/h reset and was
cancelled by a 30-minute job timeout. The wait is bounded by one reset (<= 3600 s + 25 s), so
each such job keeps at least 65 minutes of headroom above its own work.
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUOTA_HEADROOM_MINUTES = 65
JOBS = {
    'desktop-runtime-evidence.yml': {'retained-native-source': 95, 'linux-arm64-cross-builder-identity': 75,
                                     'linux-arm64-reuse': 75, 'linux-arm64-supervisor': 75, 'linux-arm64-runtime': 95},
    'contract-validation.yml': {'contract-continuation': 125},
    'approved-reuse.yml': {'frozen': 125},
    'android-runtime-evidence.yml': {'firebase-arm64-runtime': 125, 'attach-evidence': 85},
}


def job_timeout(text, job):
    block = re.search(rf'^  {re.escape(job)}:\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)', text, re.M | re.S)
    assert block, job
    minutes = re.findall(r'^    timeout-minutes: (\d+)\b', block.group(1), re.M)
    assert len(minutes) == 1, (job, minutes)
    return int(minutes[0])


class QuotaWaitTimeoutTest(unittest.TestCase):
    def test_api_reading_jobs_survive_one_reset_wait(self):
        for name, jobs in JOBS.items():
            text = (ROOT / '.github/workflows' / name).read_text()
            for job, expected in jobs.items():
                with self.subTest(workflow=name, job=job):
                    timeout = job_timeout(text, job)
                    self.assertEqual(timeout, expected)
                    self.assertGreaterEqual(timeout, QUOTA_HEADROOM_MINUTES + 10)


if __name__ == '__main__':
    unittest.main()
