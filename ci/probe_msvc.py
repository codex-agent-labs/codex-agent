"""Throwaway probe: real C++ suite (Clang policy) and installed consumer (MSVC) with the image's toolset. Never product evidence."""
import os, subprocess, sys, zipfile
from pathlib import Path
R=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(R/'ci'))
from sdk_cpp_windows_policy import prepare
prepared,pkg,out=(Path(a).resolve() for a in sys.argv[1:4]); out.mkdir(parents=True)
env={**os.environ}; rev=subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(); _,unchanged=prepare(R,rev,out,env)
MODE=os.environ['MODE']
if MODE=='override': env['CXXFLAGS']='/D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH'
if MODE=='msvc':
    import shutil; from sdk_cpp_windows_policy import cmake_policy
    cl=shutil.which('cl',path=env['PATH'] if 'PATH' in env else env['Path']); Path(env['CMAKE_TOOLCHAIN_FILE']).write_bytes(cmake_policy(cl,cl)); env['CXXFLAGS']='/Zc:preprocessor /EHsc'
print('MODE',MODE,'TOOLS',env.get('VCToolsVersion') or env.get('VCTOOLSVERSION'),flush=True)
bad=0
def run(*c,e=env,must=True):
    global bad
    print('::group::'+' '.join(map(str,c)),flush=True); r=subprocess.run([str(x) for x in c],env=e,cwd=out).returncode; print('::endgroup::'); print('RESULT',r,Path(str(c[0])).name,*map(str,c[1:3]),flush=True)
    if r and must: bad+=1
    return r
src=prepared/'prepared-sources/cpp'; sdk=src/'native/windows-x64'; dummy=out/'placeholder.json'; dummy.write_text('{}\n')
e={**env,'PATH':str(sdk/'bin')+os.pathsep+env.get('PATH',env.get('Path',''))}
if not run('cmake','-S',src,'-B',out/'b','-DCMAKE_BUILD_TYPE=Release','-DCODEX_AGENT_CPP_BUILD_TESTS=ON','-DCODEX_AGENT_CPP_PACKAGE_ONLY=OFF','-DCODEX_AGENT_CPP_INSTALL_PACKAGE=OFF',f'-DCodexAgent_C_SDK_ROOT={sdk}','-DCodexAgent_NATIVE_CLASSIFIER=windows-x64',f'-DCodexAgent_CANONICAL_API_REPORT={dummy}',f'-DCodexAgent_C_ABI_BOOTSTRAP_EVIDENCE={dummy}',e=e):
    run('cmake','--build',out/'b','--config','Release','--','-k','0',e=e)
    run('ctest','--test-dir',out/'b','-C','Release','--output-on-failure','--no-tests=error',e=e,must=False)
z=next(p for p in pkg.rglob('codex-agent-cpp-*-windows-x64.zip')); zipfile.ZipFile(z).extractall(out/'pkg'); prefix=next(p for p in (out/'pkg').iterdir() if p.is_dir())
if not run('cmake','-S',R/'codex-agent-bindings/cpp/consumer','-B',out/'c',f'-DCMAKE_PREFIX_PATH={prefix}','-DCMAKE_BUILD_TYPE=Release'):
    run('cmake','--build',out/'c','--config','Release')
unchanged(); print('PROBE BAD',bad); sys.exit(bool(bad))
