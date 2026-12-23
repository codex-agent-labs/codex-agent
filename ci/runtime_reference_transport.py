"""Transport-only deltas over authenticated immutable Runtime uploads.

References never grant phase admission. The existing original-CI observers,
object verifiers and complete planner replay still authenticate the resolved
bytes. Old full uploads remain valid and are never edited or replaced.
"""
from __future__ import annotations

import hashlib
import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
import subprocess
from threading import Event, Lock, Thread
import os
import json
import sys
import time
import shutil
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import reuse

from products.inventory import (
    PRODUCT_JSON_LIMIT, _open_regular_file, _stat_identity,
    load_canonical_json_bytes, publish_regular_tree, read_regular_file_bytes,
    regular_file_inventory, require_exact_keys, require_integer,
    require_relative_path, require_sha256, require_sorted_unique_records,
    validate_file_record, write_canonical_json,
)

REPOSITORY = 'codex-agent-labs/codex-agent'
REPOSITORY_ID = 1320780624
PERMISSIONS = {'actions': 'read', 'contents': 'read'}
ENVIRONMENT = ('CODEX_AGENT_READ_APP_ID', 'CODEX_AGENT_READ_INSTALLATION_ID',
               'CODEX_AGENT_READ_APP_KEY_FILE')
_lock = Lock()
_cached = None


def configure_read_app():
    """Install the protected caller credential outside all artifact/workspace roots."""
    for name in ('READ_APP_ID', 'READ_INSTALLATION_ID'):
        if not re.fullmatch(r'[1-9][0-9]{0,19}', os.environ[name]):
            raise ValueError('Protected GitHub App identity is missing or invalid')
    key = os.environ.pop('READ_APP_PRIVATE_KEY')
    if not key or '\x00' in key:
        raise ValueError('Protected GitHub App private key is missing or invalid')
    root = Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    workspace = Path(os.environ['GITHUB_WORKSPACE']).resolve(strict=True)
    if root.is_relative_to(workspace) or workspace.is_relative_to(root):
        raise ValueError('Read credential scratch must be outside the checkout')
    private = Path(tempfile.mkdtemp(prefix='github-read-app-', dir=root))
    key_path = private / 'key.pem'
    with open(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        stream.write(key)
    values = {
        'CODEX_AGENT_READ_APP_ID': os.environ['READ_APP_ID'],
        'CODEX_AGENT_READ_INSTALLATION_ID': os.environ['READ_INSTALLATION_ID'],
        'CODEX_AGENT_READ_APP_KEY_FILE': str(key_path),
    }
    if any('\n' in value or '\r' in value for value in values.values()):
        raise ValueError('GitHub App environment values must occupy one line')
    with open(os.environ['GITHUB_ENV'], 'a') as stream:
        for name, value in values.items():
            stream.write(f'{name}={value}\n')
    print('Protected read-only GitHub App configured; tokens renew five minutes before expiry.')
    os.environ.update(values)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _encoded(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=')


def _mint(configuration):
    app, installation, key = configuration
    now = int(time.time())
    message = b'.'.join(_encoded(json.dumps(value, separators=(',', ':')).encode())
                        for value in ({'alg': 'RS256', 'typ': 'JWT'},
                                      {'iat': now - 60, 'exp': now + 540, 'iss': app}))
    signed = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', key],
                            input=message, capture_output=True, check=False)
    if signed.returncode:
        raise ValueError('GitHub read App JWT signing failed')
    jwt = (message + b'.' + _encoded(signed.stdout)).decode('ascii')
    request = urllib.request.Request(
        f'https://api.github.com/app/installations/{installation}/access_tokens',
        data=json.dumps({'repository_ids': [REPOSITORY_ID], 'permissions': PERMISSIONS}).encode(),
        headers={'Authorization': f'Bearer {jwt}', 'Accept': 'application/vnd.github+json',
                 'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json'})
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=60) as response:
        value = json.loads(response.read(1024 * 1024))
        server_date = response.headers.get('Date')
    permissions = value.get('permissions', {})
    repositories = value.get('repositories', [])
    if (permissions != {**PERMISSIONS, 'metadata': 'read'}
            or len(repositories) != 1 or repositories[0].get('id') != REPOSITORY_ID
            or repositories[0].get('full_name') != REPOSITORY):
        raise ValueError('GitHub read App token has unexpected repository or permission scope')
    token = value.get('token', '')
    if not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_.-]{20,8192}', token) is None:
        raise ValueError('GitHub read App returned an invalid token')
    expires = datetime.strptime(value['expires_at'], '%Y-%m-%dT%H:%M:%SZ').replace(
        tzinfo=timezone.utc).timestamp()
    received_at = time.time()
    remaining = expires - received_at
    if not 300 < remaining <= 3660:
        # Diagnose clock/expiry failures without logging credentials or raw headers.
        try:
            parsed_date = parsedate_to_datetime(server_date)
            server_epoch = int(parsed_date.timestamp()) if parsed_date.tzinfo is not None else None
        except (TypeError, ValueError, OverflowError):
            server_epoch = None
        raise ValueError('GitHub read App returned an invalid token lifetime '
            f'(requestEpoch={now}, receivedEpoch={received_at:.3f}, '
            f'expiryEpoch={expires:.0f}, serverEpoch={server_epoch}, '
            f'remainingSeconds={remaining:.3f})')
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        print(f'::add-mask::{token}', flush=True)
    count('githubAppTokenRenewals')
    return token, expires


def token_for(url, fallback):
    """Replace only official same-repository Actions/Git reads, before expiry."""
    global _cached
    parsed = urllib.parse.urlsplit(url)
    prefix = f'/repos/{REPOSITORY}/'
    if (parsed.scheme != 'https' or parsed.netloc != 'api.github.com'
            or not parsed.path.startswith(prefix)
            or parsed.path[len(prefix):].split('/')[0] not in {'actions', 'git', 'contents', 'commits'}):
        return fallback
    configuration = tuple(os.environ.get(name, '') for name in ENVIRONMENT)
    if not any(configuration):
        return fallback
    app, installation, key = configuration
    if (not all(configuration) or not re.fullmatch(r'[1-9][0-9]{0,19}', app)
            or not re.fullmatch(r'[1-9][0-9]{0,19}', installation)
            or not Path(key).is_absolute() or Path(key).resolve(strict=True) != Path(key)
            or not Path(key).is_file()):
        raise ValueError('GitHub read App caller configuration is incomplete or invalid')
    if os.name != 'nt' and Path(key).stat().st_mode & 0o077:
        raise ValueError('GitHub read App private key must not be accessible to other users')
    count('githubAppCredentialLookups')
    with _lock:
        if _cached is None or _cached[0] != configuration or _cached[2] <= time.time() + 300:
            token, expires = _mint(configuration)
            _cached = configuration, token, expires
        return _cached[1]


# A repeated attempt lists every finished job again with all its steps. GitHub answers 502 when building one
# page takes about 10 s: 100 jobs took 2 s on attempt 1, 7 s on attempt 2 and never finished on attempt 3 of
# run 51168491456, which failed Runtime signing after 14 minutes of identical retries. This lives here and
# not in ci/reuse.py because that file is an input of 109 product phases.
_JOB_LISTING = re.compile(r"(https://api\.github\.com/repos/[^/?]+/[^/?]+/actions/runs/[1-9][0-9]*"
                          r"(?:/attempts/[1-9][0-9]*)?/jobs\?(?:filter=(?:latest|all)&)?)"
                          r"per_page=(100|20)&page=([1-9][0-9]*)")
_JOB_PAGE_PARTS = 5


def live_json(url, token):
    """``reuse.api_json``, reading a job page that GitHub cannot build in time in smaller parts."""
    try:
        return reuse.api_json(url, token)
    except urllib.error.HTTPError as error:
        match = _JOB_LISTING.fullmatch(url) if error.code in {500, 502, 504} else None
        if match is None:
            raise
        error.close()
    return _job_page_in_parts(match[1], int(match[2]), int(match[3]), token)


def _job_page_in_parts(listing, size, page, token):
    """The same job page joined from smaller pages.

    The parts must agree on the total, have exactly the expected lengths and never repeat a job, so a
    listing that changes between them is refused (as a retryable loss) instead of being joined.
    """
    part = size // _JOB_PAGE_PARTS
    start, total, rows = (page - 1) * _JOB_PAGE_PARTS, None, []
    for number in range(start + 1, start + 1 + _JOB_PAGE_PARTS):
        value = live_json(f"{listing}per_page={part}&page={number}", token)
        count, jobs = value.get("total_count"), value.get("jobs")
        if (type(count) is not int or count < 0 or not isinstance(jobs, list)
                or any(not isinstance(job, dict) or type(job.get("id")) is not int for job in jobs)):
            raise ValueError("GitHub returned a malformed job listing part")
        if total not in (None, count) or len(jobs) != min(part, max(0, count - (number - 1) * part)):
            raise ConnectionError("GitHub job listing changed while it was read in parts")
        total = count
        rows.extend(jobs)
        if number * part >= count:
            break
    if len({job["id"] for job in rows}) != len(rows):
        raise ConnectionError("GitHub job listing changed while it was read in parts")
    print(f"github-job-listing page={page} size={size} read in parts of {part}: {len(rows)} jobs",
          file=sys.stderr, flush=True)
    return {"total_count": total, "jobs": rows}


