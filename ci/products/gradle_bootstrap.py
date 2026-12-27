"""Reject missing wrapper installations before offline workers can bootstrap online.

This checks Gradle's installed-cache fast path, not distribution authenticity or
network isolation. Toolchain admission must independently authenticate tool bytes.
"""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile

from .inventory import git_regular_blob_bytes, read_regular_file_bytes, require_regular_directory
from .toolchain import _properties
from .restore import _VERIFICATION_SESSION, _stage_fingerprint
from .inventory import _is_windows, canonical_json_bytes, regular_file_inventory, write_canonical_json
from .inventory import (
    _open_regular_file, _stat_identity, load_canonical_json_bytes, require_exact_keys,
    require_integer, require_relative_path, require_sha256, require_sorted_unique_records, require_string,
)
from .restore import verification_session


def runtime_package_library_profile(repository: Path, policy_revision: str):
    """Read the fixed source-bound profile; this is data, not an admission verdict."""
    if type(policy_revision) is not str or re.fullmatch(r"[0-9a-f]{40}", policy_revision) is None:
        raise ValueError("Runtime package libraries require an exact Git policy")
    raw = git_regular_blob_bytes(repository, policy_revision,
        ".github/actions/run-ci-lane/runtime-package-tooling-libraries.json", max_bytes=256 * 1024)
    profile = require_exact_keys(load_canonical_json_bytes(raw),
        {"schemaVersion", "gradleVersion", "distribution", "libraries", "excludedCompilerJars",
         "bundledLibraries", "excludedLibraries"},
        "Runtime package library profile")
    version = profile["gradleVersion"]
    if type(profile["schemaVersion"]) is not int or profile["schemaVersion"] != 1 or \
            type(version) is not str or re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version) is None:
        raise ValueError("Unsupported Runtime package library profile")
    distribution = require_exact_keys(profile["distribution"], {"url", "bytes", "sha256"}, "Gradle distribution")
    require_integer(distribution["bytes"], "Gradle distribution bytes", 1)
    require_sha256("sha256:" + require_string(distribution["sha256"], "Gradle distribution SHA"), "Gradle distribution SHA")
    wrapper = _properties(git_regular_blob_bytes(repository, policy_revision,
        "gradle/wrapper/gradle-wrapper.properties", max_bytes=4096), "Original Gradle wrapper properties")
    if distribution["url"] != f"https://services.gradle.org/distributions/gradle-{version}-bin.zip" or \
            wrapper.get("distributionUrl", "").replace("\\:", ":") != distribution["url"] or \
            wrapper.get("distributionSha256Sum") != distribution["sha256"]:
        raise ValueError("Runtime package libraries differ from the pinned Gradle distribution")
    rows = require_sorted_unique_records(profile["libraries"], "Runtime package libraries")
    if not 1 <= len(rows) <= 512:
        raise ValueError("Runtime package library count is outside its bound")
    compiler = re.compile(r"lib/kotlin-(?:compiler|scripting-compiler|scripting-compiler-impl)-embeddable-[0-9.]+\.jar")
    excluded = profile["excludedCompilerJars"]
    if type(excluded) is not list or len(excluded) != 3 or any(type(p) is not str or compiler.fullmatch(p) is None for p in excluded) or \
            excluded != sorted(set(excluded)):
        raise ValueError("Runtime package compiler exclusions are invalid")
    serialization = re.compile(r"lib/kotlinx-serialization-(?:core|json)-jvm-[0-9.]+\.jar")
    excluded = profile["excludedLibraries"]
    if type(excluded) is not list or len(excluded) != 2 or any(type(p) is not str or serialization.fullmatch(p) is None for p in excluded) or \
            excluded != sorted(set(excluded)):
        raise ValueError("Runtime package replaced library exclusions are invalid")
    for row in rows:
        require_exact_keys(row, {"relativePath", "bytes", "sha256"}, "Runtime package library")
        relative = require_relative_path(row["relativePath"], "Runtime package library path")
        if re.fullmatch(r"lib/(?:plugins/)?[A-Za-z0-9_.+-]+\.jar", relative) is None or \
                Path(relative).name.startswith(("kotlin-compiler-", "kotlin-scripting-compiler-", "kotlinx-serialization-core-jvm-", "kotlinx-serialization-json-jvm-")):
            raise ValueError("Runtime package classpath contains an unsupported or compiler path")
        if require_integer(row["bytes"], "Runtime package library bytes", 1) > 128 * 1024 * 1024:
            raise ValueError("Runtime package library exceeds its size bound")
        require_sha256("sha256:" + require_string(row["sha256"], "Runtime package library SHA"), "Runtime package library SHA")
    bundles = require_sorted_unique_records(profile["bundledLibraries"], "Runtime package bundled libraries", path_field="resourcePath")
    expected = {f"dependencies/kotlinx-serialization-{name}-jvm-1.9.0.jar":
                f"org.jetbrains.kotlinx:kotlinx-serialization-{name}-jvm:1.9.0" for name in ("core", "json")}
    if {row["resourcePath"] for row in bundles} != set(expected):
        raise ValueError("Runtime package requires its exact two original serialization libraries")
    for row in bundles:
        require_exact_keys(row, {"moduleId", "resourcePath", "bytes", "sha256"}, "Runtime package bundled library")
        if row["moduleId"] != expected[row["resourcePath"]] or \
                require_integer(row["bytes"], "Runtime package bundled library bytes", 1) > 4 * 1024 * 1024:
            raise ValueError("Runtime package bundled library identity is invalid")
        require_sha256("sha256:" + require_string(row["sha256"], "Runtime package bundled library SHA"), "Runtime package bundled library SHA")
    return profile


@contextmanager
def verified_runtime_package_libraries(repository: Path, policy_revision: str,
                                       installation: Path, runtime_tooling_jar: Path):
    """Borrow libraries inside the caller's authenticated Runtime tooling scope.

    The caller owns current-source/tooling authorization. The wrapper cache and
    its .ok marker are locators only. Only the two fixed nested dependencies are
    materialized; all distribution libraries remain in their original locations.
    """
    profile = runtime_package_library_profile(repository, policy_revision)
    version = profile["gradleVersion"]
    rows = profile["libraries"]
    installation = Path(installation)
    require_regular_directory(installation, "Runtime package Gradle installation")
    if not installation.is_absolute() or installation.resolve(strict=True) != installation or installation.name != f"gradle-{version}":
        raise ValueError("Runtime package Gradle installation is not the exact normalized root")
    paths = tuple(installation / row["relativePath"] for row in rows)

    def inspect(known, *, unchanged=False, verify_bytes=False):
        identities = []
        for index, (path, row) in enumerate(zip(paths, rows, strict=True)):
            descriptor, metadata = _open_regular_file(path, "Runtime package library", reject_symlink_parents=True)
            try:
                before = _stat_identity(metadata)
                prior = known[index] if known is not None else None
                if metadata.st_size != row["bytes"] or unchanged and before != prior:
                    raise ValueError("Runtime package library changed during use")
                if verify_bytes or before != prior:
                    with os.fdopen(descriptor, "rb", closefd=False) as stream:
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if actual != row["sha256"]:
                        raise ValueError("Runtime package library bytes differ from Git policy")
                if before != _stat_identity(os.fstat(descriptor)):
                    raise ValueError("Runtime package library changed while reading")
                reopened, after = _open_regular_file(path, "Runtime package library", reject_symlink_parents=True)
                try:
                    if before != _stat_identity(after):
                        raise ValueError("Runtime package library path changed while reading")
                finally:
                    os.close(reopened)
                identities.append(before)
            finally:
                os.close(descriptor)
        return tuple(identities)

    with verification_session() as session, tempfile.TemporaryDirectory(prefix="runtime-package-libraries-") as temporary:
        key = (str(installation), canonical_json_bytes(profile))
        with session["lock"]:
            known = session.setdefault("runtimePackageLibraries", {}).get(key) if not _is_windows() else None
        checked = inspect(known)
        with session["lock"]:
            if not _is_windows() and len(session["runtimePackageLibraries"]) < 8:
                session["runtimePackageLibraries"][key] = checked
        jar = Path(runtime_tooling_jar)
        descriptor, metadata = _open_regular_file(jar, "Authenticated Runtime tooling JAR", reject_symlink_parents=True)
        jar_identity = _stat_identity(metadata)
        staged = []
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as stream, zipfile.ZipFile(stream) as contents:
                for row in profile["bundledLibraries"]:
                    members = [entry for entry in contents.infolist() if entry.filename == row["resourcePath"]]
                    if len(members) != 1:
                        raise ValueError("Runtime tooling lacks its exact bundled library")
                    member = members[0]
                    if member.file_size != row["bytes"] or member.flag_bits & 1 or \
                            stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG):
                        raise ValueError("Runtime bundled library member is unsafe")
                    target = Path(temporary).resolve() / Path(row["resourcePath"]).name
                    digest = hashlib.sha256()
                    count = 0
                    with contents.open(member) as source, target.open("xb") as output:
                        while block := source.read(1024 * 1024):
                            count += len(block)
                            if count > row["bytes"]:
                                raise ValueError("Runtime bundled library exceeds its exact size")
                            digest.update(block)
                            output.write(block)
                    if count != row["bytes"] or digest.hexdigest() != row["sha256"]:
                        raise ValueError("Runtime bundled library differs from Git policy")
                    staged.append((target, _stat_identity(target.stat()), row["sha256"]))

            def unchanged_tooling():
                if _stat_identity(os.fstat(descriptor)) != jar_identity:
                    raise ValueError("Authenticated Runtime tooling JAR changed during use")
                for path, expected, digest in [(jar, jar_identity, None), *staged]:
                    current, metadata = _open_regular_file(path, "Runtime library owner", reject_symlink_parents=True)
                    try:
                        if _stat_identity(metadata) != expected:
                            raise ValueError("Runtime library owner changed during use")
                        if digest is not None and _is_windows():
                            with os.fdopen(current, "rb", closefd=False) as source:
                                if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                                    raise ValueError("Runtime bundled library changed during use")
                        if _stat_identity(os.fstat(current)) != expected:
                            raise ValueError("Runtime library owner changed while reading")
                    finally:
                        os.close(current)

            unchanged_tooling()
            inspect(checked, unchanged=True)
            try:
                yield tuple(path for path, _, _ in staged) + paths
            finally:
                unchanged_tooling()
                inspect(checked, unchanged=True, verify_bytes=_is_windows())
        finally:
            os.close(descriptor)


