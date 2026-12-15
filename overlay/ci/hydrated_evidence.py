"""Untrusted content-addressed storage for freshly qualified reference bytes.

No receipts, locators, policy decisions or private verification seals are cached.
The caller must obtain each expected hash through its normal authentication gate.
"""
from pathlib import Path
import json
import os
import stat
import sys
import uuid
import subprocess

from products.inventory import require_sha256, sha256_file, _open_directory, _is_windows, _windows_directory_path
from runtime_reference_transport import _copy_exact


def root(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("CODEX_AGENT_HYDRATED_EVIDENCE")
    if value is None and environ.get("GITHUB_ACTIONS") == "true" and environ.get("RUNNER_TEMP"):
        # Same-job byte storage survives the capture action's child process.
        # No cache path or cached byte conveys authentication authority.
        value = str(Path(environ["RUNNER_TEMP"]) / "hydrated-evidence")
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Hydrated evidence root must be absolute")
    return path


def blob(record):
    base = root()
    digest = require_sha256(record["sha256"], "Qualified evidence SHA")[7:]
    return None if base is None else base / "blobs" / digest[:2] / digest


def copy(record, destination):
    """Cache hits still hash every consumed byte; occupied corruption fails closed."""
    path = blob(record)
    if path is None or not path.exists() and not path.is_symlink():
        return False
    try:
        _copy_exact(path, Path(destination), record)
    except FileNotFoundError:
        if path.exists() or path.is_symlink() or Path(destination).exists():
            raise
        return False  # Evicted after the check: a miss, so the caller reads the authenticated original.
    return True


def retain(record, source):
    path = blob(record)
    if path is None:
        return
    if path.exists() or path.is_symlink():
        try:
            if (path.stat().st_size != record["bytes"]
                    or sha256_file(path, reject_symlink_parents=True) != record["sha256"]):
                raise ValueError("Occupied hydrated evidence differs from its qualified identity")
            return
        except FileNotFoundError:
            if path.exists() or path.is_symlink():
                raise  # Evicted after the check (evict()): store it again below.
    parent = None
    if _is_windows():
        _windows_directory_path(path.parent, "Hydrated evidence parent", create=True)
    else:
        parent = _open_directory(path.parent, "Hydrated evidence parent", create=True)
    temporary = path.with_name(".pending-" + uuid.uuid4().hex)
    try:
        _copy_exact(Path(source), temporary, record, destination_directory=parent)
        try:
            if parent is None:
                _windows_directory_path(path.parent, "Hydrated evidence parent")
                os.rename(temporary, path)  # Windows atomically rejects an existing target.
            else:
                os.link(temporary.name, path.name, src_dir_fd=parent, dst_dir_fd=parent,
                        follow_symlinks=False)
        except FileExistsError:
            if path.stat().st_size != record["bytes"] or sha256_file(path, reject_symlink_parents=True) != record["sha256"]:
                raise ValueError("Concurrent hydrated evidence differs from its qualified identity")
    finally:
        try:
            if parent is None:
                temporary.unlink()
            else:
                os.unlink(temporary.name, dir_fd=parent)
        except FileNotFoundError:
            pass
        if parent is not None:
            os.close(parent)


def evict(volume_root, environ=None):
    """Unlink this job's stored blobs when they share ``volume_root``'s volume; return their directory or None.

    Storage only, for a disk-capacity control that is still short after its other reclaim (S95 sdk-collect-5,
    run 49450360981: the stored Runtime members and iOS package body held about 35e9 B of the 70.9e9 B the held
    iOS verification needed). copy() re-hashes every hit and a miss re-reads the authenticated original, so
    eviction never changes a verdict; retain() stores a blob again before any later hosted save of it. Only
    completed blobs go: directories and in-flight writes stay, and an open blob is still read whole.
    """
    base = root(environ)
    if base is None:
        return None
    blobs = base / "blobs"
    try:
        info = os.lstat(blobs)
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != os.stat(volume_root).st_dev:
            return None
        shards = list(os.scandir(blobs))
    except FileNotFoundError:
        return None
    count = released = 0
    for shard in shards:
        if len(shard.name) != 2 or not shard.is_dir(follow_symlinks=False):
            continue
        for entry in os.scandir(shard.path):
            if (len(entry.name) != 64 or not entry.name.startswith(shard.name)
                    or any(character not in "0123456789abcdef" for character in entry.name)
                    or not entry.is_file(follow_symlinks=False)):
                continue
            try:
                size = entry.stat(follow_symlinks=False).st_size
                os.unlink(entry.path)
            except FileNotFoundError:
                continue
            count += 1
            released += size
    print("hydrated-evidence-eviction " + json.dumps({"blobs": count, "bytes": released, "root": str(blobs)},
          sort_keys=True), file=sys.stderr, flush=True)
    return blobs if count else None


def hosted(mode, references, directory, *, selected_paths=None):
    """Storage only, called after the enclosing reference manifest authenticates."""
    backend = os.environ.get("CODEX_AGENT_HOSTED_CACHE_BACKEND")
    if backend is None:
        return
    from runtime_reference_transport import validate_original_references
    references = validate_original_references(references)
    sources = {source["relativePath"] for source in references["sources"]}
    records = [row for row in references["references"] if row["source"] in sources
               and row["relativePath"].startswith(row["source"] + "/")
               and (selected_paths is None or row['relativePath'] in selected_paths)]
    hosted_records(mode, records, directory)


def hosted_records(mode, records, directory, *, already_compressed=False):
    """Cache exact body identities already selected by the authenticated caller."""
    backend = os.environ.get("CODEX_AGENT_HOSTED_CACHE_BACKEND")
    if backend is None:
        return
    from products.inventory import write_canonical_json
    manifest = Path(directory) / ("cache-" + mode + "-manifest.json")
    write_canonical_json(manifest, [{"sha256": row["sha256"], "bytes": row["bytes"],
        **({"gzipLevel": 0} if already_compressed else {})} for row in records])
    subprocess.run([os.environ["CODEX_AGENT_CACHE_NODE"], backend], check=True,
        env={**os.environ, "INPUT_MODE": mode, "INPUT_ROOT": str(root()),
             "INPUT_MANIFEST": str(manifest), "INPUT_REPORT": str(Path(directory) / ("cache-" + mode + ".json"))})