def api_json(url, token):
    # D48: immutable historical reads come from the reuse-authority pins when the job provides them,
    # before any credential is chosen; everything else is read live.
    pinned = pinned_read(url)
    return pinned if pinned is not None else live_json(url, token_for(url, token))


def paginated_items(url, key, token, *, request_json=None):
    # Renew at each page, not merely at the beginning of a long discovery call.
    result, page = [], 1
    separator = '&' if '?' in url else '?'
    while True:
        value = (api_json if request_json is None else request_json)(
            f'{url}{separator}per_page=100&page={page}', token).get(key)
        if not isinstance(value, list):
            raise ValueError(f'GitHub response is missing {key}')
        result.extend(value)
        if len(value) < 100:
            return result
        page += 1


def download_artifact(artifact, token):
    return reuse.download_artifact(artifact, token_for(artifact['archive_download_url'], token))


def download_artifact_to_file(artifact, token, destination, *, max_bytes):
    return reuse.download_artifact_to_file(artifact,
        token_for(artifact['archive_download_url'], token), destination, max_bytes=max_bytes)


REFERENCE_NAME = "runtime-references.json"
ORIGINAL_REFERENCE_NAME = "runtime-original-references.json"
SDK_REFERENCE_NAME = 'sdk-runtime-reference.json'
SDK_INPUT_REFERENCE_NAME = 'sdk-input-reference.json'
_ROOTS = {"product-resume-inputs", "product-resume-state", "runtime-state"}
_MEASUREMENTS = ContextVar('throughput_measurements', default=())
_MEASUREMENT_LOCK = Lock()
_VOLUMES = ContextVar('throughput_volumes', default=())


def count(name, amount=1):
    """Inclusive operation counters; never identifiers, arguments or credentials."""
    # Context propagation shares parent counters across bounded verifier threads.
    measurements = _MEASUREMENTS.get()
    if measurements:
        with _MEASUREMENT_LOCK:
            for counters in measurements:
                counters[name] = counters.get(name, 0) + amount


def report_api_error(error: urllib.error.HTTPError) -> None:
    """Report bounded classifications and numeric headers, never URLs or credentials."""
    details = {"status": error.code, "messageKind": "unclassified", "rateLimit": {}}
    for name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-used",
                 "x-ratelimit-reset", "retry-after"):
        value = error.headers.get(name, "") if error.headers else ""
        if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
            details["rateLimit"][name] = int(value)
    try:
        body = error.read(4096).lower()
        for phrase, kind in ((b"secondary rate limit", "secondary-rate-limit"),
                             (b"rate limit exceeded", "primary-rate-limit"),
                             (b"resource not accessible", "resource-not-accessible"),
                             (b"bad credentials", "bad-credentials")):
            if phrase in body:
                details["messageKind"] = kind
                break
    except (OSError, ValueError, AttributeError, TypeError):
        pass  # Diagnostic failure must not replace the original HTTP failure.
    print("github-api-error " + json.dumps(details, sort_keys=True), file=sys.stderr, flush=True)


def measured(operation):
    @wraps(operation)
    def timed(*args, **kwargs):
        if os.environ.get('CODEX_AGENT_THROUGHPUT_TRACE') != '1':
            return operation(*args, **kwargs)
        counters = {}
        token = _MEASUREMENTS.set((*_MEASUREMENTS.get(), counters))
        wall, cpu, succeeded = time.perf_counter(), time.process_time(), False
        try:
            result = operation(*args, **kwargs)
            succeeded = True
            return result
        except urllib.error.HTTPError as error:
            report_api_error(error)
            raise
        finally:
            _MEASUREMENTS.reset(token)
            print('throughput ' + json.dumps(dict(operation=operation.__name__, success=succeeded,
                elapsedSeconds=round(time.perf_counter() - wall, 6),
                processCpuSeconds=round(time.process_time() - cpu, 6),
                inclusiveCounters=counters), sort_keys=True), file=sys.stderr)
    return timed


@contextmanager
def measured_volume(operation, root):
    """Observe volume free space, not attributable bytes or unique APFS extents.

    Periodic sampling is at most 1 Hz, plus explicit operation endpoints.
    Nested contexts on this volume share the outer sampler and its observation.
    """
    if os.environ.get('CODEX_AGENT_THROUGHPUT_TRACE') != '1':
        yield
        return
    started, succeeded = time.perf_counter(), False
    lock, stop = Lock(), Event()
    state = {'sampleCount': 0, 'sampleErrors': 0, 'minimumObservedFreeBytes': None}
    token, thread, first, last, path = None, None, None, None, None

    def sample():
        try:
            free = shutil.disk_usage(path).free
        except Exception:
            with lock:
                state['sampleErrors'] += 1
            return None
        with lock:
            state['sampleCount'] += 1
            minimum = state['minimumObservedFreeBytes']
            state['minimumObservedFreeBytes'] = free if minimum is None else min(minimum, free)
        return free

    def poll():
        while not stop.wait(1):
            sample()

    try:
        path = Path(root)
        device = path.stat().st_dev
    except Exception:
        state['sampleErrors'] += 1
        path = None
    else:
        if device in _VOLUMES.get():
            yield
            return
        token = _VOLUMES.set((*_VOLUMES.get(), device))
        first = sample()
        try:
            thread = Thread(target=poll, name='throughput-volume', daemon=True)
            thread.start()
        except Exception:
            with lock:
                state['sampleErrors'] += 1
            thread = None
    try:
        yield
        succeeded = True
    finally:
        try:
            stop.set()
            if thread is not None:
                thread.join(timeout=2)
            stopped = thread is None or not thread.is_alive()
            if path is not None and stopped:
                last = sample()
            with lock:
                observation = dict(state)
            minimum = observation['minimumObservedFreeBytes']
            observation.update(operation=operation, success=succeeded, samplerStopped=stopped,
                elapsedSeconds=round(time.perf_counter() - started, 6), sampleIntervalSeconds=1,
                freeBytesAtStart=first, freeBytesAtEnd=last,
                observedFreeBytesDelta=None if first is None or last is None else last - first,
                maximumObservedFreeBytesDecrease=None if first is None or minimum is None else first - minimum)
            print('throughput-volume ' + json.dumps(observation, sort_keys=True), file=sys.stderr)
        except Exception:
            pass  # Diagnostics must never replace the operation's result or original exception.
        finally:
            if token is not None:
                _VOLUMES.reset(token)


_GIB = 1024 ** 3
# Measured in run 44833963449 job 136682707788 (hosted macOS arm64, one APFS
# volume for workspace and TMPDIR). Values are capacity controls only, never
# admission, cache or artifact authority.
#   * Original Apple uploads are ZIPs of mostly incompressible members:
#     extraction E ~= archive bytes S (19.94e9 archive -> ~21e9 extracted).
#   * The ephemeral admission pass (zip dropped after extraction) peaked at a
#     57.6e9 free-space decrease => ~30e9 Apple verifier/stage/SDK-input scratch
#     beyond the extracted package.
#   * The retained (non-ephemeral) pass peaked at 85.7e9 before any Xcode work:
#     zip + extraction + full byte-copied publication of both (~4.2 S) + inputs.
_APPLE_VERIFIER_SCRATCH = 30 * _GIB
_APPLE_SDK_INPUTS = 5 * _GIB
# Xcode DerivedData/test bundle for device builds; simulator additionally boots
# and installs into a CoreSimulator device. Unmeasured: the simulator job lost
# its runner and log (136682707819), so these stay conservative estimates.
_APPLE_XCODE_SCRATCH = {"ios-arm64": 12 * _GIB, "ios-simulator-arm64": 25 * _GIB}
_HEADROOM_RESERVE = 6 * _GIB
# Held (unpublished) package admission on a volume WITHOUT clones (hosted Linux collectors), measured after
# its archive is unlinked: restored stage, SDK-input and aggregate captures, private byte-copied verifier
# snapshots and the Kotlin execution replay. S89 sdk-collect-5 (run 48703332398, job 150081159653,
# ubuntu-24.04) used all 56,291,389,440 free bytes on that work inside the replay's final comparison, which
# extracts the two product archives (3,708,723,377 + 3,708,281,334 B uncompressed in upload 16535378966) and
# then only reads: peak <= 63.71e9 B < 60 GiB. Volumes with clones keep the macOS figures above.
_APPLE_HELD_VERIFICATION_BYTE_COPY = 60 * _GIB
# Hosted Linux toolchains no SDK collector or completion step uses (probe run 48824911045, ubuntu-24.04
# 20261129.29: 15.06e9 B by du, removed in 2 s). The Android SDK and .NET (18.58e9 B more) are removed only
# in the explicitly reviewed jobs below. Retained Android and installed consumers need them.
_UNUSED_HOSTED_LINUX_TOOLCHAINS = (
    "/usr/local/.ghcup", "/opt/ghc", "/opt/hostedtoolcache/CodeQL", "/usr/share/swift",
    "/usr/local/share/powershell", "/usr/local/share/chromium", "/opt/microsoft", "/opt/google", "/opt/az",
    "/opt/hostedtoolcache/go", "/opt/hostedtoolcache/PyPy", "/opt/hostedtoolcache/Ruby",
)
_IOS_COLLECTOR_TOOLCHAINS = ("/usr/local/lib/android", "/usr/share/dotnet")
# Hosted macOS jobs that admit and run the held iOS package (S91, run 49141656939: both sdk-ios-validation
# workers on macos-26 20261207.0551 had 78.05e9 B free after setup against an 83.91e9 B budget). Probe run
# 49245182804 (macos-26, 102.6e9 B free at start) measured what they never use: .NET 7.62e9 B (7 s), then six
# Xcodes besides the pinned 26.6, about 4.7e9 B and 50 s each. The Android SDK (14.7e9 B) stays: these jobs run
# the root Gradle build, whose codex-agent-core and codex-agent-sdk projects configure Android targets.
_MACOS_IOS_JOBS = frozenset({"sdk-ios-package", "sdk-ios-package-early", *(job + repeat for job in ("sdk-ios-validation", "sdk-ios-metadata")
                                                  for repeat in ("", "-retry-1", "-retry-2"))})
