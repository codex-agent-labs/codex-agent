"""Every job-failing checkout survives one lost runner network (S86 runtime-macos-x64, DNS loss).

S86 attempt 1 lost runtime-macos-x64-binary-macos-x64 (job 148905108140, macos-26-intel) in actions/checkout:
"Recv failure: Operation timed out", then "Could not resolve host: github.com" on checkout's own retries, about
90 seconds in all, with no GitHub incident. A failed runtime worker sets wave_failed, so one runner's network
loss ended the whole campaign. Like every required artifact upload (test_artifact_upload_retry), a job-failing
checkout is therefore an attempt that continues on error, a named wait, and an identical retry that runs only
when the attempt failed; the retry has no continue-on-error, so two failures still fail the job. A conditional
checkout keeps its condition on the attempt only: a skipped attempt skips the wait and the retry.
Only the deliberately soft checkouts below (read by outcome) may continue on error without a retry.
"""

import unittest
from pathlib import Path

from ci.tests.test_artifact_upload_retry import ROOT, field, steps, upload_files, with_block
from ci.tests.upload_retry_shape import collapse

USES = "uses: actions/checkout@"
WAIT = "Wait before retrying a checkout lost to the runner network"
SECONDS = 120
# Checkouts whose failure the job handles by design: the publication job reads their outcome.
SOFT = {(".github/workflows/product-validation.yml", "protected"),
        (".github/workflows/product-validation.yml", "tested")}


def checkouts(text):
    every = steps(text)
    return every, [index for index, step in enumerate(every) if any(USES in line for line in step)]


def _action(step):
    return [line.split("#")[0].strip() for line in step if USES in line]


def _keys(step):
    """The step's keys other than id, if and continue-on-error, with their values, in order."""
    dash = len(step[0]) - len(step[0].lstrip(" "))
    body = [line[dash + 2:] for line in step]
    return [line for line in body if line.strip() and not line.startswith((" ", "id:", "if:", "continue-on-error:"))]


def chain_problems(every, index):
    """What is wrong with the attempt at every[index] and the wait and retry that must follow it."""
    attempt = every[index]
    identifier = field(attempt, "id") or ""
    if not identifier.startswith("checkout-") or not identifier[len("checkout-"):].isdigit():
        return [f"attempt id {identifier!r} is not a generated checkout-N"]
    problems = []
    if field(attempt, "continue-on-error") != "true":
        problems.append("attempt does not continue on error")
    if index + 2 >= len(every):
        return problems + ["no wait and retry follow the attempt"]
    wait, retry = every[index + 1], every[index + 2]
    guard = f"${{{{ !cancelled() && steps.{identifier}.outcome == 'failure' }}}}"
    if field(wait, "name") != WAIT or field(wait, "if") != guard:
        problems.append("the next step is not the guarded wait")
    text = "\n".join(wait)
    if f"echo 'checkout-retry: {identifier} failed; retrying in {SECONDS}s'" not in text or \
            f"sleep {SECONDS}" not in text or field(wait, "shell") != "bash":
        problems.append("the wait does not name the failed attempt and sleep")
    if field(retry, "id") != f"{identifier}-retry" or field(retry, "if") != guard:
        problems.append("the retry is not guarded by the attempt's failure")
    if field(retry, "continue-on-error") is not None:
        problems.append("the retry continues on error")
    if _action(retry) != _action(attempt) or with_block(retry) != with_block(attempt) or _keys(retry) != _keys(attempt):
        problems.append("the retry is not identical to the attempt")
    return problems


class CheckoutRetryTest(unittest.TestCase):
    def test_every_job_failing_checkout_is_attempt_wait_and_identical_retry(self):
        retried, soft = 0, set()
        for path in upload_files():
            relative = str(Path(path).relative_to(ROOT))
            every, indexes = checkouts(Path(path).read_text())
            for index in indexes:
                step = every[index]
                identifier = field(step, "id") or ""
                if identifier.endswith("-retry"):
                    continue
                with self.subTest(path=relative, step=identifier or "\n".join(step[:3])):
                    if (relative, identifier) in SOFT:
                        self.assertEqual("true", field(step, "continue-on-error"))
                        soft.add((relative, identifier))
                        continue
                    self.assertEqual([], chain_problems(every, index))
                    retried += 1
        self.assertEqual(SOFT, soft)
        self.assertGreaterEqual(retried, 217)

    def test_a_conditional_checkout_keeps_its_condition_on_the_attempt_only(self):
        every, indexes = checkouts((ROOT / ".github/workflows/product-validation.yml").read_text())
        conditional = [index for index in indexes
                       if (field(every[index], "id") or "").startswith("checkout-")
                       and not field(every[index], "id").endswith("-retry") and field(every[index], "if")]
        self.assertGreaterEqual(len(conditional), 3)
        for index in conditional:
            retry = every[index + 2]
            self.assertEqual(f"${{{{ !cancelled() && steps.{field(every[index], 'id')}.outcome == 'failure' }}}}",
                             field(retry, "if"))
            self.assertNotIn(field(every[index], "if"), "\n".join(retry))

    def test_collapse_restores_one_checkout_per_chain(self):
        for path in upload_files():
            raw = Path(path).read_text()
            if USES not in raw:
                continue
            with self.subTest(path=path):
                collapsed = collapse(raw)
                self.assertNotIn(WAIT, collapsed)
                self.assertNotIn("checkout-retry:", collapsed)
                self.assertNotIn("id: checkout-", collapsed)
                every, indexes = checkouts(raw)
                attempts = [i for i in indexes if not (field(every[i], "id") or "").endswith("-retry")]
                self.assertEqual(len(attempts), collapsed.count(USES))

    def test_the_shape_check_catches_each_mutation(self):
        text = (ROOT / ".github/workflows/product-validation.yml").read_text()
        every, indexes = checkouts(text)
        index = next(i for i in indexes if field(every[i], "id") == "checkout-1")
        self.assertEqual([], chain_problems(every, index))

        def mutated(position, old, new):
            copy = [list(step) for step in every]
            copy[index + position] = [line.replace(old, new) for line in copy[index + position]]
            self.assertNotEqual(copy, every, (old, new))
            return chain_problems(copy, index)

        self.assertIn("attempt does not continue on error", mutated(0, "continue-on-error: true", "timeout-minutes: 5"))
        self.assertIn("the next step is not the guarded wait", mutated(1, "outcome == 'failure'", "outcome == 'success'"))
        self.assertIn("the wait does not name the failed attempt and sleep", mutated(1, f"sleep {SECONDS}", "sleep 1"))
        self.assertIn("the retry is not guarded by the attempt's failure", mutated(2, "!cancelled() && ", ""))
        self.assertIn("the retry is not identical to the attempt", mutated(2, "fetch-depth: 0", "fetch-depth: 1"))
        self.assertIn("the retry is not identical to the attempt", mutated(2, "@3d3c42e5", "@00000000"))
        copy = [list(step) for step in every]
        copy[index + 2] = copy[index + 2][:2] + [copy[index + 2][1].replace("if:", "continue-on-error: true  #")] + \
            copy[index + 2][2:]
        self.assertIn("the retry continues on error", chain_problems(copy, index))
        removed = every[:index + 1] + every[index + 3:]
        self.assertTrue(chain_problems(removed, index))


if __name__ == "__main__":
    unittest.main()
