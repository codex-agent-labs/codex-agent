"""Extracted verbatim (AST) from ci/runtime_reference_transport.py and ci/products/inventory.py of the
S92 candidate, to run the real reclaim code on a hosted macos-26 runner. Not part of the product."""
import json, shutil, subprocess, sys
from pathlib import Path
from typing import Any

def require_integer(value: Any, label: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


_UNUSED_HOSTED_LINUX_TOOLCHAINS = (
    "/usr/local/.ghcup", "/opt/ghc", "/opt/hostedtoolcache/CodeQL", "/usr/share/swift",
    "/usr/local/share/powershell", "/usr/local/share/chromium", "/opt/microsoft", "/opt/google", "/opt/az",
    "/opt/hostedtoolcache/go", "/opt/hostedtoolcache/PyPy", "/opt/hostedtoolcache/Ruby",
)


_IOS_COLLECTOR_TOOLCHAINS = ("/usr/local/lib/android", "/usr/share/dotnet")


_MACOS_IOS_JOBS = frozenset({"sdk-ios-package", "sdk-ios-validation", "sdk-ios-metadata"})


_MACOS_APPLICATIONS = Path("/Applications")


_UNUSED_HOSTED_MACOS_IOS_TOOLCHAINS = ("/Users/runner/.dotnet",)


_IOS_COLLECTORS = {"sdk-collect-5": "ios-package", "sdk-collect-9": "ios-validation",
                   "sdk-collect-10": "ios-metadata"}


def _unused_hosted_xcodes(environ):
    """Every image Xcode except the one DEVELOPER_DIR pins and the image default; none if the pin is unclear.

    Symlinked aliases (Xcode_26.6.0.app -> Xcode_26.6.app) are removed only with the app they name.
    """
    developer = environ.get("DEVELOPER_DIR") or ""
    pinned = Path(developer).parent.parent
    if (not developer or Path(developer).parts[-2:] != ("Contents", "Developer") or pinned.parent != _MACOS_APPLICATIONS
            or not pinned.name.startswith("Xcode_") or not pinned.is_dir() or pinned.is_symlink()):
        return ()
    keep = {pinned.resolve(strict=True)}
    default = _MACOS_APPLICATIONS / "Xcode.app"
    if default.exists():
        keep.add(default.resolve(strict=True))
    candidates = sorted(_MACOS_APPLICATIONS.glob("Xcode_*.app"))
    removed = [path for path in candidates
               if path.is_dir() and not path.is_symlink() and path.resolve(strict=True) not in keep]
    targets = {path.resolve(strict=True) for path in removed}
    aliases = [path for path in candidates if path.is_symlink() and path.exists() and path.resolve() in targets]
    return tuple(str(path) for path in removed + aliases)


def reclaim_hosted_toolchains(root, required_bytes, *, stage, environ):
    """On a short GitHub-hosted runner, remove hosted toolchains this job never uses; report before/after.

    A capacity control only, never admission. Nothing is removed unless measured free space is below the
    caller's exact budget, and never outside a GitHub-hosted Linux or macOS runner.
    - Linux: unused toolchains everywhere; the Android SDK and .NET only on the iOS-only collectors,
      identified by both job and SDK family.
    - macOS, only in the hosted iOS jobs, in stages that stop once the budget fits: .NET, then every
      Xcode except the pinned DEVELOPER_DIR one and the image default (none when the pin is unclear).
    """
    require_integer(required_bytes, "Required free bytes", 0)
    if not isinstance(stage, str) or not stage:
        raise ValueError("Hosted toolchain reclaim requires a stage name")
    environ = {} if environ is None else environ
    if environ.get("GITHUB_ACTIONS") != "true" or environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        return None
    job = environ.get("GITHUB_JOB")
    runner_os = environ.get("RUNNER_OS")
    if runner_os == "Linux":
        stages = (_UNUSED_HOSTED_LINUX_TOOLCHAINS + (
            _IOS_COLLECTOR_TOOLCHAINS if job in _IOS_COLLECTORS and environ.get("SDK_FAMILY") == _IOS_COLLECTORS[job]
            else ()),)
    elif runner_os == "macOS" and job in _MACOS_IOS_JOBS:
        stages = (_UNUSED_HOSTED_MACOS_IOS_TOOLCHAINS, None)  # None: the unused Xcodes, listed only if needed
    else:
        return None
    before = free = shutil.disk_usage(root).free
    removed = []
    for paths in stages:
        if free >= required_bytes:
            break
        paths = _unused_hosted_xcodes(environ) if paths is None else paths
        if paths:
            subprocess.run(["sudo", "-n", "rm", "-rf", "--", *paths], check=True)
            removed.extend(paths)
            free = shutil.disk_usage(root).free
    print("hosted-toolchain-reclaim " + json.dumps({"stage": stage, "job": job, "runnerOs": runner_os,
        "beforeFreeBytes": before, "afterFreeBytes": free, "requiredFreeBytes": required_bytes,
        "reclaimed": before < required_bytes, "removed": removed}, sort_keys=True), file=sys.stderr, flush=True)
    return free