_MACOS_APPLICATIONS = Path("/Applications")
_UNUSED_HOSTED_MACOS_IOS_TOOLCHAINS = ("/Users/runner/.dotnet",)
_IOS_COLLECTORS = {"sdk-collect-5": "ios-package", "sdk-collect-9": "ios-validation",
                   "sdk-collect-10": "ios-metadata"}
# sdk-completion and sdk-catalog replay a fresh reference-only V and so hold a recaptured iOS package too (Linux
# budget S + 66 GiB = 90.8e9 B against an estimated ~75e9 B with Android and .NET kept, D53). Their state replay,
# like the iOS collectors', uses neither: Android tooling is reached only through the Android workers, a caller's
# Android metadata policy (never passed to these jobs) and the retained consumers. sdk-catalog never runs a consumer.
# sdk-completion keeps both whenever the plan elected a retained consumer: those run gradlew with ANDROID_HOME, and
# the installed consumers, in the same process while the package is held. With none elected, which is every full
# requalification (retained_android needs native_resume_full_reuse), nothing in the job uses them. Any value other
# than an exact "false" keeps them. These jobs free them only after the unused toolchains, and only if still short.
# sdk-partial-catalog runs the same replay without consumers, after a failed wave.
_RETAINED_CONSUMER_FLAGS = ("RETAINED_ANDROID", "RETAINED_NODE_JS", "RETAINED_CONSUMERS")
_CONSUMERLESS_REPLAY_JOBS = frozenset({"sdk-catalog", "sdk-partial-catalog"})
# A prior iOS package enters wave zero. Its full gate runs after the compact projection, then again
# during Runtime replay and full-state advancement, even for a collector with a scoped worker read.
_PACKAGE_REPLAY_COLLECTORS = {
    "sdk-collect-4": "native-package", "sdk-collect-7": "native-validation", "sdk-collect-8": "native-metadata",
    "sdk-collect-11": "core-binary", "sdk-collect-12": "core-package", "sdk-collect-13": "core-validation",
}


