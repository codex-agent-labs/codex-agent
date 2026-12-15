"""Run the unchanged CLI as attempt 2 of a finished run, which GitHub does not know.

A campaign that resumes can list its own attempt's jobs; none has finished its package gate yet.
Only that one listing is answered here; every other request goes to GitHub.
"""
import os
import sys

sys.path.insert(0, os.path.abspath("ci"))
import product_reuse  # noqa: E402

OWN_JOBS = ("https://api.github.com/repos/codex-agent-labs/codex-agent/actions/runs/"
            f"{os.environ['GITHUB_RUN_ID']}/attempts/2/jobs")
listed = product_reuse.paginated_items


def paginated_items(url, key, *arguments, **options):
    if url == OWN_JOBS and key == "jobs":
        print("REHEARSAL-OWN-JOBS answered with no finished job", file=sys.stderr, flush=True)
        return []
    return listed(url, key, *arguments, **options)


product_reuse.paginated_items = paginated_items
assert sys.argv[1] == "ci/product_reuse.py"
raise SystemExit(product_reuse.main(sys.argv[2:]))