def require_preprovisioned_gradle(properties_bytes: bytes, environment) -> Path:
    properties = _properties(properties_bytes, "Original Gradle wrapper properties")
    for key, expected in {
        "distributionBase": "GRADLE_USER_HOME", "distributionPath": "wrapper/dists",
        "zipStoreBase": "GRADLE_USER_HOME", "zipStorePath": "wrapper/dists",
    }.items():
        if properties.get(key) != expected:
            raise ValueError("Offline worker requires the declared Gradle user-home wrapper layout")
    url = properties.get("distributionUrl", "").replace("\\:", ":")
    match = re.fullmatch(r"https://services\.gradle\.org/distributions/(gradle-([0-9]+(?:\.[0-9]+)+)-(?:bin|all)\.zip)", url)
    if match is None or re.fullmatch(r"[0-9a-f]{64}", properties.get("distributionSha256Sum", "")) is None:
        raise ValueError("Offline worker requires an exact pinned Gradle distribution")
    home = Path(environment.get("GRADLE_USER_HOME", str(Path.home() / ".gradle")))
    if not home.is_absolute() or home.resolve(strict=False) != home:
        raise ValueError("Offline Gradle user home must be absolute and non-symbolic")
    # This MD5 is Gradle PathAssembler's cache locator, never a security digest.
    number = int.from_bytes(hashlib.md5(url.encode("ascii"), usedforsecurity=False).digest(), "big")
    cache_key = ""
    while number:
        number, digit = divmod(number, 36)
        cache_key = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + cache_key
    archive, version = match.groups()
    cache = home / "wrapper/dists" / archive.removesuffix(".zip") / (cache_key or "0")
    require_regular_directory(cache, "Preprovisioned Gradle wrapper cache")
    marker = cache / (archive + ".ok")
    read_regular_file_bytes(marker, max_bytes=1024, reject_symlink_parents=True)
    directories = []
    for child in cache.iterdir():
        if child.is_symlink():
            raise ValueError("Offline Gradle cache contains a symbolic entry")
        if child.is_dir():
            directories.append(child)
    installation = cache / f"gradle-{version}"
    if directories != [installation]:
        raise ValueError("Offline Gradle cache must contain exactly its selected distribution")
    lib = installation / "lib"
    require_regular_directory(lib, "Preprovisioned Gradle libraries")
    launchers = list(lib.glob("gradle-launcher-*.jar"))
    if launchers != [lib / f"gradle-launcher-{version}.jar"]:
        raise ValueError("Offline Gradle distribution must contain its exact launcher")
    if not read_regular_file_bytes(launchers[0], max_bytes=128 * 1024 * 1024, reject_symlink_parents=True):
        raise ValueError("Offline Gradle launcher is empty")
    return installation


_SDK_SEED_SCRIPT = """gradle.projectsEvaluated {
    def catalog = rootProject.extensions.getByType(org.gradle.api.artifacts.VersionCatalogsExtension).named('libs')
    def markers = rootProject.configurations.create('sdkPluginMarkers') {
        canBeResolved = true
        canBeConsumed = false
    }
    catalog.pluginAliases.each { alias ->
        def plugin = catalog.findPlugin(alias).get().get()
        rootProject.dependencies.add(markers.name,
            plugin.pluginId + ':' + plugin.pluginId + '.gradle.plugin:' + plugin.version.requiredVersion)
    }
    def compilerPlugins = rootProject.configurations.create('sdkProjectCompilerPlugins') {
        canBeResolved = true
        canBeConsumed = false
    }
    rootProject.dependencies.add(compilerPlugins.name,
        'org.jetbrains.kotlin:kotlin-serialization-compiler-plugin-embeddable:' +
        catalog.findVersion('kotlin').get().requiredVersion)
    rootProject.tasks.register('resolveSdkBuildDependencies') {
        doLast {
            ['sdkPluginMarkers', 'sdkProjectCompilerPlugins', 'compileClasspath', 'runtimeClasspath', 'embeddedKotlin',
             'kotlinBuildToolsApiClasspath', 'kotlinCompilerClasspath', 'kotlinCompilerPluginClasspathMain',
             'compilePluginsBlocksPluginClasspathElements'].each { name ->
                rootProject.configurations.getByName(name).files.each { file ->
                    println('SDK_DEPENDENCY ' + file.name)
                }
            }
        }
    }
}
"""


# Every online seed is a strictly verified dependency resolution feeding an --offline product build.
# GitHub-hosted runners share Maven Central's per-IP throttle (S45, S58, S60-S67, S71: HTTP 429 for 5-30
# min; S73: the JavaScript validation seed failed all three of its 40 s attempts), so a refused or
# timed-out fetch gets gradle_retry's schedule, continued to 70 min; any other Gradle exit keeps the two short repeats,
# and a launch failure is never repeated.
# The build must keep naming Central itself (S74): Gradle keys cached module metadata by repository URL, the
# offline product command declares Central, and workers refuse every init script that could add a mirror
# view. Waiting alone is not enough either: S104 (job 154061571403) was refused for 70 min. So after a
# refusal the next attempt keeps Central's URLs while _CentralMirrorProxy serves them from the mirror.
_SDK_SEED_RETRY_DELAYS = (10, 30)
# Attempts alternate between the mirror and Central itself, so the long schedule only matters when both refuse.
_SEED_REFUSAL_DELAYS = (60, 120, 240) + (300,) * 12
_SEED_REFUSAL_DEADLINE_SECONDS = 70 * 60
_SEED_MIRROR_DELAY = 5
_SEED_LOG_SCAN_BYTES = 1024 * 1024
_SEED_LOG_TAIL_LINES = 200
_SEED_REFUSED_FETCH = re.compile(r"Could not (?:GET|HEAD) 'https://[^'\s]+'\. Received status code (?:429|5[0-9][0-9])")
_CENTRAL_HTTP_CAUSE = re.compile(
    r"(?m)^Caused by: org\.gradle\.internal\.resource\.transport\.http\.HttpErrorStatusCodeException: "
    r"Could not (?:GET|HEAD) 'https://repo\.maven\.apache\.org/maven2/[^'\s]+'\. "
    r"Received status code (?:429|5[0-9][0-9]) from server:")
_SEED_NETWORK_FAILURES = ("Read timed out", "Connect timed out", "Connection reset", "UnknownHostException",
                          "nodename nor servname provided", "Temporary failure in name resolution",
                          "Name or service not known", "No such host is known")