def native_clone_capable(*directories):
    """Probe whether an independent native clone works from the first to each other directory.

    Uses one private 1-byte file per directory pair; never creates hardlinks and
    removes only the probe files it created.
    """
    from products.restore import _clone_regular_file, _native_clone_operation
    if _native_clone_operation() is None or not directories:
        return False
    with tempfile.TemporaryDirectory(prefix=".codex-agent-clone-probe-", dir=directories[0]) as source_root:
        source = Path(source_root) / "source"
        source.write_bytes(b"\0")
        descriptor, metadata = _open_regular_file(source, "Clone probe source")
        try:
            for directory in directories[1:] or directories[:1]:
                with tempfile.TemporaryDirectory(prefix=".codex-agent-clone-probe-", dir=directory) as target:
                    parent = os.open(target, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                    try:
                        if not _clone_regular_file(descriptor, metadata, parent, "clone", 0o600):
                            return False
                    finally:
                        os.close(parent)
        finally:
            os.close(descriptor)
    return True


def sdk_ios_worker_required_free_bytes(target, *, package_archive_bytes, binary_archive_bytes=0, clones):
    """Peak additional free space an iOS V worker needs on its workspace volume.

    ``clones`` means publication/retention snapshots share extents (APFS same
    volume). Without clones each retained capture is held about twice more.
    """
    if target not in _APPLE_XCODE_SCRATCH:
        raise ValueError("iOS worker capacity requires an exact iOS validation target")
    for value in (package_archive_bytes, binary_archive_bytes):
        require_integer(value, "Apple original archive bytes", 0)
    if type(clones) is not bool:
        raise ValueError("Clone capability must be boolean")
    # A retained capture holds archive + extracted members (~2 S). Without
    # clones, staged publication and consumer retention each hold one more
    # full byte copy while the original capture is live (~4 S).
    held = 2 if clones else 4
    capture = held * package_archive_bytes + _APPLE_SDK_INPUTS
    verification = 2 * package_archive_bytes + _APPLE_SDK_INPUTS + _APPLE_VERIFIER_SCRATCH
    validation = (held * (package_archive_bytes + binary_archive_bytes) + _APPLE_SDK_INPUTS
                  + _APPLE_XCODE_SCRATCH[target])
    return max(capture, verification, validation) + _HEADROOM_RESERVE


def require_volume_headroom(root, required_bytes, *, stage):
    """Fail fast, before expensive work, when measured free space is insufficient.

    Never deletes anything; the caller's measured budget is reported verbatim.
    """
    require_integer(required_bytes, "Required free bytes", 0)
    if not isinstance(stage, str) or not stage:
        raise ValueError("Volume headroom requires a stage name")
    path = Path(root)
    free = shutil.disk_usage(path).free
    print('volume-headroom ' + json.dumps({"stage": stage, "device": path.stat().st_dev,
        "freeBytes": free, "requiredFreeBytes": required_bytes, "sufficient": free >= required_bytes},
        sort_keys=True), file=sys.stderr, flush=True)
    if free < required_bytes:
        raise ValueError(f"Insufficient free space for {stage}: {free} bytes free on {path}; "
                         f"{required_bytes} required by the measured storage budget. "
                         "Refusing before the expensive step instead of exhausting the runner disk.")
    return free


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
      identified by both job and SDK family. Consumerless replay jobs and the specific package
      verification jobs below can reclaim them as a second stage after the unused ones.
    - macOS, only in the hosted iOS jobs, in stages that stop once the budget fits: .NET, then every
      Xcode except the pinned DEVELOPER_DIR one and the image default (none when the pin is unclear).
    - Last, on either, if still short: this job's untrusted hydrated-evidence blobs on the same volume
      (hydrated_evidence.evict), since a later miss costs a re-read of the authenticated original.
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
        package_replay = stage == "apple-package-held-verification-byte-copy" and (
            job in {"runtime-aggregate-continuation", "runtime-signing-prepare-aggregate"}
            or job == "product-resume" and environ.get("CODEX_AGENT_COLD_APPLE_WORKSPACE") == "true"
            or job in _PACKAGE_REPLAY_COLLECTORS and environ.get("SDK_FAMILY") == _PACKAGE_REPLAY_COLLECTORS[job])
        if package_replay or job in _CONSUMERLESS_REPLAY_JOBS or job == "sdk-completion" and all(
                environ.get(flag) == "false" for flag in _RETAINED_CONSUMER_FLAGS):
            stages += (_IOS_COLLECTOR_TOOLCHAINS,)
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
    if free < required_bytes:
        # S95 sdk-collect-5 (run 49450360981, job 152618803499): every toolchain stage had run and the held iOS
        # verification still found 66.71e9 B free of 70.87e9 B. A fresh Runtime made the stored members and
        # package body about 35e9 B of this job-local storage, which no verdict depends on.
        import hydrated_evidence
        evicted = hydrated_evidence.evict(root, environ)
        if evicted is not None:
            removed.append(str(evicted))
            free = shutil.disk_usage(root).free
    print("hosted-toolchain-reclaim " + json.dumps({"stage": stage, "job": job, "runnerOs": runner_os,
        "beforeFreeBytes": before, "afterFreeBytes": free, "requiredFreeBytes": required_bytes,
        "reclaimed": before < required_bytes, "removed": removed}, sort_keys=True), file=sys.stderr, flush=True)
    return free


# Authenticated size of the elected iOS package upload P (d1de146e, run
# 44833963449). A start-of-job estimate only; exact uploads are rechecked by
# apple_capture_preflight() from their authenticated metadata before download.
MEASURED_IOS_PACKAGE_ARCHIVE_BYTES = 19_941_206_953


def sdk_ios_worker_preflight(target, roots, *, package_archive_bytes=MEASURED_IOS_PACKAGE_ARCHIVE_BYTES,
                             binary_archive_bytes=0, environ=None):
    """Refuse an iOS V worker up front when its measured peak cannot fit.

    ``roots`` are the workspace/temp/destination directories the worker writes;
    they must share one volume (otherwise clones cannot apply and the budget is
    the byte-copy one).
    """
    paths = [Path(root) for root in roots]
    if not paths or any(not path.is_dir() for path in paths):
        raise ValueError("iOS worker capacity requires existing workspace and temporary directories")
    same_volume = len({path.stat().st_dev for path in paths}) == 1
    clones = same_volume and native_clone_capable(*paths)
    required = sdk_ios_worker_required_free_bytes(target, package_archive_bytes=package_archive_bytes,
        binary_archive_bytes=binary_archive_bytes, clones=clones)
    stage = f"sdk-ios-validation-{target}" + ("" if clones else "-byte-copy")
    reclaim_hosted_toolchains(paths[0], required, stage=stage, environ=environ)
    return require_volume_headroom(paths[0], required, stage=stage)


def apple_capture_preflight(prepared_parent, destination_parent, archive_bytes, *, phase, compact=False,
                            held=False, environ=None):
    """Before downloading an Apple original upload: room for archive + extraction (+ copies).

    ``compact`` captures keep only the authenticated archive before projection:
    no full extraction and no published copy of the archive. Their projected
    members are budgeted separately, after authentication, from exact sizes.

    ``held`` captures (cold package admission) are consumed in place and never
    published: before download they need the archive plus its verification
    snapshot; their extraction is budgeted exactly by apple_extraction_preflight()
    once the snapshot is gone (S81: the 4S byte-copy budget refused a 56 GB runner),
    and their verification by apple_held_verification_preflight() once the archive
    is unlinked (S89). Only held captures pass ``environ`` to reclaim hosted space.
    """
    require_integer(archive_bytes, "Apple original archive bytes", 0)
    if type(compact) is not bool or type(held) is not bool:
        raise ValueError("Compact and held Apple capture flags must be boolean")
    if compact and held:
        raise ValueError("Held Apple capture is a full, unpublished capture")
    if environ is not None and not held:
        raise ValueError("Only a held Apple capture reclaims hosted toolchains")
    if held:
        # verified_zip_contents snapshots the whole archive before parsing it (S71: 2x archive peak).
        required, stage = 2 * archive_bytes + _HEADROOM_RESERVE, f"apple-{phase}-held-capture"
        reclaim_hosted_toolchains(Path(prepared_parent), required, stage=stage, environ=environ)
        return require_volume_headroom(Path(prepared_parent), required, stage=stage)
    if compact:
        # verified_zip_contents snapshots the whole archive before parsing it (S71: 2x archive peak).
        return require_volume_headroom(Path(prepared_parent), 2 * archive_bytes + _HEADROOM_RESERVE,
                                       stage=f"apple-{phase}-compact-capture")
    paths = [Path(prepared_parent), Path(destination_parent)]
    clones = len({path.stat().st_dev for path in paths}) == 1 and native_clone_capable(*paths)
    required = (2 if clones else 4) * archive_bytes + _HEADROOM_RESERVE
    return require_volume_headroom(paths[0], required, stage=f"apple-{phase}-capture"
                                   + ("" if clones else "-byte-copy"))


def apple_extraction_preflight(prepared_parent, extracted_bytes, *, phase, environ=None):
    """After authenticating a held capture's archive: room for its exact extracted members."""
    require_integer(extracted_bytes, "Apple original extracted bytes", 0)
    required, stage = extracted_bytes + _HEADROOM_RESERVE, f"apple-{phase}-held-extraction"
    reclaim_hosted_toolchains(Path(prepared_parent), required, stage=stage, environ=environ)
    return require_volume_headroom(Path(prepared_parent), required, stage=stage)


def apple_held_verification_bytes(*, clones):
    """Verification work a held package admission still needs once only its extraction remains."""
    if type(clones) is not bool:
        raise ValueError("Clone capability must be boolean")
    return _APPLE_SDK_INPUTS + _APPLE_VERIFIER_SCRATCH if clones else _APPLE_HELD_VERIFICATION_BYTE_COPY


def apple_held_verification_preflight(root, *, phase, environ=None):
    """After a held capture's archive is unlinked: room for its whole verification, measured now.

    S89: the capture and extraction budgets passed a 56.3 GB Linux collector, then the restored stage,
    SDK inputs, byte-copied verifier snapshots and execution replay exhausted it 21 minutes later.
    """
    root = Path(root)
    clones = native_clone_capable(root)
    required = apple_held_verification_bytes(clones=clones) + _HEADROOM_RESERVE
    stage = f"apple-{phase}-held-verification" + ("" if clones else "-byte-copy")
    reclaim_hosted_toolchains(root, required, stage=stage, environ=environ)
    return require_volume_headroom(root, required, stage=stage)


# Logical (expanded) size of a reference inventory: inherited files are read from the authenticated
# predecessor, so this is not an upload size. Runtime and SDK handoffs both carry the prior-failed iOS
# SDK aliases (S966 for SDK waves; S69 Runtime wave 1: 18.5 GiB with 4.67 GiB prior-failed-sdk), so every
# reference inventory shares one bound. Upload archive limits and the per-file bound are unchanged.
EXPANDED_REFERENCE_BYTES = 32 * 1024**3
REFERENCE_FILE_BYTES = 8 * 1024**3


def _exceeds_expanded_bounds(inventory):
    return (sum(row["bytes"] for row in inventory) > EXPANDED_REFERENCE_BYTES
            or any(row["bytes"] > REFERENCE_FILE_BYTES for row in inventory))


def _path(value):
    path = require_relative_path(value, "Runtime reference path")
    if path.split("/")[0] not in _ROOTS or "/" not in path:
        raise ValueError("Runtime reference is outside the original handoff roots")
    return path


def validate_references(value, state_wave, *, sdk_state_wave=None):
    value = require_exact_keys(value, {"schemaVersion", "base", "inventory", "references"},
                               "Runtime references")
    if require_integer(value["schemaVersion"], "Runtime references schema", 1) != 1:
        raise ValueError("Unsupported Runtime references schema")
    base_keys = {"artifactId", "artifactSha256", "stateWave"}
    if isinstance(value["base"], dict) and "referenceControlSha256" in value["base"]:
        base_keys.add("referenceControlSha256")
    if isinstance(value["base"], dict) and "sdkStateWave" in value["base"]:
        base_keys.add("sdkStateWave")
    if isinstance(value["base"], dict) and "runAttempt" in value["base"]:
        base_keys.add("runAttempt")
    base = require_exact_keys(value["base"], base_keys,
                              "Runtime reference base")
    require_integer(base["artifactId"], "Runtime reference upload ID", 1)
    require_sha256(base["artifactSha256"], "Runtime reference upload digest")
    if "runAttempt" in base:
        require_integer(base["runAttempt"], "Runtime reference original attempt", 1)
    if "referenceControlSha256" in base:
        require_sha256(base["referenceControlSha256"], "Runtime reference control digest")
    wave = require_integer(base["stateWave"], "Runtime reference base wave")
    sdk_order = (3, 1, 2, 6, 19, 4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18)
    base_sdk = (require_integer(base["sdkStateWave"], "SDK reference base wave", 1)
                if "sdkStateWave" in base else None)
    if sdk_state_wave is None:
        if base_sdk is not None or type(state_wave) is not int or not 0 <= wave < state_wave <= 5:
            raise ValueError("Runtime reference must identify a strictly earlier Runtime wave")
    elif (type(sdk_state_wave) is not int or sdk_state_wave not in sdk_order
            or type(state_wave) is not int or state_wave != 0
            or not 0 <= wave <= 5
            or base_sdk is not None and (type(base_sdk) is not int or base_sdk not in sdk_order
                or wave != 0 or sdk_order.index(base_sdk) >= sdk_order.index(sdk_state_wave))):
        raise ValueError("SDK reference must identify a strictly earlier campaign wave")
    inventory = require_sorted_unique_records(value["inventory"], "Runtime reference inventory")
    if not inventory or len(inventory) > 16_384:
        raise ValueError("Runtime reference inventory exceeds its fixed bound")
    files = {}
    for record in inventory:
        validate_file_record(record, "Runtime reference file", with_kind=False, allow_empty=True)
        files[_path(record["relativePath"])] = record
    if _exceeds_expanded_bounds(inventory):
        raise ValueError("Expanded Runtime reference inventory exceeds the transport byte bounds")
    references = require_sorted_unique_records(value["references"], "Runtime references")
    if not references:
        raise ValueError("Runtime reference transport requires inherited files")
    for record in references:
        require_exact_keys(record, {"relativePath", "sourcePath", "bytes", "sha256"},
                           "Runtime reference")
        _path(record["sourcePath"])
        target = _path(record["relativePath"])
        if {key: record[key] for key in ("relativePath", "bytes", "sha256")} != files.get(target):
            raise ValueError("Runtime reference differs from its exact file inventory")
    return value


def _created_file_mode():
    """Mode an ordinary ``open('xb')`` would create, observed without touching the umask."""
    directory = tempfile.mkdtemp(prefix="codex-agent-mode-probe-")
    try:
        descriptor = os.open(os.path.join(directory, "probe"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            return os.fstat(descriptor).st_mode & 0o777
        finally:
            os.close(descriptor)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _clone_exact(descriptor, before, destination, destination_directory):
    """Clone-first verified copy; return the clone digest, or None when unsupported."""
    from products.restore import _clone_regular_file, _native_clone_operation
    if _native_clone_operation() is None:
        return None
    if destination_directory is None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        parent = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        # Pin the umask-derived mode ordinary exclusive creation would give,
        # not the source mode that fclonefileat would otherwise copy.
        mode = _created_file_mode()
    else:
        parent, mode = destination_directory, 0o600
    try:
        if not _clone_regular_file(descriptor, before, parent, destination.name, mode):
            return None
        target = os.open(destination.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
    finally:
        if destination_directory is None:
            os.close(parent)
    try:
        digest, remaining = hashlib.sha256(), before.st_size
        with os.fdopen(target, "rb", closefd=False) as cloned:
            while remaining:
                chunk = cloned.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("Runtime reference clone was truncated")
                digest.update(chunk)
                remaining -= len(chunk)
            if cloned.read(1) or _stat_identity(before) != _stat_identity(os.fstat(descriptor)):
                raise ValueError("Runtime reference source changed during resolution")
    finally:
        os.close(target)
    return digest


def _copy_exact(source, destination, record, *, destination_directory=None):
    descriptor, before = _open_regular_file(source, "Runtime reference source", reject_symlink_parents=True)
    try:
        if before.st_size != record["bytes"]:
            raise ValueError("Runtime reference source size differs from its immutable identity")
        if destination_directory is not None:
            require_relative_path(destination.name, "Runtime reference destination member")
        digest = _clone_exact(descriptor, before, destination, destination_directory)
        if digest is not None:
            # The private clone's own bytes are hashed; it shares extents only
            # until either file is written, never an inode or writable alias.
            if "sha256:" + digest.hexdigest() != record["sha256"]:
                raise ValueError("Runtime reference source digest differs from its immutable identity")
            count('verifiedCloneBytes', record['bytes'])
            count('verifiedClones')
            return
        if destination_directory is None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            output = destination.open("xb")
        else:
            # Cache publication holds the verified parent descriptor through
            # creation and rename; caller-controlled parents cannot redirect it.
            output = os.fdopen(os.open(destination.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                       0o600, dir_fd=destination_directory), "wb")
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb", closefd=False) as incoming, output as outgoing:
            remaining = before.st_size
            while remaining:
                chunk = incoming.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("Runtime reference source was truncated")
                digest.update(chunk)
                outgoing.write(chunk)
                remaining -= len(chunk)
            if incoming.read(1) or _stat_identity(before) != _stat_identity(os.fstat(descriptor)):
                raise ValueError("Runtime reference source changed during resolution")
        if "sha256:" + digest.hexdigest() != record["sha256"]:
            raise ValueError("Runtime reference source digest differs from its immutable identity")
        count('verifiedCopyBytes', record['bytes'])
        count('verifiedCopies')
    finally:
        os.close(descriptor)


def stage_reference_handoff(handoff, base_root, base_capture, destination, *, state_wave, sdk_state_wave=None):
    """Emit only changed files and exact references; never mutate the full handoff."""
    transport = load_canonical_json_bytes(read_regular_file_bytes(
        base_capture, max_bytes=PRODUCT_JSON_LIMIT, reject_symlink_parents=True))
    artifact = transport["artifact"]
    base = {"artifactId": artifact["id"], "artifactSha256": artifact["digest"],
            "stateWave": transport.get("stateWave", 0)}
    if "captureProducer" in transport:
        base["runAttempt"] = transport["captureProducer"]["runAttempt"]
    if "sdkStateWave" in transport:
        base["sdkStateWave"] = transport["sdkStateWave"]
    if "referenceControlSha256" in transport:
        base["referenceControlSha256"] = transport["referenceControlSha256"]
    inventory = regular_file_inventory(handoff, allow_empty=True)
    # A canonical object absent from the next handoff cannot be needed as that
    # object. Keep controls and cross-directory copies of needed objects eligible
    # for exact content matching, without hashing unrelated old product bodies.
    object_path = re.compile(r"(?:^|/)(v1/objects/sha256/[0-9a-f]{64}/[0-9a-f]{64}\.zip)$")
    needed = {match[1] for row in inventory if (match := object_path.search(row["relativePath"]))}
    excluded = set()
    for directory, _, names in os.walk(base_root, followlinks=False):
        for name in names:
            relative = (Path(directory) / name).relative_to(base_root).as_posix()
            match = object_path.search(relative)
            if match and match[1] not in needed:
                excluded.add(relative)
    original = regular_file_inventory(base_root, allow_empty=True, excluded_paths=excluded)
    by_content = {}
    for record in original:
        by_content.setdefault((record["bytes"], record["sha256"]), record["relativePath"])
    references = [{**record, "sourcePath": by_content[(record["bytes"], record["sha256"])]}
                  for record in inventory if (record["bytes"], record["sha256"]) in by_content]
    if not references:
        raise ValueError("Runtime reference export has no existing immutable files")
    value = validate_references({"schemaVersion": 1, "base": base,
                                "inventory": inventory, "references": references}, state_wave, sdk_state_wave=sdk_state_wave)
    inherited = {record["relativePath"] for record in references}
    with tempfile.TemporaryDirectory(prefix="runtime-reference-export-") as temporary:
        prepared = Path(temporary).resolve() / "handoff"
        prepared.mkdir()
        for record in inventory:
            if record["relativePath"] not in inherited:
                _copy_exact(Path(handoff) / record["relativePath"], prepared / record["relativePath"], record)
        write_canonical_json(prepared / REFERENCE_NAME, value)
        if (regular_file_inventory(handoff, allow_empty=True) != inventory
                or regular_file_inventory(base_root, allow_empty=True, excluded_paths=excluded) != original):
            raise ValueError("Runtime reference export inputs changed")
        publish_regular_tree(prepared, destination, allow_empty=True)
    return value


def selected_reference_paths(value, *, omit_sdk_ios_binary=False, completed_frozen=None,
                             omit_resume_input_aliases=False):
    """Select physical bodies while retaining all authenticated controls.

    The full authenticated manifest still declares every preserved byte. This
    selects materialization only. An unrelated iOS worker scope grants no phase
    trust; a completed native proof may separately defer its exact Runtime bodies.
    Concrete legacy members remain present. New original references make the
    large binary and its aliases selectable before downloading any body.

    Scoped SDK workers read the current plan and product-resume-state, never
    the earlier input snapshots. Omit only their redundant reference targets;
    physical source members and the complete authenticated state remain intact.
    """
    if type(omit_sdk_ios_binary) is not bool or type(omit_resume_input_aliases) is not bool:
        raise ValueError("SDK reference selection must be boolean")
    deferred = frozenset()
    if completed_frozen is not None:
        from reuse_qualification import CompletedFrozenReuse
        if type(completed_frozen) is not CompletedFrozenReuse:
            raise ValueError("Deferred Runtime objects require native completed evidence")
        # Legacy handoffs still use the ordinary body-backed Contract verifier.
        # The small manifest only selects transport; native semantic admission
        # independently authenticates all of its bytes before planning.
        contract_controls = any(row['relativePath'] ==
            'product-resume-state/authenticated-contract/contract-input/contract-manifest.json'
            for row in value['inventory'])
        deferred = completed_frozen.deferred_objects(include_contract=contract_controls)
    bodies = {(row['bytes'], row['sha256']) for row in value['inventory']
        if omit_sdk_ios_binary and row['relativePath'].startswith(
            'product-resume-state/prior-failed-sdk/sdk-ios/binary/ios/original/shard/')
        and '/v1/objects/sha256/' in row['relativePath'] and row['relativePath'].endswith('.zip')}
    inherited = {row['relativePath'] for row in value['references']}
    # These carriers verify or sign their entire original capture, including the
    # shard ZIP whose digest also names a deferred object. Keep every such copy.
    complete = ('/sdk-apple-validation-evidence/', '/sdk-maven-evidence/', '/sdk-metadata-evidence/')
    return {row['relativePath'] for row in value['inventory']
        if row['relativePath'] not in inherited or
        ((row['bytes'], row['sha256']) not in bodies
         and (row['sha256'] not in deferred or any(name in row['relativePath'] for name in complete))
         and not (omit_resume_input_aliases
                  and row['relativePath'].startswith('product-resume-inputs/')
                  and row['relativePath'] != 'product-resume-inputs/plan/impact-plan.json'))}


def validate_sdk_input_source(value):
    """Validate a locator; the caller must independently authorize its selection."""
    from products.receipt import validate_producer
    source = require_exact_keys(value, {'artifactId', 'artifactSha256', 'producer',
        'workflowSha'}, 'SDK original source')
    require_integer(source['artifactId'], 'SDK Runtime original artifact ID', 1)
    require_sha256(source['artifactSha256'], 'SDK original artifact digest')
    import re
    if type(source['workflowSha']) is not str or re.fullmatch('[0-9a-f]{40}', source['workflowSha']) is None:
        raise ValueError('SDK original workflow is not exact')
    validate_producer(source['producer'])
    return source


def validate_sdk_runtime_source(value):
    source = require_exact_keys(value, {'artifactId', 'artifactSha256', 'producer',
        'workflowSha', 'buildKey', 'metadataReceiptSha256'}, 'SDK Runtime original source')
    validate_sdk_input_source({key: source[key] for key in
        ('artifactId', 'artifactSha256', 'producer', 'workflowSha')})
    for field in ('buildKey', 'metadataReceiptSha256'):
        require_sha256(source[field], 'SDK Runtime original ' + field)
    return source


def validate_sdk_input_binding(value):
    value = require_exact_keys(value, {'schemaVersion', 'source', 'runtimeSource',
        'planSha256'}, 'SDK input binding')
    if type(value['schemaVersion']) is not int or value['schemaVersion'] != 1:
        raise ValueError('Unsupported SDK input binding schema')
    validate_sdk_input_source(value['source'])
    validate_sdk_runtime_source(value['runtimeSource'])
    require_sha256(value['planSha256'], 'SDK input binding plan digest')
    return value


def sdk_input_binding(archive, physical):
    """Read a bounded control-only envelope after complete ZIP authentication."""
    paths = {row['relativePath'] for row in physical}
    if SDK_INPUT_REFERENCE_NAME not in paths:
        return None
    plan_name = 'runtime-capture/plan/impact-plan.json'
    if paths != {SDK_INPUT_REFERENCE_NAME, plan_name}:
        raise ValueError('SDK input binding must contain only reference and current plan')
    import zipfile
    with zipfile.ZipFile(archive) as zipped:
        if zipped.getinfo(SDK_INPUT_REFERENCE_NAME).file_size > PRODUCT_JSON_LIMIT:
            raise ValueError('SDK input binding exceeds its control bound')
        value = validate_sdk_input_binding(load_canonical_json_bytes(zipped.read(SDK_INPUT_REFERENCE_NAME)))
    if next(row['sha256'] for row in physical if row['relativePath'] == plan_name) != value['planSha256']:
        raise ValueError('SDK input binding differs from its current plan')
    return value


def validate_sdk_runtime_reference(value):
    """Current-plan SDK transport may refer to its exact original Runtime upload."""
    value = require_exact_keys(value, {'schemaVersion', 'source', 'inventory'}, 'SDK Runtime reference')
    if type(value['schemaVersion']) is not int or value['schemaVersion'] != 1:
        raise ValueError('Unsupported SDK Runtime reference schema')
    validate_sdk_runtime_source(value['source'])
    inventory = require_sorted_unique_records(value['inventory'], 'SDK Runtime logical inventory')
    if not inventory or len(inventory) > 16_384:
        raise ValueError('SDK Runtime reference exceeds the member bound')
    for row in inventory:
        validate_file_record(row, 'SDK Runtime reference file', with_kind=False, allow_empty=True)
        path = require_relative_path(row['relativePath'], 'SDK Runtime reference path')
        if path.split('/')[0] not in {'runtime-capture', 'sdk-inputs'} or '/' not in path:
            raise ValueError('SDK Runtime reference changes the standard input layout')
    if _exceeds_expanded_bounds(inventory):
        raise ValueError('SDK Runtime reference exceeds the byte bound')
    if not any(row['relativePath'].startswith('runtime-capture/original/') for row in inventory):
        raise ValueError('SDK Runtime reference has no original body')
    return value


def sdk_runtime_reference_inventory(archive, physical):
    """Read only after complete enclosing ZIP authentication; return logical files."""
    if SDK_REFERENCE_NAME not in {row['relativePath'] for row in physical}:
        return None
    import zipfile
    with zipfile.ZipFile(archive) as zipped:
        if zipped.getinfo(SDK_REFERENCE_NAME).file_size > PRODUCT_JSON_LIMIT:
            raise ValueError('SDK Runtime reference exceeds its control bound')
        value = validate_sdk_runtime_reference(load_canonical_json_bytes(zipped.read(SDK_REFERENCE_NAME)))
    expected = [row for row in value['inventory']
                if not row['relativePath'].startswith('runtime-capture/original/')]
    if [row for row in physical if row['relativePath'] != SDK_REFERENCE_NAME] != expected:
        raise ValueError('SDK Runtime reference has missing, overlapping or unexpected concrete bytes')
    return value


def resolve_reference_handoff(original, base_root, value, *, state_wave, sdk_state_wave=None,
                              selected_paths=None, capture_source=None):
    """Resolve a freshly authenticated base; caller must still admit all phases."""
    if (base_root is None) != (capture_source is not None):
        raise ValueError("Runtime references require exactly one private source")
    value = validate_references(value, state_wave, sdk_state_wave=sdk_state_wave)
    referenced = {record["relativePath"] for record in value["references"]}
    materialized = regular_file_inventory(original, allow_empty=True, excluded_paths=(REFERENCE_NAME,))
    if materialized != [record for record in value["inventory"] if record["relativePath"] not in referenced]:
        raise ValueError("Runtime reference delta has missing, overlapping or unexpected files")
    selected = [record for record in value["references"]
                if selected_paths is None or record['relativePath'] in selected_paths]
    if capture_source is not None:
        # The same authenticated reader may write straight into private custody;
        # the complete inventory below still rejects missing or altered bytes.
        capture_source(selected, Path(original))
    else:
        for record in selected:
            _copy_exact(Path(base_root) / record["sourcePath"], Path(original) / record["relativePath"], record)
    (Path(original) / REFERENCE_NAME).unlink()
    inventory = [row for row in value['inventory'] if selected_paths is None or row['relativePath'] in selected_paths]
    if regular_file_inventory(original, allow_empty=True) != inventory:
        raise ValueError("Resolved Runtime reference inventory differs from the frozen bytes")
    return inventory


def validate_original_references(value):
    """Validate locators only; caller authenticates the enclosing upload first."""
    from products.receipt import validate_phase_receipt
    from products.registry import PHASE_INSTANCE_IDS, PhaseInstanceId
    from sdk_phase import SDK_FAMILY_INSTANCES, completed_recovery_folder
    value = require_exact_keys(value, {"schemaVersion", "inventory", "sources", "references"},
                               "Runtime original references")
    if value["schemaVersion"] not in (1, 2, 3) or type(value["schemaVersion"]) is not int:
        raise ValueError("Unsupported Runtime original references schema")
    inventory = require_sorted_unique_records(value["inventory"], "Original reference inventory")
    if not inventory or len(inventory) > 16_384:
        raise ValueError("Original reference inventory exceeds its fixed bound")
    files = {}
    for record in inventory:
        validate_file_record(record, "Original reference file", with_kind=False, allow_empty=True)
        if record["relativePath"].split("/")[0] not in {"product-resume-inputs", "product-resume-state"}:
            raise ValueError("Original reference inventory has unexpected roots")
        files[_path(record["relativePath"])] = record
    if _exceeds_expanded_bounds(inventory):
        raise ValueError("Original reference inventory exceeds the transport byte bounds")
    sources = require_sorted_unique_records(value["sources"], "Original reference sources")
    if len(sources) > {1: 47, 2: 48, 3: 49 + len(SDK_FAMILY_INSTANCES["native-package"])}[value["schemaVersion"]]:
        raise ValueError("Original references exceed the registered Runtime source bound")
    by_source = {}
    for source in sources:
        require_exact_keys(source, {"relativePath", "kind", "receipt", "artifactId", "artifactSha256"},
                           "Original reference source")
        receipt = validate_phase_receipt(source["receipt"])
        instance = PhaseInstanceId(*(receipt[key] for key in ("product", "component", "phase", "target")))
        sdk_binary = (value["schemaVersion"] in (2, 3) and source["kind"] == "sdk-binary"
                      and instance == PhaseInstanceId("sdk", "sdk-ios", "binary", "ios"))
        sdk_package = (value["schemaVersion"] == 3 and source["kind"] == "sdk-package"
                       and (instance == PhaseInstanceId("sdk", "sdk-ios", "package", "ios")
                            or instance in SDK_FAMILY_INSTANCES["native-package"]))
        if instance not in PHASE_INSTANCE_IDS or instance.product != "runtime" and not (sdk_binary or sdk_package):
            raise ValueError("Original reference is not a registered Runtime phase")
        if sdk_binary:
            prefix = "product-resume-state/prior-failed-sdk/sdk-ios/binary/ios/original"
        elif sdk_package:
            prefix = (f"product-resume-state/{completed_recovery_folder(instance)}/"
                      f"{instance.component}/package/{instance.target}/original")
        elif source["kind"] == "phase":
            prefix = (f"product-resume-state/prior-failed-runtime/{instance.component}/{instance.phase}/"
                      f"{instance.target}/phases/{instance.phase}/original")
        elif source["kind"] == "aggregate" and instance == PhaseInstanceId(
                "runtime", "runtime-aggregate", "metadata", "aggregate"):
            from products.inventory import canonical_json_bytes, sha256_bytes
            prefix = ("product-resume-state/runtime-aggregate-release-evidence/0/handoffs/"
                      + sha256_bytes(canonical_json_bytes(receipt))[7:])
        else:
            raise ValueError("Original reference source kind differs from its phase")
        if source["relativePath"] != prefix:
            raise ValueError("Original reference source changes its registered destination")
        require_integer(source["artifactId"], "Original reference upload ID", 1)
        require_sha256(source["artifactSha256"], "Original reference upload SHA")
        by_source[prefix] = source
    references = require_sorted_unique_records(value["references"], "Original member references")
    mappings = {row["relativePath"]: row for row in references}
    targets = {row["relativePath"] for row in references}
    if not references:
        raise ValueError("Original reference transport has no references")
    used = set()
    for row in references:
        require_exact_keys(row, {"relativePath", "source", "sourcePath", "bytes", "sha256"},
                           "Original member reference")
        target = _path(row["relativePath"])
        if {key: row[key] for key in ("relativePath", "bytes", "sha256")} != files.get(target):
            raise ValueError("Original member reference changes its qualified inventory")
        source_path = require_relative_path(row["sourcePath"], "Original reference member")
        if row["source"] is None:
            source = files.get(_path(source_path))
            if (source_path in targets or source is None
                    or any(source[key] != row[key] for key in ("bytes", "sha256"))):
                raise ValueError("Local reference is missing, cyclic or changes byte identity")
        else:
            prefix = _path(row["source"])
            primary = prefix + "/" + source_path
            primary_file = files.get(primary)
            primary_reference = mappings.get(primary)
            if (prefix not in by_source or primary_file is None or primary_reference is None
                    or primary_reference.get("source") != prefix
                    or primary_reference.get("sourcePath") != source_path
                    or any(primary_file[key] != row[key] for key in ("bytes", "sha256"))):
                raise ValueError("Original member reference changes its registered source path")
            if by_source[prefix]["kind"] == "phase" and source_path.startswith("inputs/"):
                raise ValueError("Original phase reference includes unretained predecessor inputs")
            if by_source[prefix]["kind"] in {"sdk-binary", "sdk-package"} and not source_path.startswith("shard/"):
                raise ValueError("SDK original references are limited to their authenticated binary shard")
            used.add(prefix)
    if used != set(by_source):
        raise ValueError("Original reference transport has unused source locators")
    return value


def stage_original_reference_handoff(roots, sources, destination):
    """Keep one concrete copy of local bytes; leave immutable originals upstream."""
    if set(roots) != {"product-resume-inputs", "product-resume-state"}:
        raise ValueError("Initial original references require both original roots")
    inventory, paths = [], {}
    for name, root in roots.items():
        if name not in {"product-resume-inputs", "product-resume-state"}:
            raise ValueError("Initial original reference has unexpected roots")
        for row in regular_file_inventory(root, allow_empty=True):
            path = name + "/" + row["relativePath"]
            inventory.append({**row, "relativePath": path})
            paths[path] = Path(root) / row["relativePath"]
    inventory.sort(key=lambda row: row["relativePath"])
    upstream = {}
    for row in inventory:
        prefix = next((source["relativePath"] for source in sources
                       if row["relativePath"].startswith(source["relativePath"] +
                           ("/shard/" if source["kind"] in {"sdk-binary", "sdk-package"} else "/"))), None)
        if prefix is not None:
            upstream.setdefault((row["bytes"], row["sha256"]),
                                (prefix, row["relativePath"][len(prefix) + 1:]))
    references, concrete, contents, used = [], [], {}, set()
    for row in inventory:
        prefix = next((source["relativePath"] for source in sources
                       if row["relativePath"].startswith(source["relativePath"] +
                           ("/shard/" if source["kind"] in {"sdk-binary", "sdk-package"} else "/"))), None)
        identity = row["bytes"], row["sha256"]
        if prefix is not None:
            references.append({**row, "source": prefix,
                               "sourcePath": row["relativePath"][len(prefix) + 1:]})
            used.add(prefix)
        elif identity in upstream:
            source, path = upstream[identity]
            references.append({**row, "source": source, "sourcePath": path})
            used.add(source)
        elif identity in contents:
            references.append({**row, "source": None, "sourcePath": contents[identity]})
        else:
            concrete.append(row)
            contents[identity] = row["relativePath"]
    schema = (3 if any(source["kind"] == "sdk-package" for source in sources) else
              2 if any(source["kind"] == "sdk-binary" for source in sources) else 1)
    value = validate_original_references({"schemaVersion": schema,
        "inventory": inventory,
        "sources": sorted((source for source in sources if source["relativePath"] in used),
                          key=lambda row: row["relativePath"]), "references": references})
    with tempfile.TemporaryDirectory(prefix="runtime-original-reference-export-") as temporary:
        prepared = Path(temporary).resolve() / "handoff"
        prepared.mkdir()
        for row in concrete:
            _copy_exact(paths[row["relativePath"]], prepared / row["relativePath"], row)
        write_canonical_json(prepared / ORIGINAL_REFERENCE_NAME, value)
        after = sorted(({**row, "relativePath": name + "/" + row["relativePath"]}
                        for name, root in roots.items()
                        for row in regular_file_inventory(root, allow_empty=True)),
                       key=lambda row: row["relativePath"])
        if after != inventory:
            raise ValueError("Original reference export inputs changed")
        publish_regular_tree(prepared, destination, allow_empty=True)
    return value


def resolve_original_reference_handoff(original, value, capture_source, *, selected_paths=None):
    """Resolve qualified members, then let existing admission replay authenticate phases."""
    value = validate_original_references(value)
    targets = {row["relativePath"] for row in value["references"]}
    if regular_file_inventory(original, allow_empty=True, excluded_paths=(ORIGINAL_REFERENCE_NAME,)) != [
            row for row in value["inventory"] if row["relativePath"] not in targets]:
        raise ValueError("Original reference delta has missing, overlapping or unexpected files")
    for source in value["sources"]:
        records = [row for row in value['references'] if row['source'] == source['relativePath']
                   and (selected_paths is None or row['relativePath'] in selected_paths)]
        if records:
            capture_source(source, records, Path(original))
    for row in value["references"]:
        if row["source"] is None and (selected_paths is None or row['relativePath'] in selected_paths):
            _copy_exact(Path(original) / row["sourcePath"], Path(original) / row["relativePath"], row)
    inventory = [row for row in value['inventory'] if selected_paths is None or row['relativePath'] in selected_paths]
    if regular_file_inventory(original, allow_empty=True, excluded_paths=(ORIGINAL_REFERENCE_NAME,)) != inventory:
        raise ValueError("Resolved original reference inventory differs from its frozen bytes")
    (Path(original) / ORIGINAL_REFERENCE_NAME).unlink()
    return inventory


# --- D48: authority-pinned immutable GitHub reads -------------------------------------------------
# Authority-pinned responses for immutable GitHub REST reads (D48).
#
# Every validation job used to re-observe the same completed historical CI attempts, which emptied the
# shared 5000/h installation quota in about 17 minutes (S72). The coordinator now fetches those reads once
# per rotation, checks that each response is immutable, and commits the exact response bytes, digested by
# sha256, to the protected reuse-authority branch. The branch reaches every job through the
# restore-reuse-qualification action checkout, so serving a pinned read costs no REST quota.
#
# Only these historical observations can be pinned or served:
#
# - a completed workflow run attempt, and its exact pages of completed jobs;
# - a completed job;
# - a Git commit addressed by its own SHA.
# Pull requests stay live even after merge. The observers read branch and repository fields.
#
# Everything else, such as artifacts, comparisons, commit associations and live runs, is always read live. A
# missing or unconfigured pin falls back to the live read. The executing run keeps its fresh
# observations, including when a partial rerun reconciles older attempts.

PINNED_READS_ENVIRONMENT = "CODEX_AGENT_PINNED_READS"
_PINNED_REPOSITORY = "codex-agent-labs/codex-agent"
PINNED_READS_MANIFEST = "manifest.json"
# The approved verifier independently binds the reviewed index. A previous
# step can replace BOTH job environment values. Refresh this pin before
# sealing the verifier whenever the protected response set changes.
PINNED_READS_SHA256 = "f46cb8dded09e0e00a9f87d18e9bfbdc1cd27d6c85d922e7b83d211d36dcf130"
_PINNED_SCHEMA_VERSION = 1
_PINNED_MAX_BODY_BYTES = 16 * 1024 * 1024
_PINNED_MAX_READS = 4096

_PINNED_PREFIX = f"/repos/{_PINNED_REPOSITORY}/"
_PINNED_PAGE = r"\?per_page=100&page=[1-9][0-9]{0,3}"
_PINNED_SHAPES = (
    ("attempt", re.compile(r"actions/runs/([1-9][0-9]{0,19})/attempts/([1-9][0-9]{0,3})")),
    ("attempt-jobs", re.compile(r"actions/runs/([1-9][0-9]{0,19})/attempts/([1-9][0-9]{0,3})/jobs" + _PINNED_PAGE)),
    ("job", re.compile(r"actions/jobs/([1-9][0-9]{0,19})")),
    ("commit", re.compile(r"git/commits/([0-9a-f]{40})")),
)


class _PinnedReadState:
    """Process bookkeeping only. Never supply verifier policy or response digests."""

    def __init__(self):
        self.lock = Lock()
        self.configuration: tuple[str, str] | None = None
        self.reported: set[str] = set()

    def first_miss(self, key: str) -> bool:
        with self.lock:
            if key in self.reported:
                return False
            self.reported.add(key)
            return True


_pinned_state = _PinnedReadState()


def pinnable_key(url: str) -> tuple[str, str, tuple[str, ...]] | None:
    """The exact pinnable request key (path?query), its shape and captured identities, or None."""
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "api.github.com" or parts.fragment
            or not parts.path.startswith(_PINNED_PREFIX)):
        return None
    relative = parts.path[len(_PINNED_PREFIX):] + (f"?{parts.query}" if parts.query else "")
    for shape, pattern in _PINNED_SHAPES:
        match = pattern.fullmatch(relative)
        if match is not None:
            return parts.path + (f"?{parts.query}" if parts.query else ""), shape, match.groups()
    return None


def _pinned_completed(value: object) -> bool:
    return isinstance(value, dict) and value.get("status") == "completed" and value.get("conclusion") is not None


def check_immutable_read(url: str, body: bytes) -> object:
    """Parse a response and prove it has one of the immutable pinnable shapes; raise otherwise."""
    key = pinnable_key(url)
    if key is None:
        raise ValueError("GitHub read is not a pinnable immutable shape")
    _, shape, identity = key
    if len(body) > _PINNED_MAX_BODY_BYTES:
        raise ValueError("Pinned GitHub response is too large")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Pinned GitHub response is not an object")
    if shape == "attempt":
        if (not _pinned_completed(value) or value.get("id") != int(identity[0])
                or value.get("run_attempt") != int(identity[1])):
            raise ValueError("Pinned run attempt is not the exact completed attempt")
        # GitHub changes the live PR head and drops the association on merge.
        # Never keep an old live binding that could bypass durable association checks.
        if value.get("pull_requests"):
            raise ValueError("Pinned attempt carries a mutable PR association")
    elif shape == "attempt-jobs":
        jobs = value.get("jobs")
        count = value.get("total_count")
        offset = (int(url.rsplit("=", 1)[1]) - 1) * 100
        if (not isinstance(jobs, list) or type(count) is not int or count < offset
                or len(jobs) != min(100, count - offset)
                or any(not _pinned_completed(job) or job.get("run_id") != int(identity[0])
                       or job.get("run_attempt") != int(identity[1]) for job in jobs)):
            raise ValueError("Pinned job page is not the exact completed attempt's jobs")
    elif shape == "job":
        if (not _pinned_completed(value) or value.get("id") != int(identity[0])
                or any(type(value.get(k)) is not int or value[k] < 1 for k in ("run_id", "run_attempt"))):
            raise ValueError("Pinned job is not the exact completed job")
    elif shape == "commit":
        if value.get("sha") != identity[0]:
            raise ValueError("Pinned Git commit is not addressed by its own SHA")
    return value


def _pinned_regular(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > _PINNED_MAX_BODY_BYTES:
        raise ValueError("Pinned GitHub read is not a bounded regular file")
    return path.read_bytes()


def _pinned_load() -> tuple[dict[str, str], Path] | None:
    configured = os.environ.get(PINNED_READS_ENVIRONMENT, "")
    if not configured:
        return None
    digest = PINNED_READS_SHA256
    if os.environ.get("CODEX_AGENT_PINNED_READS_SHA256") != digest:
        raise ValueError("Pinned read manifest differs from the approved verifier")
    with _pinned_state.lock:
        if _pinned_state.configuration not in (None, (configured, digest)):
            raise ValueError("Pinned read configuration changed during verification")
        # Revalidate the small index. No mutable mapping in the running process
        # can become an alternative source of approved response hashes.
        root = Path(configured)
        if (not root.is_absolute() or not root.is_dir()
                or os.path.normcase(str(root.resolve(strict=True))) != os.path.normcase(str(root))):
            raise ValueError("Pinned GitHub reads must be an exact absolute directory")
        raw = _pinned_regular(root / PINNED_READS_MANIFEST)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Pinned GitHub read manifest differs from protected approval")
        manifest = json.loads(raw)
        reads = manifest.get("reads") if isinstance(manifest, dict) else None
        if (set(manifest) != {"schemaVersion", "repository", "reads"}
                or manifest["schemaVersion"] != _PINNED_SCHEMA_VERSION or manifest["repository"] != _PINNED_REPOSITORY
                or not isinstance(reads, dict) or len(reads) > _PINNED_MAX_READS
                or any(pinnable_key("https://api.github.com" + key) is None
                       or pinnable_key("https://api.github.com" + key)[0] != key
                       or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                       for key, digest in reads.items())):
            raise ValueError("Pinned GitHub read manifest is malformed")
        _pinned_state.configuration = configured, digest
        return reads, root


def pinned_read(url: str) -> object | None:
    """The pinned immutable response for this exact read, or None to read live."""
    key = pinnable_key(url)
    if key is None:
        return None
    current_run = os.environ.get("GITHUB_RUN_ID")
    if key[1] in ("attempt", "attempt-jobs") and key[2][0] == current_run:
        return None
    loaded = _pinned_load()
    if loaded is None:
        return None
    reads, root = loaded
    digest = reads.get(key[0])
    if digest is None:
        if _pinned_state.first_miss(key[0]):
            # Harvested by the coordinator's next rotation; the read itself proceeds live.
            print(f"github-pinnable-miss path={key[0]}", file=sys.stderr, flush=True)
        return None
    body = _pinned_regular(root / f"{digest}.json")
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Pinned GitHub response differs from its authority digest")
    value = check_immutable_read(url, body)
    if key[1] == "job" and str(value.get("run_id")) == current_run:
        return None
    # A page can be complete while later jobs have yet to be scheduled. Only the exact
    # completed attempt can make that page historical. Missing parent pins cost a live GET.
    if key[1] == "attempt-jobs" and pinned_read(url.split("/jobs?", 1)[0]) is None:
        return None
    return value


def build_pinned_reads(entries: dict[str, bytes], destination: Path) -> dict[str, object]:
    """Write a pinned-read directory from exact live responses; every entry must prove immutable."""
    if len(entries) > _PINNED_MAX_READS:
        raise ValueError("Too many pinned GitHub reads")
    destination.mkdir(parents=True, exist_ok=False)
    reads = {}
    for url, body in sorted(entries.items()):
        check_immutable_read(url, body)
        key = pinnable_key(url)[0]
        digest = hashlib.sha256(body).hexdigest()
        target = destination / f"{digest}.json"
        if not target.exists():
            target.write_bytes(body)
        reads[key] = digest
    manifest = {"schemaVersion": _PINNED_SCHEMA_VERSION, "repository": _PINNED_REPOSITORY, "reads": reads}
    (destination / PINNED_READS_MANIFEST).write_bytes(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    return manifest
