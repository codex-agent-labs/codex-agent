"""Throwaway probe: real C++ suite (Clang policy) and installed consumer (MSVC) with the image's toolset. Never product evidence."""
import os, subprocess, sys, zipfile
from pathlib import Path
R=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(R/'ci'))
from sdk_cpp_windows_policy import prepare
prepared,pkg,out=(Path(a).resolve() for a in sys.argv[1:4]); out.mkdir(parents=True)
env={**os.environ}; C=sys.argv[4]; WIN=C=='windows-x64'; rev=subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(); _,unchanged=prepare(R,rev,out,env) if WIN else (None,lambda:None)
MODE='real worker script'; VALUE="codex_agent_cpp_value_test"
print('MODE',MODE,'TOOLS',env.get('VCToolsVersion') or env.get('VCTOOLSVERSION'),flush=True)
bad=0
def run(*c,e=env,must=True):
    global bad
    print('::group::'+' '.join(map(str,c)),flush=True); r=subprocess.run([str(x) for x in c],env=e,cwd=out).returncode; print('::endgroup::'); print('RESULT',r,Path(str(c[0])).name,*map(str,c[1:3]),flush=True)
    if r and must: bad+=1
    return r
src=prepared/'prepared-sources/cpp'
from products.sdk_package import project_cpp_capability_linkage
project_cpp_capability_linkage(src); f=src/'tests/native_loader_fixture.cpp'; f.write_bytes(b'#include <cstdint>\n'+f.read_bytes())
sdk=src/'native'/C; dummy=out/'placeholder.json'; dummy.write_text('{}\n')
e={**env,'PATH':str(sdk/'bin')+os.pathsep+env.get('PATH',env.get('Path',''))}
if not run('cmake','-S',src,'-B',out/'b','-DCMAKE_BUILD_TYPE=Release','-DCODEX_AGENT_CPP_BUILD_TESTS=ON','-DCODEX_AGENT_CPP_PACKAGE_ONLY=OFF','-DCODEX_AGENT_CPP_INSTALL_PACKAGE=OFF',f'-DCodexAgent_C_SDK_ROOT={sdk}','-DCodexAgent_NATIVE_CLASSIFIER='+C,f'-DCodexAgent_CANONICAL_API_REPORT={dummy}',f'-DCodexAgent_C_ABI_BOOTSTRAP_EVIDENCE={dummy}',e=e):
    run('cmake','--build',out/'b','--config','Release',*(['--','-k','0'] if WIN else ['--parallel','3']),e=e)
    V='^'+VALUE+'$'
    for flag in ('-E','-R'): run('ctest','--test-dir',out/'b','-C','Release','--parallel','1','--output-on-failure','--no-tests=error',flag,V,'--output-junit',out/('suite'+flag+'.xml'),e=e,must=False)
    empty=[str(p) for p in (out/'b/Testing').rglob('*') if p.is_file() and not p.stat().st_size]; print('EMPTY FILES',empty,flush=True); bad+=len(empty)
if not WIN: print('PROBE BAD',bad); sys.exit(bool(bad))
import io
def find(z):
    for n in z.namelist():
        if re.search(r'codex-agent-cpp-[^/]*-windows-x64\.zip$',n): return zipfile.ZipFile(io.BytesIO(z.read(n)))
        if n.endswith('.zip'):
            got=find(zipfile.ZipFile(io.BytesIO(z.read(n))))
            if got: return got
import re
z=next(g for g in (find(zipfile.ZipFile(p)) for p in pkg.rglob('*.zip')) if g); z.extractall(out/'pkg'); prefix=next(p for p in (out/'pkg').iterdir() if p.is_dir())
if not run('cmake','-S',R/'codex-agent-bindings/cpp/consumer','-B',out/'c',f'-DCMAKE_PREFIX_PATH={prefix}','-DCMAKE_BUILD_TYPE=Release'):
    run('cmake','--build',out/'c','--config','Release'); run(*[str(next((out/'c').rglob('codex_agent_host_smoke.exe')))],must=False)
unchanged(); print('PROBE BAD',bad); sys.exit(bool(bad))