_SEED_UNRESOLVED_PLUGIN = re.compile(
    r"Plugin \[id: '[^']+', version: '[^']+'(?:, apply: false)?\] was not found in any of the following sources:"
    r"[\s\S]{0,2000}?\(could not resolve plugin artifact '[^']+'\)")


_CENTRAL_HOST = "repo.maven.apache.org"
_CENTRAL_MIRROR = "https://maven-central.storage-download.googleapis.com"
_PROXY_HEAD_BYTES = 64 * 1024
# The JDK's published default cacerts password; it guards a throwaway copy of public trust anchors, not a secret.
_TRUST_STORE_PASSWORD = "changeit"


def _proxy_head(connection) -> bytes:
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = connection.recv(4096)
        if not chunk:
            break
        head += chunk
        if len(head) > _PROXY_HEAD_BYTES:
            raise ValueError("Dependency seed proxy request head is excessive")
    return head


def _proxy_relay(left, right) -> None:
    import select
    peers = {left: right, right: left}
    while True:
        readable, _, _ = select.select(list(peers), [], [], 300)
        if not readable:
            return
        for source in readable:
            data = source.recv(65536)
            if not data:
                return
            peers[source].sendall(data)


class _CentralMirrorProxy:
    """Answer one seed's Maven Central URLs from Central's public mirror, for that Gradle process only.

    A loopback CONNECT proxy ends TLS for Central's host alone, with a fresh certificate that only this
    attempt's trust store holds; the mirror itself is read with ordinary TLS verification and every other
    host is relayed untouched. It decides where bytes come from, never which bytes are accepted: the seed
    stays --dependency-verification=strict, so each artifact and metadata file must match its sha256 pin.
    """

    def __init__(self, java_home: Path, *, mirror=_CENTRAL_MIRROR, opener=None):
        self._java_home, self._mirror, self._opener = Path(java_home), mirror, opener
        self.served = 0

    def __enter__(self):
        import shutil
        import socketserver
        import ssl
        import tempfile
        import threading
        import urllib.request
        if self._opener is None:
            self._opener = urllib.request.build_opener().open
        self._temporary = tempfile.TemporaryDirectory(prefix="central-mirror-")
        try:
            work = Path(self._temporary.name)
            key, certificate, self._store = work / "key.pem", work / "certificate.pem", work / "trust"
            config = work / "openssl.cnf"
            config.write_text("[req]\ndistinguished_name=name\nx509_extensions=host\nprompt=no\n"
                              f"[name]\nCN={_CENTRAL_HOST}\n[host]\nsubjectAltName=DNS:{_CENTRAL_HOST}\n"
                              "basicConstraints=critical,CA:TRUE\nextendedKeyUsage=serverAuth\n", encoding="ascii")
            quiet = dict(check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-sha256",
                            "-config", str(config), "-keyout", str(key), "-out", str(certificate)], **quiet)
            shutil.copyfile(self._java_home / "lib/security/cacerts", self._store)
            self._store.chmod(0o600)
            keytool = self._java_home / "bin" / ("keytool.exe" if _is_windows() else "keytool")
            subprocess.run([str(keytool), "-importcert", "-noprompt", "-alias", "codex-agent-central-mirror",
                            "-file", str(certificate), "-keystore", str(self._store),
                            "-storepass", _TRUST_STORE_PASSWORD], **quiet)
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._tls.load_cert_chain(certificate, key)
            proxy = self

            class Handler(socketserver.BaseRequestHandler):
                def handle(self):
                    proxy._handle(self.request)

            class Server(socketserver.ThreadingTCPServer):
                daemon_threads = True

            self._server = Server(("127.0.0.1", 0), Handler)
        except BaseException:
            self._temporary.cleanup()
            raise
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_):
        self._server.shutdown()
        self._server.server_close()
        self._temporary.cleanup()

    def arguments(self) -> list[str]:
        return ["-Dhttps.proxyHost=127.0.0.1", f"-Dhttps.proxyPort={self._server.server_address[1]}",
                f"-Djavax.net.ssl.trustStore={self._store}",
                f"-Djavax.net.ssl.trustStorePassword={_TRUST_STORE_PASSWORD}"]

    def _handle(self, client) -> None:
        import socket
        try:
            request = _proxy_head(client).split(b"\r\n", 1)[0].decode("latin-1").split()
            if len(request) != 3 or request[0] != "CONNECT" or not request[1].endswith(":443"):
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            host = request[1].rsplit(":", 1)[0]
            if host == _CENTRAL_HOST:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                with self._tls.wrap_socket(client, server_side=True) as tls:
                    self._answer(tls)
                return
            with socket.create_connection((host, 443), timeout=60) as upstream:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                _proxy_relay(client, upstream)
        except (OSError, ValueError):
            return  # Gradle reports the broken fetch; the seed's own schedule decides what happens next.

    def _answer(self, tls) -> None:
        import urllib.error
        import urllib.request
        line = _proxy_head(tls).split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(line) != 3 or line[0] not in ("GET", "HEAD") or not line[1].startswith("/maven2/"):
            tls.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        response, status = None, 502
        # A file the mirror lacks is asked of Central itself, so "missing" is only ever Central's own answer.
        for origin in (self._mirror, f"https://{_CENTRAL_HOST}"):
            try:
                response = self._opener(urllib.request.Request(origin + line[1], method=line[0]), timeout=120)
                break
            except urllib.error.HTTPError as error:
                status = error.code
        if response is None:
            tls.sendall(b"HTTP/1.1 %d Refused\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % status)
            return
        with response:
            head = [f"HTTP/1.1 {response.status} OK", "Connection: close"]
            head += [f"{name}: {response.headers[name]}" for name in
                     ("Content-Length", "Content-Type", "Last-Modified", "ETag") if response.headers.get(name)]
            tls.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
            if line[0] == "GET":
                while chunk := response.read(1024 * 1024):
                    tls.sendall(chunk)
        self.served += 1


def _seed_refused_fetch(text: str, *, require_transport=False) -> bool:
    """A missing plugin can justify local retry, never a relay without a transport cause."""
    if "Dependency verification failed" in text or "verification-metadata" in text:
        return False
    # S108: Gradle can fail downloading a resolved plugin jar without the
    # resolution preamble. Require its typed HTTP cause and failed build.
    if "\nBUILD FAILED in " in text and _CENTRAL_HTTP_CAUSE.search(text):
        return True
    if "FAILURE: Build failed" not in text:
        return False
    if not require_transport and _SEED_UNRESOLVED_PLUGIN.search(text):
        return True
    if "Could not resolve" not in text:
        return False
    return _SEED_REFUSED_FETCH.search(text) is not None or any(marker in text for marker in _SEED_NETWORK_FAILURES)


def print_log_tail(log_path: Path, *, label="dependency-seed") -> None:
    """Copy the end of a failed private log into the job log, never as workflow commands."""
    import sys
    from collections import deque
    try:
        with open(log_path, "rb") as handle:
            tail = deque(handle, maxlen=_SEED_LOG_TAIL_LINES)
    except OSError as error:
        print(f"{label}: {Path(log_path).name} unavailable: {error}", file=sys.stderr, flush=True)
        return
    print(f"{label}: last {len(tail)} lines of {log_path}:", file=sys.stderr)
    for raw in tail:
        # A leading "::" would be parsed as a workflow command; indent every line.
        print("  | " + raw.decode("utf-8", "replace").rstrip("\r\n"), file=sys.stderr)
    sys.stderr.flush()


_REFERENCED_LOG = re.compile(r"(?<![\w/.-])(/[^\s;'\"]+\.log)(?![\w/])")


def report_referenced_logs(message: str) -> None:
    """Before a worker exits on "... failed; see <absolute .log>", print each named log's tail (S73, S74:
    the failing Gradle log was never shown). Only existing regular files are read; nothing else changes."""
    seen = set()
    for match in _REFERENCED_LOG.findall(str(message)):
        path = Path(match)
        if match in seen or path.is_symlink() or not path.is_file():
            continue
        seen.add(match)
        print_log_tail(path, label="worker-failure")


@contextmanager
def _seed_route(mirrored: bool, environment):
    """Extra Gradle arguments for one attempt: none for Central itself."""
    import sys
    if not mirrored:
        yield []
        return
    try:
        proxy = _CentralMirrorProxy(Path(environment.get("JAVA_HOME", ""))).__enter__()
    except (OSError, subprocess.SubprocessError) as error:
        # Losing the detour must never lose the attempt: ask Central again.
        print(f"dependency-seed: mirror route unavailable: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        yield []
        return
    try:
        yield proxy.arguments()
    finally:
        proxy.__exit__(None, None, None)
        print(f"dependency-seed: {proxy.served} Maven Central files read from its mirror", file=sys.stderr, flush=True)


def _seed_missing_at_central(text: str) -> bool:
    if ("FAILURE: Build failed" not in text or "Could not find " not in text
            or "Dependency verification failed" in text or "verification-metadata" in text):
        return False
    if __package__ == "ci.products":
        from ci.product_reuse import _searched_locations
    else:
        from product_reuse import _searched_locations
    return any(url.startswith(f"https://{_CENTRAL_HOST}/maven2/") for url in _searched_locations(text))


def _lane_retry():
    import importlib.util
    spec = importlib.util.spec_from_file_location("codex_gradle_retry",
        Path(__file__).resolve().parents[2] / ".github/actions/run-ci-lane/gradle_retry.py")
    retry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retry)
    return retry


def _seed_failure_tail(path: Path, *, offset=0) -> tuple[str | None, bool]:
    """Return (tail, truncated), vetoing retry with None on a failed check anywhere."""
    failed_check = _lane_retry()._failed_check
    tail = bytearray()
    overlap = ""
    truncated = False
    descriptor, _ = _open_regular_file(path, "Dependency seed log")
    with os.fdopen(descriptor, "rb") as log:
        log.seek(offset)
        while chunk := log.read(64 * 1024):
            # Only the test count in "tests completed, N failed" has variable
            # width. Fold digits for the check scan so even a split count fits
            # in the overlap. Keep the original bytes for fetch classification.
            scan = re.sub(r"[0-9]+", "0", overlap + chunk.decode("utf-8", "replace"))
            if failed_check(scan):
                return None, False
            overlap = scan[-64:]
            tail.extend(chunk)
            if len(tail) > _SEED_LOG_SCAN_BYTES:
                truncated = True
                del tail[:-_SEED_LOG_SCAN_BYTES]
    return tail.decode("utf-8", "replace"), truncated


class FetchExhausted(ValueError):
    """The strict seed failed exclusively on positively identified transport errors."""

    def report(self):
        import sys
        key = require_sha256(os.environ.get("BUILD_KEY"), "elected worker")
        print(self, file=sys.stderr)
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("fetch=transport\n")
        print("fetch-exhausted", key, file=sys.stderr, flush=True)
        return 75


@contextmanager
def worker_fetch_exit():
    try:
        yield
    except FetchExhausted as error:
        raise SystemExit(error.report()) from None


def _rotate_seed_log(path: Path, previous: Path) -> None:
    # Reopen after backoff. Never follow a replaced path or overwrite earlier diagnostics.
    import shutil
    descriptor, before = _open_regular_file(path, "Dependency seed log")
    with os.fdopen(descriptor, "rb") as source, previous.open("xb") as target:
        shutil.copyfileobj(source, target)
        if _stat_identity(path.lstat()) != _stat_identity(before):
            raise ValueError("Dependency seed log changed during rotation")
    path.unlink()


def run_strict_online_seed(command, *, cwd: Path, environment, destination: Path, failure: str,
                           stdin=None) -> None:
    """Run one strictly verified online dependency seed against the repositories the offline product uses.

    gradle.log is always the latest attempt; each earlier attempt is kept as gradle-attempt-N.log.
    """
    import sys
    if list(command).count("--dependency-verification=strict") != 1:
        raise ValueError("An online dependency seed must be strictly verified")
    log_path = destination / "gradle.log"
    started = time.monotonic()
    transport_only = True
    # Only the build-logic seed is warmed by cache-warm.yml. A cache hit is
    # a routing hint. The same pinned fixture still resolves under strict verification.
    if (environment.get("CODEX_SDK_MODULE_CACHE_RESTORED") == "true"
            and "resolveSdkBuildDependencies" in command):
        with log_path.open("xb") as log:
            result = subprocess.run([*command, "--offline"], cwd=cwd, env=dict(environment), stdin=stdin,
                                    stdout=log, stderr=subprocess.STDOUT, check=False)
        if not result.returncode:
            return
        text, truncated = _seed_failure_tail(log_path)
        if (result.returncode != 1 or text is None or "FAILURE: Build failed" not in text
                or _lane_retry().served_from_cache(result.returncode, text)):
            print_log_tail(log_path)
            raise ValueError(f"{failure} during strict offline resolution; see {log_path}")
        transport_only = not truncated
        _rotate_seed_log(log_path, destination / "gradle-offline.log")
    attempt, retries, mirrored, refresh = 0, 0, False, False
    while True:
        attempt += 1
        if attempt > 1:
            # Keep each earlier attempt's exact log; never reuse or truncate one.
            _rotate_seed_log(log_path, destination / f"gradle-attempt-{attempt - 1}.log")
        with log_path.open("xb") as log, _seed_route(mirrored, environment) as route:
            args = [*command, *route]
            if refresh:
                args.append("--refresh-dependencies")
            result = subprocess.run(args, cwd=cwd, env=dict(environment), stdin=stdin, stdout=log,
                                    stderr=subprocess.STDOUT, check=False)
        if not result.returncode:
            return
        text, truncated = _seed_failure_tail(log_path)
        if text is None:
            transport_only = False
            break
        # The tail selects the local retry schedule. Relay requires complete evidence for every attempt.
        transport_only &= (not truncated and result.returncode == 1
                           and _seed_refused_fetch(text, require_transport=True))
        # A missing module on the mirror still gets a direct Central read.
        refused = (mirrored and not refresh) or _seed_refused_fetch(text)
        schedule = _SEED_REFUSAL_DELAYS if refused else _SDK_SEED_RETRY_DELAYS
        if retries >= len(schedule) or (refused and time.monotonic() - started + schedule[retries]
                                        > _SEED_REFUSAL_DEADLINE_SECONDS):
            break
        delay = schedule[retries]
        retries += 1
        # S92/S94: refresh a cached Central miss through the proxy once. A genuine
        # absence keeps the two short repeats and ends with a direct Central read.
        refresh = retries == 1 and not refused and _seed_missing_at_central(text)
        mirrored = refresh or (refused and not mirrored)
        if mirrored:
            delay = _SEED_MIRROR_DELAY
        print(f"dependency-seed: attempt {attempt} failed{' on a refused fetch' if refused else ''};"
              f" retrying in {delay}s", file=sys.stderr, flush=True)
        time.sleep(delay)
    print_log_tail(log_path)
    error = FetchExhausted if transport_only else ValueError
    raise error(f"{failure} after {attempt} attempts; see {log_path}")


_ROOT_NS = "{https://schema.gradle.org/dependency-verification}"


def _strict_pins(modules):
    """One exact SHA-256 per coordinate and filename, including metadata."""
    known, seen = {}, set()
    for module in modules:
        identity = tuple(module.get(field) for field in ("group", "name", "version"))
        if (module.tag != _ROOT_NS + "component" or not all(identity) or identity in seen or not len(module)):
            raise ValueError("Invalid or duplicate root verification component")
        seen.add(identity)
        for artifact in module:
            key = (*identity, artifact.get("name"))
            if (artifact.tag != _ROOT_NS + "artifact" or not key[-1] or key in known
                    or len(artifact) != 1 or artifact[0].tag != _ROOT_NS + "sha256"
                    or len(artifact[0]) or not re.fullmatch("[0-9a-f]{64}", artifact[0].get("value", ""))):
                raise ValueError("Invalid or duplicate root verification digest")
            known[key] = artifact[0].get("value")
    if not known:
        raise ValueError("Root verification pins missing")
    return known


def _append_authenticated_modules(modules, repository, version, expected, *, android=False):
    """Add digests only from a new private repository published by the receipt verifiers."""
    import json
    group = "io.github.codex-agent-labs"
    from .contract_model import CONTRACT_ARTIFACT_COMPONENTS
    allowed = {"codex-agent-runtime-android"} if android else CONTRACT_ARTIFACT_COMPONENTS
    by_module = {}
    files = {row["relativePath"]: row["sha256"] for row in regular_file_inventory(repository)}
    if not files or files != expected:
        raise ValueError("Materialized Maven files differ from their authenticated records")

    def pin(module, name, digest):
        entries = by_module.setdefault(module, {})
        if entries.setdefault(name, digest) != digest:
            raise ValueError("Conflicting authenticated Maven filename")

    for path, digest in files.items():
        parts = path.split("/")
        module, actual, filename = parts[-3:]
        if parts[:-3] != group.split(".") or actual != version or module not in allowed:
            raise ValueError("Unexpected authenticated Maven coordinate")
        digest = digest.removeprefix("sha256:")
        pin(module, filename, digest)
        if filename.endswith(".module"):
            raw = read_regular_file_bytes(repository / path, reject_symlink_parents=True)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError("Authenticated module changed during pinning")
            for variant in json.loads(raw).get("variants", []):
                for artifact in variant.get("files", []):
                    name = require_relative_path(artifact["name"], "Authenticated Maven alias")
                    url = require_relative_path(artifact["url"], "Authenticated Maven URL")
                    relative = "/".join([*parts[:-1], url])
                    if "/" in name or "/" in url or relative not in files:
                        raise ValueError("Authenticated Maven alias requires a verified sibling")
                    pin(module, name, files[relative].removeprefix("sha256:"))
    for name, entries in sorted(by_module.items()):
        module = ET.SubElement(modules, _ROOT_NS + "component", group=group, name=name, version=version)
        for filename, digest in sorted(entries.items()):
            artifact = ET.SubElement(module, _ROOT_NS + "artifact", name=filename)
            ET.SubElement(artifact, _ROOT_NS + "sha256", value=digest)


AUTHENTICATED_ROOT_PINS = "CODEX_AGENT_AUTHENTICATED_ROOT_PINS_SHA256"


@contextmanager
def authenticated_root_pins(root, revision, properties, environment, *, apk=None):
    """Gradle also verifies the exclusive file repositories in settings.gradle.kts.

    Their payloads are produced in earlier jobs. Add exact per-file pins only
    after independently verifying those originals, for this invocation only.
    All external pins and the checks performed by settings stay in force.
    Yields the extension's digest: while it is in place Git reports that one
    file as modified, and a clean-checkout check may accept only those bytes.
    """
    from .contract_attestation import materialize_contract_payload
    from .sdk_android_evidence_repository import materialize_android_evidence_repository

    path = root / "gradle/verification-metadata.xml"
    original = git_regular_blob_bytes(root, revision, "gradle/verification-metadata.xml", max_bytes=4*1024**2)

    def check(expected):
        if read_regular_file_bytes(path, max_bytes=8*1024**2, reject_symlink_parents=True) != expected:
            raise ValueError("Root verification pins differ from the selected inputs")

    def exchange(expected, replacement):
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            handle.write(replacement)
        temporary = Path(handle.name)
        try:
            check(expected)
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    check(original)
    metadata = ET.fromstring(original)
    config, modules = metadata
    if (metadata.tag != _ROOT_NS + "verification-metadata" or config.tag != _ROOT_NS + "configuration"
            or modules.tag != _ROOT_NS + "components" or [(item.tag, item.text) for item in config] != [
                (_ROOT_NS + "verify-metadata", "true"), (_ROOT_NS + "verify-signatures", "false")]):
        raise ValueError("Unexpected Gradle verification policy")
    external = _strict_pins(modules)
    if any(key[0] == "io.github.codex-agent-labs" for key in external):
        raise ValueError("Root verification pins may not pre-authorize local Maven imports")
    component = "android-evidence" if apk is not None else properties["codexAgent.component"]
    components = {
        "sdk-core": ("common", "android", "ios-arm64", "ios-simulator-arm64", "jvm", "linux-arm64",
                     "linux-x64", "macos-arm64", "macos-x64", "node-js", "node-wasm", "windows-x64"),
        "sdk-android": ("android",), "android-evidence": ("android",), "csharp": ("common",),
        "sdk-ios": ("ios-arm64", "ios-simulator-arm64"),
    }
    sources = [Path(properties["codexAgent." + name]) for name in (
        "contractPayload", "contractMetadataReceipt", "contractAttestation",
        "contractAttestationSignature", "contractPublicKey")]
    version = properties["codexAgent.contractVersion"]
    release = environment.get("GITHUB_ACTIONS") == "true"
    with tempfile.TemporaryDirectory(prefix="verified-gradle-imports-") as work:
        private = Path(work).resolve()
        manifest = materialize_contract_payload(
            *sources, private / "contract", required_trust_domain="release" if release else "development",
            expected_contract_version=version, required_components=components[component],
            keyring=root / "gradle/release/product-signing-keys.json" if release else None,
            keys_directory=root / "gradle/release/keys" if release else None)
        contract_files = {row["path"].removeprefix("maven/"): row["sha256"]
                          for row in manifest["mavenFiles"]}
        _append_authenticated_modules(modules, private / "contract/maven", version, contract_files)
        if apk is not None:
            receipt = Path(apk["packageReceipt"])
            raw = read_regular_file_bytes(receipt, reject_symlink_parents=True)
            sdk_version = materialize_android_evidence_repository(
                root, *(Path(apk[key]) for key in ("packageStage", "packageReceipt", "binaryStage",
                       "binaryReceipt", "compatibilityRequest", "binaryContractEvidence")),
                *sources, private / "android")
            if read_regular_file_bytes(receipt, reject_symlink_parents=True) != raw:
                raise ValueError("APK receipt changed while preparing root verification pins")
            sdk_files = {row["relativePath"].removeprefix("outputs/maven/"): row["sha256"]
                         for row in load_canonical_json_bytes(raw)["outputs"] if row["kind"] == "maven"}
            _append_authenticated_modules(modules, private / "android", sdk_version, sdk_files, android=True)
    if not external.items() < _strict_pins(modules).items():
        raise ValueError("Authenticated root extension must preserve all external pins")
    ET.register_namespace("", _ROOT_NS[1:-1])
    extension = ET.tostring(metadata, encoding="utf-8", xml_declaration=True)
    exchange(original, extension)
    try:
        check(extension)
        yield hashlib.sha256(extension).hexdigest()
    finally:
        exchange(extension, original)
        check(original)


def run_unverified_root_build(command, *, cwd: Path, environment, log) -> tuple[int, list[str]]:
    """Run one unverified root build into an open binary log, as gradle_retry.py --prefetch-on-refusal does.

    Returns its exit code and the command that produced it; a healthy build runs exactly once, as given.
    """
    root = Path(cwd).resolve(strict=True)
    retry = _lane_retry()
    ran = []

    def execute(argv):
        ran.append(list(argv))
        log.flush()
        start = os.fstat(log.fileno()).st_size
        code = subprocess.run(argv, cwd=root, env=environment, stdout=log, stderr=subprocess.STDOUT).returncode
        if code == 0:
            return code, ""
        log.flush()
        text, _ = _seed_failure_tail(Path(log.name), offset=start)
        return code, text or ""

    def prefetch():
        argv = ["bash", ".github/actions/run-ci-lane/root-dependency-prefetch.sh",
                "android-aapt2-prefetch.init.gradle"]
        ran.append(argv)
        return subprocess.run(argv, cwd=root, env=environment, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT).returncode

    code = retry.run(list(command), runner=execute, prefetch=prefetch)
    return code, ran[-1]


def _run_online_seed(command, root: Path, environment, destination: Path) -> None:
    run_strict_online_seed(command, cwd=root, environment=environment, destination=destination,
                           failure="Pinned SDK dependency seeding failed")


def seed_sdk_gradle_dependencies(root: Path, revision: str, wrapper: Path,
                                 environment, destination: Path, *, platform_name=None) -> None:
    """Resolve only pinned build dependencies; the product command stays offline.

    The private fixture uses exact Git build/catalog bytes, never SDK sources or
    product tasks. Generated seed files and logs are external execution evidence.
    """
    if destination.exists() or destination.is_symlink():
        raise ValueError("SDK dependency seed requires a fresh destination")
    require_regular_directory(destination.parent, "SDK dependency seed parent")
    if destination.parent.resolve(strict=True) != destination.parent:
        raise ValueError("SDK dependency seed parent must be normalized")
    destination.mkdir()
    for relative in ("gradle/build-logic/build.gradle.kts",
                     "gradle/build-logic/settings.gradle.kts", "gradle/libs.versions.toml"):
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git_regular_blob_bytes(root, revision, relative, max_bytes=4 * 1024**2))

    namespace = {"v": "https://schema.gradle.org/dependency-verification"}
    merged = None
    components = {}
    for relative in (".github/actions/sdk-ios-binary-worker/verification-metadata.xml",):
        document = ET.fromstring(git_regular_blob_bytes(root, revision, relative, max_bytes=4 * 1024**2))
        configuration = document.find("v:configuration", namespace)
        if ((configuration is None and merged is None) or
                configuration is not None and configuration.findtext("v:verify-metadata", namespaces=namespace) != "true"):
            raise ValueError("SDK seed requires metadata verification")
        children = document.find("v:components", namespace)
        if children is None:
            raise ValueError("SDK seed lacks pinned components")
        incoming = list(children)
        if merged is None:
            merged = document
            merged.find("v:components", namespace).clear()
        for component in incoming:
            key = tuple(component.get(field) for field in ("group", "name", "version"))
            if key not in components:
                components[key] = component
                continue
            known = {artifact.get("name"): artifact for artifact in components[key]}
            for artifact in component:
                name = artifact.get("name")
                if name not in known:
                    components[key].append(artifact)
                    known[name] = artifact
                elif {item.get("value") for item in artifact.findall("v:sha256", namespace)} != {
                        item.get("value") for item in known[name].findall("v:sha256", namespace)}:
                    raise ValueError("SDK seed policies contain conflicting checksums")
    merged.find("v:components", namespace).extend(components[key] for key in sorted(components))
    metadata = destination / "gradle/build-logic/gradle/verification-metadata.xml"
    metadata.parent.mkdir()
    ET.register_namespace("", namespace["v"])
    ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")
    metadata.write_bytes(ET.tostring(merged, encoding="utf-8", xml_declaration=True))
    script = destination / "resolve-dependencies.gradle"
    script.write_text(_SDK_SEED_SCRIPT, encoding="utf-8")
    if __package__ == "ci.products":
        from ci.product_reuse import _runtime_worker_command
    else:
        from product_reuse import _runtime_worker_command
    product_command = _runtime_worker_command(wrapper, {}, environment,
        build_directory=".", platform_name=platform_name)
    command = [*product_command[:product_command.index("--offline")],
               "-p", str(destination / "gradle/build-logic"), "-I", str(script),
               "resolveSdkBuildDependencies", "--dependency-verification=strict",
               "--no-daemon", "--no-configuration-cache", "--console=plain", "--stacktrace"]
    session = None if _is_windows() else _VERIFICATION_SESSION.get()
    cache = Path(environment.get("GRADLE_USER_HOME", str(Path.home() / ".gradle")))
    key = None
    if session is not None and (cache / "caches/modules-2").is_dir() and wrapper.is_file():
        # No persisted marker is authority. Only this process's completed seed
        # can skip another startup; the actual product keeps strict offline checks.
        key = canonical_json_bytes({"fixture": regular_file_inventory(destination),
            "wrapper": hashlib.sha256(read_regular_file_bytes(wrapper, reject_symlink_parents=True)).hexdigest(),
            "command": product_command[:product_command.index("--offline")],
            "cache": str(cache), "environment": {name: environment.get(name) for name in
                ("JAVA_HOME", "GRADLE_USER_HOME", "GRADLE_OPTS", "JAVA_OPTS", "PATH")}})
        fingerprint = _stage_fingerprint(cache / "caches/modules-2")
        with session["lock"]:
            previous = session.setdefault("sdkDependencySeeds", {}).get(key)
        if previous is not None and previous == fingerprint:
            write_canonical_json(destination / "seed-timing.json", {"elapsedNs": 0, "reusedInProcess": True})
            return
    started = time.monotonic_ns()
    _run_online_seed(command, root, environment, destination)
    write_canonical_json(destination / "seed-timing.json", {
        "elapsedNs": time.monotonic_ns() - started, "reusedInProcess": False})
    if key is not None:
        fingerprint = _stage_fingerprint(cache / "caches/modules-2")
        with session["lock"]:
            if len(session["sdkDependencySeeds"]) < 8:
                session["sdkDependencySeeds"][key] = fingerprint


