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
    'product-validation.yml': {'sdk-apple-validation-attestation': 95, 'android-sdk-apk': 125},
    'desktop-runtime-evidence.yml': {'retained-native-source': 95},  # 9.5.1 retired the linux-arm64 lane jobs
    'contract-validation.yml': {'contract-continuation': 125},
    'approved-reuse.yml': {'frozen': 125},
    'android-runtime-evidence.yml': {'firebase-arm64-runtime': 125, 'attach-evidence': 85},
    # Original Core joins / Android admissions may share a worker with a quota reset.
    'sdk-core-metadata-validation.yml': {'sdk-core-metadata': 300},
    'sdk-android-binary-validation.yml': {'sdk-android-binary': 360},
    'sdk-android-package-validation.yml': {'sdk-android-package': 360},
    'sdk-android-validation.yml': {'sdk-android-validation': 300},
    'sdk-android-metadata-validation.yml': {'sdk-android-metadata': 300},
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
