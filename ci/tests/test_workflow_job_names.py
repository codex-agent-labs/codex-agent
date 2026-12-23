"""Every job name our tools look up must exist in product-validation.yml or a workflow it calls.

The tools find jobs, their uploads and their time windows by displayed name ("product-validation /
<job> / <called job>"). Moving or renaming a job changes that name, and a stale one is only noticed
hours later, when a lookup finds nothing.
"""
import ast
import re
import unittest
from pathlib import Path

from ci.tests.test_sdk_recovery_wiring import load_documents

ROOT = Path(__file__).resolve().parents[2]
TOP = "product-validation.yml"
PREFIX = "product-validation / "
DYNAMIC = "\0"

# Reviewed: names with no current job. A name that gets a job again must leave this list.
WITHOUT_A_JOB = {
    # Defaults for originals signed before the Contract jobs moved to contract-validation.yml.
    # Current callers pass the job name together with that workflow's path.
    PREFIX + "contract-attestation", PREFIX + "contract-continuation", PREFIX + "product-contracts",
    PREFIX + "tooling-attestation",
    # Reserved for a JavaScript child workflow that does not exist yet.
    PREFIX + "sdk-javascript-wave / sdk-partial-catalog",
    # A pattern for caller-supplied names, not a name.
    PREFIX + r"[a-z0-9-]+ / sdk-core-validation-\{target\}",
}


def _labels(job, body):
    """The displayed names of one job, with every computed part left open."""
    name = str(body.get("name") or job)
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", name.strip(), re.S)
    if whole and "}}" not in whole[1]:
        # A wholly computed name would match anything: use the names its expression can return.
        labels = [re.sub(r"\{\d+\}", DYNAMIC, text) for text in re.findall(r"format\('([^']+)'", whole[1])]
        labels += re.findall(r"(?:&&|\|\|)\s*'([^']+)'", whole[1])
        return labels or [DYNAMIC]
    return [re.sub(r"\$\{\{.*?\}\}", DYNAMIC, name)]


def job_names(documents, workflow=TOP, prefix=PREFIX, callers=()):
    """Yield (name, may carry a matrix suffix) for each job reachable from ``workflow``."""
    for job, body in (documents[workflow].get("jobs") or {}).items():
        for label in _labels(job, body):
            if label == DYNAMIC and workflow == TOP:
                raise ValueError(f"Job {job} has a name this check cannot read")  # It would match every lookup.
            yield prefix + label, "strategy" in body and "name" not in body
            called = str(body.get("uses") or "").split("@")[0].rsplit("/", 1)[-1]
            if called in documents and called not in callers:
                yield from job_names(documents, called, prefix + label + " / ", (*callers, workflow))


def exists(name, prefix_only, names):
    for known, matrix in names:
        pattern = "".join(".+" if part == DYNAMIC else re.escape(part) for part in re.split(f"({DYNAMIC})", known))
        if re.fullmatch(pattern + (r"(?: \(.*)?" if matrix else ""), name):
            return True
        head = known.split(DYNAMIC, 1)[0]
        if prefix_only and (head.startswith(name) or (DYNAMIC in known and name.startswith(head))):
            return True
    return False


def looked_up(source):
    """Yield (text, is only the start of a name, line) for each literal job name in Python source."""
    tree, inside = ast.parse(source), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for position, part in enumerate(node.values):
                inside.add(id(part))
                if isinstance(part, ast.Constant) and part.value.startswith(PREFIX):
                    yield part.value, position + 1 < len(node.values), node.lineno
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(PREFIX)
                and id(node) not in inside):
            yield node.value, node.value.endswith(("-", " ")), node.lineno


class WorkflowJobNamesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        files = sorted((ROOT / ".github/workflows").glob("*.yml"))
        cls.documents = dict(zip((path.name for path in files), load_documents(files), strict=True))
        cls.names = set(job_names(cls.documents))
        cls.used = {}
        for path in sorted([*ROOT.glob("ci/*.py"), *ROOT.glob("ci/products/*.py"),
                            *ROOT.glob(".github/actions/**/*.py")]):
            for text, prefix_only, line in looked_up(path.read_text(encoding="utf-8")):
                cls.used.setdefault((text, prefix_only), []).append(f"{path.relative_to(ROOT)}:{line}")

    def test_every_looked_up_job_exists(self):
        self.assertGreater(len(self.used), 70)
        missing = {text: places for (text, prefix_only), places in self.used.items()
                   if text not in WITHOUT_A_JOB and not exists(text, prefix_only, self.names)}
        self.assertEqual({}, missing, "These lookups can never find a job")

    def test_reviewed_exceptions_are_still_used_and_still_have_no_job(self):
        self.assertEqual(set(), WITHOUT_A_JOB - {text for text, _ in self.used})
        self.assertEqual([], [text for text in WITHOUT_A_JOB if exists(text, False, self.names)])

    def test_the_check_rejects_invented_and_renamed_jobs(self):
        for name in ("no-such-job", "sdk-collect-99", "plan / child", "sdk-parity / sdk-parity / extra"):
            with self.subTest(name):
                self.assertFalse(exists(PREFIX + name, False, self.names))
        self.assertFalse(exists(PREFIX + "no-such-", True, self.names))
        for job in ("plan", "product-resume", "sdk-collect-10", "runtime-aggregate-attestation", "sdk-inputs"):
            with self.subTest(renamed=job):
                self.assertTrue(exists(PREFIX + job, False, self.names))
                # The displayed name counts, and some jobs set it apart from their key.
                jobs = dict(self.documents[TOP]["jobs"])
                jobs[job] = {**jobs[job], "name": "moved-" + job}
                names = set(job_names({**self.documents, TOP: {**self.documents[TOP], "jobs": jobs}}))
                self.assertFalse(exists(PREFIX + job, False, names))

    def test_an_unreadable_top_level_name_is_refused(self):
        with self.assertRaisesRegex(ValueError, "cannot read"):
            set(job_names({TOP: {"jobs": {"any": {"name": "${{ matrix.name }}"}}}}))

    def test_moving_a_job_into_a_called_workflow_is_noticed(self):
        jobs = dict(self.documents[TOP]["jobs"])
        moved = {"sdk-collect-10": jobs.pop("sdk-collect-10")}
        jobs["sdk-group"] = {"uses": "./.github/workflows/sdk-group.yml"}
        names = set(job_names({**self.documents, TOP: {**self.documents[TOP], "jobs": jobs},
                               "sdk-group.yml": {"jobs": moved}}))
        self.assertFalse(exists(PREFIX + "sdk-collect-10", False, names))
        self.assertTrue(exists(PREFIX + "sdk-group / sdk-collect-10", False, names))


if __name__ == "__main__":
    unittest.main()