def seed_sdk_maven_binary_dependencies(root: Path, revision: str, wrapper: Path,
                                      environment, destination: Path, properties, *,
                                      consumer_target=None, native_archive=None) -> None:
    """Resolve the locked facade/Android tools against authenticated Contract bytes."""
    import json
    import tomllib
    from .contract_attestation import materialize_contract_payload
    from .inventory import require_semver, require_relative_path
    if __package__ == "ci.products":
        from ci.product_reuse import _runtime_worker_command
    else:
        from product_reuse import _runtime_worker_command

    component = properties['codexAgent.component']
    if component not in {'sdk-core', 'sdk-android'}:
        raise ValueError('Unsupported Maven SDK dependency seed component')
    core = component == 'sdk-core'
    from .sdk_facade_validation import FACADE_CONSUMER_TASKS
    from .sdk_facade_native_policy import _ROUTES
    if consumer_target is not None:
        if not core or consumer_target not in FACADE_CONSUMER_TASKS:
            raise ValueError('Dependency probe requires a registered Core consumer target')
        if (consumer_target in _ROUTES) != (native_archive is not None):
            raise ValueError('Native dependency probe requires its independent pinned archive')
    elif native_archive is not None:
        raise ValueError('Native archive requires an elected consumer target')
    if destination.exists() or destination.is_symlink():
        raise ValueError('Android dependency seed requires a fresh destination')
    require_regular_directory(destination.parent, 'Android dependency seed parent')
    destination.mkdir()
    (destination / 'gradle').mkdir()
    catalog = git_regular_blob_bytes(root, revision, 'gradle/libs.versions.toml', max_bytes=4 * 1024**2)
    versions = tomllib.loads(catalog.decode())['versions']
    if versions['kotlin'] != '2.3.10' or versions['agp'] != '9.2.1':
        raise ValueError('Android seed requires the reviewed Kotlin/AGP tool routing')
    (destination / 'gradle/libs.versions.toml').write_bytes(catalog)
    (destination / 'gradle.lockfile').write_bytes(git_regular_blob_bytes(root, revision,
        ('codex-agent-sdk' if core else 'codex-agent-runtime-android') +
        '/gradle-authenticated-contract.lockfile', max_bytes=4 * 1024**2))
    version = require_semver(properties['codexAgent.contractVersion'], 'Android seed Contract version')
    release = environment.get('GITHUB_ACTIONS') == 'true'
    manifest = materialize_contract_payload(
        *(Path(properties['codexAgent.' + name]) for name in
          ('contractPayload', 'contractMetadataReceipt', 'contractAttestation',
           'contractAttestationSignature', 'contractPublicKey')),
        destination / 'contract', required_trust_domain='release' if release else 'development',
        expected_contract_version=version, required_components=(
            ('common', 'android', 'jvm', 'ios-arm64', 'ios-simulator-arm64', 'macos-arm64',
             'macos-x64', 'linux-arm64', 'linux-x64', 'windows-x64', 'node-js', 'node-wasm')
            if core else ('android',)),
        keyring=root / 'gradle/release/product-signing-keys.json' if release else None,
        keys_directory=root / 'gradle/release/keys' if release else None,
    )
    metadata = ET.fromstring(git_regular_blob_bytes(root, revision,
        '.github/actions/sdk-ios-binary-worker/verification-metadata.xml', max_bytes=4 * 1024**2))
    namespace = 'https://schema.gradle.org/dependency-verification'
    if metadata.findtext('{' + namespace + '}configuration/{' + namespace + '}verify-metadata') != 'true':
        raise ValueError('Android dependency seed requires metadata verification')
    components = metadata.find('{' + namespace + '}components')
    if components is None:
        raise ValueError('Android dependency seed lacks pinned components')
    by_id = {tuple(component.get(key) for key in ('group', 'name', 'version')): component
             for component in components}

    def pin(parts, filename, digest):
        identity = ('.'.join(parts[:-3]), parts[-3], parts[-2])
        component = by_id.get(identity)
        if component is None:
            component = ET.SubElement(components, '{' + namespace + '}component',
                dict(zip(('group', 'name', 'version'), identity)))
            by_id[identity] = component
        known = [artifact for artifact in component if artifact.get('name') == filename]
        if known:
            if not any(value.get('value') == digest for artifact in known
                       for value in artifact.findall('{' + namespace + '}sha256')):
                raise ValueError('Android seed Contract pin conflicts with its verified payload')
            return
        artifact = ET.SubElement(component, '{' + namespace + '}artifact', {'name': filename})
        ET.SubElement(artifact, '{' + namespace + '}sha256', {'value': digest,
            'origin': 'Transient seed pin from authenticated Contract Maven allow-list'})

    for record in manifest['mavenFiles']:
        parts = Path(record['path']).parts[1:]
        pin(parts, parts[-1], record['sha256'].removeprefix('sha256:'))
        if parts[-1].endswith('.module'):
            module = destination / 'contract' / record['path']
            for variant in json.loads(module.read_bytes()).get('variants', []):
                for artifact in variant.get('files', []):
                    name = require_relative_path(artifact['name'], 'Contract module artifact alias')
                    url = require_relative_path(artifact['url'], 'Contract module artifact URL')
                    if '/' in name or '/' in url:
                        raise ValueError('Contract module seed alias must be a sibling file')
                    body = read_regular_file_bytes(module.parent / url, reject_symlink_parents=True)
                    pin(parts, name, hashlib.sha256(body).hexdigest())
    ET.register_namespace('', namespace)
    ET.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')
    (destination / 'gradle/verification-metadata.xml').write_bytes(
        ET.tostring(metadata, encoding='utf-8', xml_declaration=True))
    (destination / 'settings.gradle.kts').write_text(
        'pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }\n'
        'dependencyResolutionManagement {\n'
        '    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)\n'
        '    repositories {\n'
        '        exclusiveContent {\n'
        '            forRepository { maven { url = uri(layout.settingsDirectory.dir("contract/maven")) } }\n'
        '            filter { includeGroup("io.github.codex-agent-labs") }\n'
        '        }\n'
        '        google(); mavenCentral()\n'
        '    }\n'
        '}\n', encoding='utf-8')
    android_script = (
        'import com.android.build.gradle.internal.res.Aapt2FromMaven\n'
        'plugins { alias(libs.plugins.android.library); alias(libs.plugins.kotlin.jvm) apply false }\n'
        'android { namespace = "io.github.codex_agent_labs.dependencyseed"; compileSdk = 37\n'
        '    defaultConfig { minSdk = 26 }\n'
        '    compileOptions { sourceCompatibility = JavaVersion.VERSION_17; targetCompatibility = JavaVersion.VERSION_17 }\n'
        '}\n'
        f'dependencies {{ api("io.github.codex-agent-labs:codex-agent-core:{version}")\n'
        '    implementation(libs.androidx.browser); implementation(libs.androidx.sqlite)\n'
        '    implementation(libs.androidx.sqlite.framework); implementation(libs.kotlinx.coroutines.core); implementation(libs.okio)\n'
        '}\n'
        'dependencyLocking { lockAllConfigurations() }\n'
        'val aapt2 = Aapt2FromMaven.create(project) { null }\n'
        'tasks.register("resolveSdkAndroidDependencies") { doLast {\n'
        '    listOf("kotlinCompilerClasspath", "kotlinBuildToolsApiClasspath", "releaseCompileClasspath", "releaseRuntimeClasspath", "androidLintTool").forEach { name ->\n'
        '        configurations.getByName(name).files.forEach { println("SDK_DEPENDENCY ${it.name}") }\n'
        '    }\n'
        '    aapt2.aapt2Directory.files.forEach { println("SDK_AAPT2 ${it}") }\n'
        '} }\n')
    core_script = (
        '@file:OptIn(org.jetbrains.kotlin.gradle.ExperimentalWasmDsl::class)\n'
        'import org.jetbrains.kotlin.gradle.dsl.JvmTarget\n'
        'plugins { alias(libs.plugins.kotlin.multiplatform); alias(libs.plugins.android.kmp.library) }\n'
        'kotlin { explicitApi(); jvmToolchain(17)\n'
        '    android { namespace = "io.github.codex_agent_labs.dependencyseed"; compileSdk = 37; minSdk = 26; compilerOptions.jvmTarget.set(JvmTarget.JVM_17) }\n'
        '    jvm { compilerOptions.jvmTarget.set(JvmTarget.JVM_17) }\n'
        '    iosArm64(); iosSimulatorArm64(); macosArm64(); macosX64(); linuxArm64(); linuxX64(); mingwX64()\n'
        '    js { nodejs() }; wasmJs { nodejs() }\n'
        f'    sourceSets.commonMain.dependencies {{ api("io.github.codex-agent-labs:codex-agent-core:{version}") }}\n'
        '}\n'
        'dependencyLocking { lockAllConfigurations() }\n'
        'tasks.register("resolveSdkCoreDependencies") { doLast {\n'
        '    listOf("kotlinBuildToolsApiClasspath", "kotlinCompilerClasspath", "kotlinKlibCommonizerClasspath", "kotlinNativeBundleConfiguration",\n'
        '        "kotlinCompilerPluginClasspathAndroidMain", "kotlinCompilerPluginClasspathJvmMain", "kotlinCompilerPluginClasspathJsMain", "kotlinCompilerPluginClasspathWasmJsMain", "kotlinCompilerPluginClasspathMetadataCommonMain",\n'
        '        "allSourceSetsCompileDependenciesMetadata", "androidCompileClasspath", "androidRuntimeClasspath", "androidLintTool", "jvmCompileClasspath", "jvmRuntimeClasspath",\n'
        '        "jsCompileClasspath", "jsRuntimeClasspath", "jsNpmAggregated", "wasmJsCompileClasspath", "wasmJsRuntimeClasspath", "wasmJsNpmAggregated",\n'
        '        "iosArm64CompileKlibraries", "iosArm64CompilationDependenciesMetadata", "iosSimulatorArm64CompileKlibraries", "iosSimulatorArm64CompilationDependenciesMetadata",\n'
        '        "macosArm64CompileKlibraries", "macosArm64CompilationDependenciesMetadata", "macosX64CompileKlibraries", "macosX64CompilationDependenciesMetadata",\n'
        '        "linuxArm64CompileKlibraries", "linuxArm64CompilationDependenciesMetadata", "linuxX64CompileKlibraries", "linuxX64CompilationDependenciesMetadata", "mingwX64CompileKlibraries", "mingwX64CompilationDependenciesMetadata").forEach { name ->\n'
        '        configurations.getByName(name).files.forEach { println("SDK_DEPENDENCY ${it.name}") }\n'
        '    }\n'
        '} }\n')
    if consumer_target is not None:
        # Exercise exactly the selected compiler with disposable source, never
        # an SDK product task. Reuse the real consumer template's target routing.
        core_script = git_regular_blob_bytes(root, revision,
            'gradle/release/sdk-facade-consumer-template/build.gradle.kts', max_bytes=4 * 1024**2).decode('utf-8')
        coordinate = 'io.github.codex-agent-labs:codex-agent:$codexAgentSdkVersion'
        if core_script.count(coordinate) != 1:
            raise ValueError('Core dependency probe template has changed its fixed dependency')
        core_script = core_script.replace(coordinate,
            'io.github.codex-agent-labs:codex-agent-core:$codexAgentSdkVersion')
        probe = destination / 'src/commonMain/kotlin/DependencyProbe.kt'
        probe.parent.mkdir(parents=True)
        probe.write_text('internal fun dependencyProbe() = Unit\n', encoding='utf-8')
    (destination / 'build.gradle.kts').write_text(core_script if core else android_script, encoding='utf-8')
    original = _runtime_worker_command(wrapper, {}, environment, build_directory='.')
    command = [*original[:original.index('--offline')], '-p', str(destination),
        (FACADE_CONSUMER_TASKS[consumer_target] if consumer_target is not None else
         'resolveSdkCoreDependencies' if core else 'resolveSdkAndroidDependencies'), '--dependency-verification=strict',
        '--no-daemon', '--no-configuration-cache', '--console=plain']
    if core:
        command.append('-Pkotlin.native.distribution.type=prebuilt')
    if consumer_target is not None:
        command.extend([f'-PcodexAgent.consumerTarget={consumer_target}', f'-PcodexAgent.sdkVersion={version}'])
    if native_archive is not None:
        from .toolchain import _metadata_checksum, RUNTIME_VERIFICATION_METADATA
        if __package__ == 'ci.products':
            from ci.sdk_android_archive_provision import _copy_archive
        else:
            from sdk_android_archive_provision import _copy_archive
        kotlin_version = versions['kotlin']
        extension = 'zip' if consumer_target == 'windows-x64' else 'tar.gz'
        name = f'kotlin-native-prebuilt-{kotlin_version}-{_ROUTES[consumer_target][2]}.{extension}'
        expected = _metadata_checksum(git_regular_blob_bytes(root, revision,
            RUNTIME_VERIFICATION_METADATA, max_bytes=4 * 1024**2), name)
        pin(('org', 'jetbrains', 'kotlin', 'kotlin-native-prebuilt', kotlin_version, name),
            name, expected.removeprefix('sha256:'))
        (destination / 'gradle/verification-metadata.xml').write_bytes(
            ET.tostring(metadata, encoding='utf-8', xml_declaration=True))
        maven = destination / 'local-maven'
        cached = maven / 'org/jetbrains/kotlin/kotlin-native-prebuilt' / kotlin_version / name
        cached.parent.mkdir(parents=True)
        _copy_archive(Path(native_archive), cached, expected, 512 * 1024**2)
        # Gradle may reuse these bytes only after matching the remote checksum;
        # mavenLocal is deliberately NOT added as a resolution repository.
        command.append(f'-Dmaven.repo.local={maven}')
    started = time.monotonic_ns()
    run_strict_online_seed(command, cwd=root, environment=environment, destination=destination,
                           failure='Pinned SDK dependency seed failed')
    write_canonical_json(destination / 'seed-timing.json', {
        'elapsedNs': time.monotonic_ns() - started, 'consumerTarget': consumer_target})


