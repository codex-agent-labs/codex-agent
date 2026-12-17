"""Throwaway: run the real dependency seed with every attempt on the mirror route."""
import os, subprocess, sys, tempfile, io, contextlib
from pathlib import Path
root = Path.cwd().resolve(); sys.path.insert(0, str(root / 'ci'))
from products import gradle_bootstrap as b
real = b._seed_route; b._seed_route = lambda mirrored, environment: real(True, environment)
work = Path(tempfile.mkdtemp(dir=os.environ['RUNNER_TEMP'])).resolve()
env = dict(os.environ, GRADLE_USER_HOME=str(work / 'home')); (work / 'home').mkdir()
revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
out = io.StringIO(); code = 0
try:
    with contextlib.redirect_stderr(out): b.seed_sdk_gradle_dependencies(root, revision, root / ('gradlew.bat' if os.name == 'nt' else 'gradlew'), env, work / 'seed')
except ValueError as error: code = 1; print('SEED FAILED', error)
print(out.getvalue()); text = out.getvalue()
served = [int(l.split()[1]) for l in text.splitlines() if 'read from its mirror' in l]
if code or 'route unavailable' in text or len(served) != 1 or served[0] < 100: sys.exit('MIRROR ROUTE NOT PROVEN %s' % served)
print('MIRROR ROUTE OK', served[0])
