"""Run ci/product_reuse.py itself, unmodified, as attempt 2 of a finished run, which GitHub does not know.

One helper lists its own attempt's jobs to learn whether an earlier job already gated the iOS package. In a
campaign none has at this point, and it returns (); here the listing would be a 404. Only that answer is given.
"""
import os
import runpy
import sys

sys.path.insert(0, os.path.abspath("ci"))
import in_run_package_completion as in_run  # noqa: E402

owner, = [value for value in vars(in_run).values() if isinstance(value, type) and "_observe" in vars(value)]


def observe(self):
    print("REHEARSAL-OWN-JOBS no job of this attempt gated the package", file=sys.stderr, flush=True)
    return ()


owner._observe = observe
del sys.argv[0]
assert sys.argv[0] == "ci/product_reuse.py" and "product_reuse" not in sys.modules
runpy.run_path(os.path.abspath(sys.argv[0]), run_name="__main__")