def seed_sdk_ios_native_distribution(root: Path, revision: str, wrapper: Path,
                                     environment, destination: Path) -> None:
    """Seed pinned iOS dependencies and KGP's prebuilt tools, never product tasks.

    Gradle pins authenticate the distribution archive. Konan's own downloader
    handles its declared dependencies; its direct downloads are not Gradle inputs.
    """
    import tomllib
    if __package__ == "ci.products":
        from ci.product_reuse import _runtime_worker_command
    else:
        from product_reuse import _runtime_worker_command
    catalog = git_regular_blob_bytes(root, revision,
        'gradle/libs.versions.toml', max_bytes=4 * 1024**2)
    version = tomllib.loads(catalog.decode())['versions']['kotlin']
    if version != '2.3.10':
        raise ValueError('SDK native setup requires reviewed Kotlin 2.3.10 routing')
    if destination.exists() or destination.is_symlink():
        raise ValueError('SDK native setup requires a fresh diagnostic destination')
    require_regular_directory(destination.parent, 'SDK native setup parent')
    destination.mkdir()
    (destination / 'gradle').mkdir()
    (destination / 'gradle/libs.versions.toml').write_bytes(catalog)
    (destination / 'gradle/verification-metadata.xml').write_bytes(git_regular_blob_bytes(root, revision,
        '.github/actions/sdk-ios-binary-worker/verification-metadata.xml', max_bytes=4 * 1024**2))
    (destination / 'settings.gradle.kts').write_text(
        'pluginManagement { repositories { mavenCentral(); gradlePluginPortal() } }\n', encoding='utf-8')
    (destination / 'build.gradle.kts').write_text(
        f'plugins {{ kotlin("multiplatform") version "{version}" }}\n'
        'repositories { mavenCentral() }\n'
        'kotlin {\n'
        '    iosArm64(); iosSimulatorArm64()\n'
        '    sourceSets.commonMain.dependencies {\n'
        '        implementation(libs.kotlinx.coroutines.core)\n'
        '        implementation(libs.kotlinx.serialization.json)\n'
        '        implementation(libs.okio)\n'
        '    }\n'
        '}\n'
        'tasks.register("resolveSdkIosDependencies") {\n'
        '    doLast {\n'
        '        listOf("iosArm64CompileKlibraries", "iosSimulatorArm64CompileKlibraries", "kotlinCompilerClasspath", "kotlinKlibCommonizerClasspath", "allSourceSetsCompileDependenciesMetadata", "iosArm64CompilationDependenciesMetadata", "iosSimulatorArm64CompilationDependenciesMetadata").forEach { name ->\n'
        '            configurations.getByName(name).files.forEach { println("SDK_DEPENDENCY ${it.name}") }\n'
        '        }\n'
        '    }\n'
        '}\n', encoding='utf-8')
    original = _runtime_worker_command(wrapper, {}, environment, build_directory='.')
    command = [*original[:original.index('--offline')], '-p', str(destination),
        'downloadKotlinNativeDistribution', 'resolveSdkIosDependencies',
        '--dependency-verification=strict', '--no-daemon',
        '--no-configuration-cache', '--console=plain', '-Pkotlin.native.distribution.type=prebuilt']
    run_strict_online_seed(command, cwd=root, environment=environment, destination=destination,
                           failure='SDK native tool setup failed')
    from .inventory import load_canonical_json_bytes, require_array, require_exact_keys, require_integer, require_sha256
    from .toolchain import _tree_digest
    policy = require_exact_keys(load_canonical_json_bytes(git_regular_blob_bytes(root, revision,
        '.github/actions/sdk-ios-binary-worker/native-dependencies.json', max_bytes=64 * 1024)),
        {'schemaVersion', 'kotlinVersion', 'host', 'dependencies'}, 'SDK native dependency policy')
    if (require_integer(policy['schemaVersion'], 'SDK native dependency policy schema', 1) != 1 or
            policy['kotlinVersion'] != version or policy['host'] != 'macos_arm64'):
        raise ValueError('SDK native dependency policy differs from its fixed compiler/host')
    konan = Path(environment.get('KONAN_DATA_DIR', str(Path.home() / '.konan')))
    if not konan.is_absolute() or konan.resolve(strict=True) != konan:
        raise ValueError('SDK Konan data directory must be normalized')
    names = []
    for record in require_array(policy['dependencies'], 'SDK native dependencies'):
        require_exact_keys(record, {'name', 'treeSha256'}, 'SDK native dependency')
        name = record['name']
        if name not in {'libffi-3.3-1-macos-arm64', 'llvm-19-aarch64-macos-essentials-79'}:
            raise ValueError('Unsupported SDK native dependency')
        names.append(name)
        expected = require_sha256(record['treeSha256'], 'SDK native dependency tree')
        if _tree_digest(konan / 'dependencies' / name, 'SDK native dependency') != expected:
            raise ValueError('SDK native dependency differs from its approved immutable tree')
    if sorted(names) != ['libffi-3.3-1-macos-arm64', 'llvm-19-aarch64-macos-essentials-79']:
        raise ValueError('SDK native dependency policy must contain exactly the required two trees')


