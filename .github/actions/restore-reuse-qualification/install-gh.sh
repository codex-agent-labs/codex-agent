#!/usr/bin/env bash
set -euo pipefail
# Native verification needs source/signer digest pins absent from older gh.
executable=gh
case "$(uname -s)/$(uname -m)" in
  Linux/x86_64)
    asset=gh_2.102.0_linux_amd64.tar.gz
    digest=bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386
    ;;
  Linux/aarch64)
    asset=gh_2.102.0_linux_arm64.tar.gz
    digest=7862c86c72f43df3a2d93ddde6f473285b4e2af61b494849846827e513ef6484
    ;;
  Darwin/x86_64)
    asset=gh_2.102.0_macOS_amd64.zip
    digest=b245f24eb2bf5f75b426b4c26da3651a107f8d5b6f4fddfbfccc5679041378b3
    ;;
  Darwin/arm64)
    asset=gh_2.102.0_macOS_arm64.zip
    digest=da922c20d1792e5b2cbf375593d7a658acf034c12c84e007e71c76ef959c337e
    ;;
  MINGW64_NT-*/x86_64)
    asset=gh_2.102.0_windows_amd64.zip
    digest=ae64e556ecc240b200f7eba60d550e4bb60d78e860e69dd88c449405b86067f4
    executable=gh.exe
    ;;
  *)
    echo 'Portable qualification custody unavailable; retain cold authentication.' >&2
    echo 'supported=false' >> "$GITHUB_OUTPUT"
    exit 0
    ;;
esac
directory="$RUNNER_TEMP/reuse-qualification-gh"
mkdir "$directory"
# S85 try 5: one lost connection must not cost the job; the pinned SHA-256 below still decides.
curl --fail --location --silent --show-error --retry 5 --retry-all-errors --retry-delay 10 --connect-timeout 30 \
  "https://github.com/cli/cli/releases/download/v2.102.0/$asset" -o "$directory/$asset"
python3 - "$directory/$asset" "$digest" <<'PY'
import hashlib, sys
with open(sys.argv[1], 'rb') as archive:
    if hashlib.file_digest(archive, 'sha256').hexdigest() != sys.argv[2]:
        raise SystemExit('Native gh archive differs from its pinned SHA-256')
PY
# S85 try 5 (job 148426091592): windows-2025-vs2026 20261207.335.1 dropped unzip from Git Bash, which
# 20261129.326.1 still had. Extraction uses only the Python already required above, never an image tool:
# exactly one regular bin/<executable> member, written to a fixed path.
binary=$(python3 - "$directory/$asset" "$directory" "$executable" <<'PY'
import pathlib, sys, tarfile, zipfile
archive, directory, executable = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
def wanted(name):
    parts = pathlib.PurePosixPath(name).parts
    return len(parts) >= 2 and parts[-2:] == ('bin', executable) and '..' not in parts and not name.startswith('/')
if archive.name.endswith('.zip'):
    with zipfile.ZipFile(archive) as bundle:
        members = [item for item in bundle.infolist() if not item.is_dir() and wanted(item.filename)]
        payload = bundle.read(members[0]) if len(members) == 1 else None
else:
    with tarfile.open(archive, 'r:gz') as bundle:
        members = [item for item in bundle.getmembers() if item.isfile() and wanted(item.name)]
        payload = bundle.extractfile(members[0]).read() if len(members) == 1 else None
if payload is None:
    raise SystemExit(f'Native gh archive holds {len(members)} bin/{executable} files, not exactly one')
target = directory / 'bin' / executable
target.parent.mkdir()
target.write_bytes(payload)
target.chmod(0o755)
sys.stdout.write(str(target))  # no newline: Windows text mode would add a carriage return
PY
)
test -f "$binary"
echo "$(dirname "$binary")" >> "$GITHUB_PATH"
echo 'supported=true' >> "$GITHUB_OUTPUT"