def prepare_core_consumer_dependencies(request, *, repository, revision, target, destination, native_archive, environment):
    from .sdk_compatibility import load_sdk_compatibility_request
    from .sdk_facade_inputs import _request
    from .signing_isolation import require_no_signing_secret
    require_no_signing_secret(environment)
    root = Path(repository).resolve(strict=True)
    value, _ = _request(Path(request))
    if value['target'] != target or Path(value['repository']) != root:
        raise ValueError('Dependency preparation differs from the elected Core consumer')
    compatibility = load_sdk_compatibility_request(Path(value['compatibilityRequest']))
    properties = {'codexAgent.component': 'sdk-core',
                  'codexAgent.contractVersion': value['contractVersion']}
    for field, key in (
        ('contract_payload', 'contractPayload'), ('contract_metadata_receipt', 'contractMetadataReceipt'),
        ('contract_attestation', 'contractAttestation'), ('contract_attestation_signature', 'contractAttestationSignature'),
        ('contract_public_key', 'contractPublicKey'),
    ):
        properties['codexAgent.' + key] = str(compatibility[field])
    environment = dict(environment)
    java_home = Path(environment['JAVA_HOME'])
    if not java_home.is_absolute():
        raise ValueError('Core dependency preparation requires absolute JAVA_HOME')
    environment['JAVA_HOME'] = str(java_home.resolve(strict=True))
    require_preprovisioned_gradle(git_regular_blob_bytes(root, revision,
        'gradle/wrapper/gradle-wrapper.properties', max_bytes=64 * 1024), environment)
    seed_sdk_maven_binary_dependencies(root, revision, root / 'gradlew', environment,
        Path(destination), properties, consumer_target=target, native_archive=native_archive)
    require_no_signing_secret(environment)


def main(argv=None):
    import argparse
    import os
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('request', 'repository', 'revision', 'target', 'destination'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--native-archive', type=Path)
    arguments = vars(parser.parse_args(argv))
    try:
        prepare_core_consumer_dependencies(**arguments, environment=os.environ)
    except FetchExhausted as error:
        return error.report()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
