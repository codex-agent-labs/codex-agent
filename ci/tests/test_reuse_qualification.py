"""Envelope tamper checks; native cryptography is exercised by hosted proof."""
import copy
import io
import json
from pathlib import Path
import subprocess
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from ci.tests import test_runtime_original_ci as fixture
import reuse_qualification as qualification
from products.inventory import canonical_json_bytes, load_canonical_json_bytes, sha256_bytes
from products.registry import PhaseInstanceId
from products.verified_evidence import runtime_original_cache

adapter, TARGET = fixture.adapter, fixture.TARGET


class ReuseQualificationTest(unittest.TestCase):
    def test_fixed_sdk_issuer_pins_original_and_requires_cold_capture(self):
        from products.inventory import write_canonical_json
        original = Path(__file__).resolve().parents[2] / "ci/tests/data/sdk-ios-qualification.json"
        spec = load_canonical_json_bytes(original.read_bytes())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            fixture_path = root / "ci/tests/data/sdk-ios-qualification.json"
            fixture_path.parent.mkdir(parents=True)
            work = root / "work"
            work.mkdir()
            write_canonical_json(work / "cache-manifest.json", [])
            def capture(plan, destination, **kwargs):
                self.assertTrue(kwargs["compact_recovery"])
                self.assertTrue(kwargs["qualify_original"])
                self.assertEqual(spec["workflowSha"], kwargs["trusted_workflow_sha"])
                self.assertEqual(spec["plan"], load_canonical_json_bytes(plan.read_bytes()))
                self.assertEqual(spec["receipt"], load_canonical_json_bytes(kwargs["binary_receipt_path"].read_bytes()))
                (destination / "original/shard").mkdir(parents=True)
                (destination / "original/shard/control.json").write_bytes(b"{}\n")
            fixture_path.write_bytes(original.read_bytes())
            with patch("products.inventory.git_regular_blob_bytes", return_value=original.read_bytes()), \
                    patch.object(adapter, "capture_sdk_ios_binary_upload", side_effect=capture) as cold, \
                    patch("products.restore.verify_phase_shard", return_value={
                        "receiptSha256": spec["receiptSha256"], "objectSha256": spec["objectSha256"]}), \
                    patch("hydrated_evidence.retain") as retain:
                source = qualification._qualify_frozen_sdk_ios(work, root, "a" * 40, "fixture")
                self.assertEqual("sdk-binary", source["kind"])
                self.assertEqual(spec["receipt"], source["receipt"])
                cold.assert_called_once()
                retain.assert_called_once()
            changed = {**spec, "artifactId": spec["artifactId"] + 1}
            fixture_path.write_bytes(canonical_json_bytes(changed))
            with patch("products.inventory.git_regular_blob_bytes", return_value=fixture_path.read_bytes()), \
                    patch.object(adapter, "capture_sdk_ios_binary_upload") as cold, \
                    self.assertRaisesRegex(ValueError, "independently reviewed original"):
                qualification._qualify_frozen_sdk_ios(work, root, "a" * 40, "fixture")
            cold.assert_not_called()

    def test_frozen_inventory_scope_reports_unrelated_sdk_changes(self):
        import hosted_reuse_proof as proof
        path = "gradle/build-logic/src/main/kotlin/CrossLanguageJavaScriptMetadataEvidence.kt"
        frozen = [{"product": "runtime", "component": "runtime-aggregate",
                   "phase": "metadata", "target": "aggregate"}]
        # Git enumeration is a fixture seam; real registered phase ownership is used.
        with patch.object(proof, "tree_entries", return_value=[(path, "blob")]), \
                patch.object(proof.subprocess, "check_output", return_value=path + "\n"):
            changed = proof.verify_frozen_inventories("a" * 40, frozen)
        self.assertEqual([{"product": "sdk", "component": "javascript",
                           "phase": "metadata", "target": "node"}], changed)

    def test_frozen_inventory_scope_still_rejects_retained_input_changes(self):
        import hosted_reuse_proof as proof
        path = "ci/products/aggregate.py"
        frozen = [{"product": "runtime", "component": "runtime-aggregate",
                   "phase": "metadata", "target": "aggregate"}]
        with patch.object(proof, "tree_entries", return_value=[(path, "blob")]), \
                patch.object(proof.subprocess, "check_output", return_value=path + "\n"):
            with self.assertRaisesRegex(ValueError, "Frozen product inventory changed"):
                proof.verify_frozen_inventories("a" * 40, frozen)

    def test_windows_native_installer_verifies_before_extracting(self):
        # Real byte hashing with a fixture pin; the fake binary is not native evidence.
        installer = Path(__file__).resolve().parents[2] / ".github/actions/restore-reuse-qualification/install-gh.sh"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            commands = root / "commands"
            commands.mkdir()
            archive = root / "fixture.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("bin/gh.exe", b"fixture, not a genuine executable")
                output.writestr("LICENSE", b"fixture")
            linux_archive = root / "fixture.tar.gz"
            with tarfile.open(linux_archive, "w:gz") as output:
                for member, body in (("gh_fixture/bin/gh", b"linux fixture"), ("gh_fixture/LICENSE", b"fixture")):
                    info = tarfile.TarInfo(member)
                    info.size = len(body)
                    output.addfile(info, io.BytesIO(body))
            pinned = "ae64e556ecc240b200f7eba60d550e4bb60d78e860e69dd88c449405b86067f4"
            linux_pinned = "bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386"
            source = installer.read_text()
            self.assertEqual(1, source.count(pinned))
            self.assertEqual(1, source.count(linux_pinned))
            installer = root / "install-fixture.sh"
            installer.write_text(source.replace(pinned, sha256_bytes(archive.read_bytes()).removeprefix("sha256:"))
                                 .replace(linux_pinned, sha256_bytes(linux_archive.read_bytes()).removeprefix("sha256:")))
            corrupted = root / "corrupted.zip"
            corrupted.write_bytes(archive.read_bytes() + b"tampered")
            scripts = {
                "uname": 'if [ "$1" = -s ]; then echo "$TEST_OS"; else echo x86_64; fi',
                "curl": 'for argument; do destination="$argument"; done; cp "$TEST_ARCHIVE" "$destination"',
                "shasum": 'echo "shasum unavailable" >&2; exit 127',
                # S85 try 5 (job 148426091592): the Windows image dropped unzip from Git Bash; extraction may use
                # only the Python the digest check already needs.
                "unzip": 'echo "unzip unavailable" >&2; exit 127',
                "tar": 'echo "tar unavailable" >&2; exit 127',
                "find": 'echo "find unavailable" >&2; exit 127',
            }
            for name, body in scripts.items():
                command = commands / name
                command.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n")
                command.chmod(0o755)
            for name, os_name, hash_ok in (("windows", "MINGW64_NT-10.0-20348", "true"),
                                          ("bad-hash", "MINGW64_NT-10.0-20348", "false"),
                                          ("linux", "Linux", "true"),
                                          ("unknown", "Unknown", "true")):
                with self.subTest(name=name):
                    work = root / name
                    work.mkdir()
                    fetched = linux_archive if name == "linux" else archive if hash_ok == "true" else corrupted
                    environment = {**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"],
                        "TEST_OS": os_name, "TEST_ARCHIVE": str(fetched),
                        "RUNNER_TEMP": str(work), "GITHUB_PATH": str(work / "path"),
                        "GITHUB_OUTPUT": str(work / "output")}
                    result = subprocess.run(["bash", str(installer)], env=environment,
                                            capture_output=True, text=True)
                    binary = work / "reuse-qualification-gh/bin/gh.exe"
                    self.assertEqual(0 if name != "bad-hash" else 1, result.returncode, result.stderr)
                    self.assertEqual(name == "windows", binary.exists())
                    if name == "windows":
                        self.assertEqual(b"fixture, not a genuine executable", binary.read_bytes())
                        self.assertEqual(str(binary.parent) + "\n", (work / "path").read_text())
                        self.assertEqual("supported=true\n", (work / "output").read_text())
                    elif name == "linux":
                        linux_binary = work / "reuse-qualification-gh/bin/gh"
                        self.assertEqual(b"linux fixture", linux_binary.read_bytes())
                        self.assertTrue(os.access(linux_binary, os.X_OK))
                        self.assertEqual(str(linux_binary.parent) + "\n", (work / "path").read_text())
                        self.assertEqual("supported=true\n", (work / "output").read_text())
                    elif name == "unknown":
                        self.assertEqual("supported=false\n", (work / "output").read_text())
                        self.assertFalse((work / "reuse-qualification-gh").exists())
                    else:
                        self.assertFalse((work / "output").exists())
                        self.assertIn("differs from its pinned SHA-256", result.stderr)

    def test_portable_benchmark_metrics_are_canonical_json(self):
        import ast
        source = ast.parse((Path(__file__).resolve().parents[1] / "hosted_reuse_proof.py").read_text())
        report = next(node.value for node in ast.walk(source) if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == "report" for target in node.targets)
                      and isinstance(node.value, ast.Dict)
                      and any(isinstance(key, ast.Constant) and key.value == "portableQualification"
                              for key in node.value.keys))
        metrics = next(value for key, value in zip(report.keys, report.values)
                       if isinstance(key, ast.Constant) and key.value == "portableQualification")
        for session in ({}, {"qualificationHits": 46, "qualificationVerificationSeconds": 12.375}):
            value = eval(compile(ast.Expression(metrics), "benchmark-metrics", "eval"), {"session": session})
            self.assertEqual(session.get("qualificationHits", 0), value["qualificationHits"])
            self.assertEqual(str(session.get("qualificationVerificationSeconds", 0)), value["qualificationVerificationSeconds"])
            self.assertEqual(value, load_canonical_json_bytes(canonical_json_bytes(value)))

    def test_aggregate_metadata_phase_is_distinct_from_signed_handoff(self):
        from ci.tests.test_products import phase_receipt
        from products.receipt import compute_build_key
        receipt = phase_receipt()
        receipt.update(product="runtime", component="runtime-aggregate", phase="metadata", target="aggregate")
        identity = {key: receipt[key] for key in ("product", "component", "phase", "target")}
        receipt["buildKey"] = compute_build_key(**identity, inputs=receipt["inputs"])
        digest = sha256_bytes(b"fixture")
        value = {"schemaVersion": 1, "sourceCommit": "a" * 40,
                 "verifierPolicySha256": digest, "originals": [{
                     "identity": {"policy": digest, "locator": {
                         "instance": identity, "workflowSha": "b" * 40, "artifact": {}, "job": {}}},
                     "receipt": receipt, "receiptSha256": sha256_bytes(canonical_json_bytes(receipt)),
                     "objectSha256": digest, "originalFiles": [{
                         "relativePath": "shard/phase-receipt.json", "bytes": 7, "sha256": digest}]}]}
        self.assertEqual(value, qualification.validate(value))
        with patch("products.verified_evidence.runtime_original_cache", return_value=object()), \
                self.assertRaisesRegex(ValueError, "aggregate signature admission"):
            qualification.export_originals([{"kind": "aggregate"}], Path("unused"), plan={},
                producer={}, source_commit="a" * 40, trusted_workflow_sha="b" * 40, token="fixture")

    def test_native_authority_pins_and_exact_original_bindings(self):
        case = fixture.RuntimeOriginalCiTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        # Keep the synthetic HTTP functions fixed for the whole verification
        # profile; restoring a patched verifier midway correctly changes it.
        for mocked in (patch("reuse.api_request", side_effect=case.api()), patch.object(
                adapter, "download_artifact_to_file", side_effect=case.download_fixture)):
            mocked.start()
            self.addCleanup(mocked.stop)
        with patch("reuse.api_request", side_effect=case.api()), patch.object(
                adapter, "download_artifact_to_file", side_effect=case.download_fixture):
            captured = adapter.capture_runtime_original_ci_phases(
                {"binary": case.receipts["binary"]}, case.root / "cold",
                target=TARGET, trusted_workflow_sha=case.pin, token="not-a-real-token",
                recovery_projection=True)
        receipt = load_canonical_json_bytes(case.receipts["binary"].read_bytes())
        instance = PhaseInstanceId("runtime", TARGET, "binary", TARGET)
        artifact = captured["artifacts"]["binary"]
        source = {"kind": "phase", "receipt": receipt,
                  "artifactId": artifact["id"], "artifactSha256": artifact["digest"]}
        plan = {"event": "pull_request", "pullRequest": case.producer["pullRequest"],
                "repository": case.producer["repository"]}
        with patch("reuse.api_request", side_effect=case.api()):
            artifact, _, observed, workflow = adapter._authenticate_runtime_original_reference_source(
                plan, {**case.producer, "runId": 100}, source,
                trusted_workflow_sha=case.pin, token="not-a-real-token")
        job = next(row for row in observed[0]["jobs"] if row["name"].endswith(f"-{TARGET}-binary-{TARGET}"))
        locator = adapter._runtime_original_locator(artifact, workflow, instance, job)
        original = runtime_original_cache().read(locator)
        self.assertIsNotNone(original)
        record = {**original, "receiptSha256": sha256_bytes(canonical_json_bytes(receipt))}
        value = {"schemaVersion": 1, "sourceCommit": "a" * 40,
                 "verifierPolicySha256": original["identity"]["policy"], "originals": [record]}
        self.assertEqual(value, qualification.validate(value))
        paired = copy.deepcopy(value)
        other = copy.deepcopy(record)
        other["identity"]["locator"]["artifact"]["id"] += 1
        paired["originals"].append(other)
        self.assertEqual(paired, qualification.validate(paired))
        other["receipt"]["outputs"][0]["sha256"] = sha256_bytes(b"different output")
        other["receiptSha256"] = sha256_bytes(canonical_json_bytes(other["receipt"]))
        with self.assertRaisesRegex(ValueError, "Same phase key has conflicting qualified outputs"):
            qualification.validate(paired)
        with patch("reuse.api_request", side_effect=case.api()):
            issued = qualification.export_originals([source], case.root / "issued.json", plan=plan,
                producer={**case.producer, "runId": 100}, source_commit="a" * 40,
                trusted_workflow_sha=case.pin, token="not-a-real-token")
        self.assertEqual(value, issued)
        with patch("reuse.api_request", side_effect=case.api()), self.assertRaises(FileExistsError):
            qualification.export_originals([source], case.root / "issued.json", plan=plan,
                producer={**case.producer, "runId": 100}, source_commit="a" * 40,
                trusted_workflow_sha=case.pin, token="not-a-real-token")
        self.assertEqual(canonical_json_bytes(value), (case.root / "issued.json").read_bytes())
        with patch("reuse.api_request", side_effect=case.api()), \
                patch("products.verified_evidence.RuntimeOriginalCache.read", return_value=None), \
                self.assertRaisesRegex(ValueError, "completed exact original"):
            qualification.export_originals([source], case.root / "unqualified.json", plan=plan,
                producer={**case.producer, "runId": 100}, source_commit="a" * 40,
                trusted_workflow_sha=case.pin, token="not-a-real-token")
        self.assertFalse((case.root / "unqualified.json").exists())
        path, bundle = case.root / "qualification.json", case.root / "bundle.jsonl"
        path.write_bytes(canonical_json_bytes(value))
        bundle.write_bytes(b"fixture, not a cryptographic attestation\n")
        pins = {"signer_commit": "a" * 40, "source_commit": "b" * 40,
                "policy_sha256": value["verifierPolicySha256"]}
        verified = subprocess.CompletedProcess([], 0, json.dumps(
            [{"verificationResult": {"statement": "fixture"}}]).encode(), b"")
        with patch.object(qualification.subprocess, "run", return_value=verified) as native:
            self.assertEqual(value, qualification.authenticate(path, bundle, **pins))
        command = native.call_args.args[0]
        self.assertEqual(subprocess.PIPE, native.call_args.kwargs.get("stdout"))
        self.assertNotIn("capture_output", native.call_args.kwargs)
        self.assertEqual(subprocess.PIPE, native.call_args.kwargs.get("stderr"))
        self.assertTrue(native.call_args.kwargs["check"])
        for flag, expected in (("--signer-digest", pins["signer_commit"]),
                ("--source-digest", pins["source_commit"]), ("--repo", qualification.REPOSITORY),
                ("--signer-workflow", f"{qualification.REPOSITORY}/{qualification.ISSUER_WORKFLOW}")):
            self.assertEqual(expected, command[command.index(flag) + 1])
        self.assertIn("--deny-self-hosted-runners", command)
        import hydrated_evidence
        from products.restore import verification_session
        with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(case.root / "raw-cache")}):
            projection_rows = [row for row in original["originalFiles"]
                               if not row["relativePath"].startswith("inputs/")]
            for row in projection_rows:
                hydrated_evidence.retain(row, case.root / "cold/phases/binary/original" / row["relativePath"])
            # The restored raw cache contains neither authority nor local seals.
            shutil.rmtree(case.root / "persistent-cache")
            shutil.rmtree(case.root / "authority")
            with verification_session() as session, patch.object(
                    qualification.subprocess, "run", return_value=verified) as native:
                projected = qualification.projection(locator, path, bundle,
                    signer_commit=pins["signer_commit"], source_commit=pins["source_commit"])
                self.assertIsNotNone(projected)
                self.assertEqual(1, session["qualificationHits"])
                self.assertEqual(sum(row["bytes"] for row in projection_rows), session["qualificationBodyReadBytes"])
                self.assertEqual(projected, qualification.projection(locator, path, bundle,
                    signer_commit=pins["signer_commit"], source_commit=pins["source_commit"]))
                self.assertEqual(1, native.call_count)
                self.assertFalse((case.root / "authority").exists())
            # A later public capture operation loses the first private session.
            # It must authenticate native authority again and use the real
            # shared fresh-locator path, rather than downloading the archive.
            options = {"CODEX_AGENT_REUSE_QUALIFICATION": str(path),
                       "CODEX_AGENT_REUSE_QUALIFICATION_BUNDLE": str(bundle),
                       "CODEX_AGENT_REUSE_QUALIFICATION_ISSUER": pins["signer_commit"],
                       "CODEX_AGENT_REUSE_QUALIFICATION_SOURCE": pins["source_commit"]}
            with patch.dict(os.environ, options), patch.object(
                    qualification.subprocess, "run", return_value=verified) as native, patch.object(
                    adapter, "download_artifact_to_file", side_effect=AssertionError("warm archive download")):
                reused = adapter.capture_runtime_original_ci_phases(
                    {"binary": case.receipts["binary"]}, case.root / "portable-warm",
                    target=TARGET, trusted_workflow_sha=case.pin, token="not-a-real-token",
                    recovery_projection=True)
            self.assertEqual(captured["artifacts"], reused["artifacts"])
            self.assertEqual(1, native.call_count)
            self.assertFalse((case.root / "persistent-cache/v1/verified-runtime-originals/blobs").exists())
            # Corruption cannot be converted into a completed private witness.
            hydrated_evidence.blob(projection_rows[0]).write_bytes(b"corrupt cache body")
            with verification_session() as session, patch.object(
                    qualification.subprocess, "run", return_value=verified), self.assertRaises(ValueError):
                qualification.projection(locator, path, bundle,
                    signer_commit=pins["signer_commit"], source_commit=pins["source_commit"])
            self.assertNotIn("qualifiedOriginalProjections", session)
        with patch.object(qualification.subprocess, "run", return_value=verified):
            for changed in ({**pins, "signer_commit": "c" * 40},
                            {**pins, "policy_sha256": "sha256:" + "0" * 64}):
                with self.assertRaisesRegex(ValueError, "incompatible"):
                    qualification.authenticate(path, bundle, **changed)
        for changed in ("receipt", "object", "policy", "duplicate"):
            tampered = copy.deepcopy(value)
            if changed == "receipt":
                tampered["originals"][0]["receipt"]["productVersion"] = "999.0.0"
            elif changed == "object":
                tampered["originals"][0]["objectSha256"] = "unhashed"
            elif changed == "policy":
                tampered["originals"][0]["identity"]["policy"] = "prior-policy"
            else:
                tampered["originals"].append(copy.deepcopy(record))
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                qualification.validate(tampered)
        with patch.object(qualification.subprocess, "run", side_effect=subprocess.CalledProcessError(
                1, ["gh", "attestation", "verify"], stderr=b"invalid signature or unsupported pin flag")), \
                self.assertRaises(subprocess.CalledProcessError):
            qualification.authenticate(path, bundle, **pins)
        with patch.object(qualification.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"[]")), \
                self.assertRaisesRegex(ValueError, "no verified"):
            qualification.authenticate(path, bundle, **pins)


if __name__ == "__main__":
    unittest.main()


class PortablePolicyTest(unittest.TestCase):
    def test_independent_source_and_loaded_code_profile(self):
        source = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory(prefix="portable-profile-test-") as temporary:
            root = Path(temporary).resolve()
            for folder in ("ci", ".github"):
                for path in (source / folder).rglob("*"):
                    relative = path.relative_to(source)
                    if (path.is_file() and path.suffix in {".py", ".json", ".yaml", ".yml", ".sh", ".js", ".mjs"}
                            and not {"tests", "__pycache__", "node_modules"}.intersection(relative.parts)):
                        target = root / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(path.read_bytes())
            def git(*args):
                return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout
            git("init", "-q")
            git("add", "ci", ".github")
            git("-c", "user.name=Qualification Test", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "Trusted control baseline")
            commit = git("rev-parse", "HEAD").decode().strip()
            script = ("import sys; sys.path.insert(0, sys.argv[1]); "
                      "import reuse_qualification as q; import product_reuse as p; "
                      "{mutation}; print(q._compatible_verifier(sys.argv[2]))")
            for mutation, successful in (
                ("pass", True),
                ("from pathlib import Path; from products.verified_evidence import _source_identity; "
                 "before = _source_identity(); caller = Path('.github/workflows/portable-reuse-proof.yml'); "
                 "caller.write_text(caller.read_text() + '\\n# caller-only change\\n'); "
                 "assert _source_identity() != before", True),
                ("p._retry_github_get = lambda operation: operation", False),
                ("q.LIMIT += 1", False),
                ("q.configure.__defaults__ = (False,)", False),
                ("from pathlib import Path; sdk = Path('.github/workflows/sdk-validation.yml'); "
                 "sdk.write_text(sdk.read_text() + '\\n# incompatible SDK policy change\\n')", False),
                ("from pathlib import Path; issuer = Path('.github/workflows/reuse-qualification.yml'); "
                 "issuer.write_text(issuer.read_text() + '\\n# incompatible issuer change\\n')", False),
                ("from pathlib import Path; Path('.github/extra-authority.py').write_text('# extra')", False),
            ):
                with self.subTest(mutation=mutation):
                    result = subprocess.run([sys.executable, "-I", "-S", "-c", script.format(mutation=mutation),
                                             str(root / "ci"), commit], cwd=root, capture_output=True, timeout=90)
                    self.assertEqual(result.returncode == 0, successful, result.stderr.decode())
                    git("checkout", "--", ".github/workflows")
            self.assertEqual(git("rev-parse", "HEAD").decode().strip(), commit)


class QualificationTransportTest(unittest.TestCase):
    def test_only_native_initialization_is_retried_with_identical_authority(self):
        import contextlib
        import io
        startup = b"public good verifier is not available (initialization may have failed)"
        unavailable = b"error creating Sigstore verifier: no valid Sigstore verifiers could be initialized"
        success = subprocess.CompletedProcess([], 0, b'[{"verificationResult":{"fixture":true}}]', b"")
        for stderr, final, calls, accepted in (
            (startup, success, 2, True),
            (startup, subprocess.CalledProcessError(1, "gh", stderr=startup), 2, False),
            (unavailable, success, 2, True),
            (unavailable, subprocess.CalledProcessError(1, "gh", stderr=unavailable), 2, False),
            (b"signature verification failed", success, 1, False),
        ):
            with self.subTest(stderr=stderr, accepted=accepted), \
                    patch.object(qualification.subprocess, "run", side_effect=[
                        subprocess.CalledProcessError(1, "gh", stderr=stderr), final]) as run, \
                    patch.object(qualification.time, "sleep") as pause, \
                    contextlib.redirect_stderr(io.StringIO()) as log:
                if accepted:
                    qualification._authenticate_native_subject(b"subject", b"bundle", "completion.json",
                        signer_commit="a" * 40, source_commit="b" * 40)
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        qualification._authenticate_native_subject(b"subject", b"bundle", "completion.json",
                            signer_commit="a" * 40, source_commit="b" * 40)
                self.assertEqual(calls, run.call_count)
                self.assertIn(stderr.decode(), log.getvalue())
                self.assertEqual(1 if calls == 2 else 0, pause.call_count)
                if calls == 2:
                    self.assertEqual(run.call_args_list[0], run.call_args_list[1])
                    pause.assert_called_once_with(2)

    def test_issuer_read_failure_joins_pending_reads_before_returning(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import product_reuse as products
        failed, jobs_started, release_jobs, jobs_finished = (Event() for _ in range(4))
        def read(url, _token):
            if "/git/commits/" in url:
                failed.set()
                raise ValueError("issuer read failed")
            return {}
        def jobs(*_args):
            jobs_started.set()
            self.assertTrue(release_jobs.wait(5))
            jobs_finished.set()
            return []
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(products, "api_json", side_effect=read), \
                patch.object(products, "paginated_items", side_effect=jobs), \
                patch.object(products, "_reuse_contract_ci_upload") as body, \
                ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(qualification._fetch_qualification_archive,
                Path(temporary) / "output", artifact_id=1, artifact_sha256="sha256:" + "a" * 64,
                run_id=2, run_attempt=1, signer_commit="b" * 40, source_commit="c" * 40, token="test")
            try:
                self.assertTrue(failed.wait(5))
                self.assertTrue(jobs_started.wait(5))
                self.assertFalse(future.done())
                self.assertFalse(jobs_finished.is_set())
            finally:
                release_jobs.set()
            with self.assertRaisesRegex(ValueError, "issuer read failed"):
                future.result(timeout=5)
            self.assertTrue(jobs_finished.is_set())
            body.assert_not_called()
            self.assertFalse((Path(temporary) / "output").exists())

    def test_carrier_reference_receipt_copy_is_exact(self):
        source = {"relativePath": "original", "receipt": {"original": "receipt bytes"}}
        raw = canonical_json_bytes(source["receipt"])
        member = {"relativePath": "original/shard/phase-receipt.json", "source": "original",
                  "sourcePath": "shard/phase-receipt.json", "sha256": sha256_bytes(raw), "bytes": len(raw)}
        self.assertEqual(qualification._original_receipt_bytes(source, [member]), raw)
        for field, changed in (("source", "other"), ("sourcePath", "other"),
                               ("bytes", len(raw) + 1), ("sha256", "sha256:" + "0" * 64)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                qualification._original_receipt_bytes(source, [{**member, field: changed}])
        with self.assertRaises(ValueError):
            qualification._original_receipt_bytes(source, [member, member])

    def test_fixed_issuer_metadata_and_bounded_artifact(self):
        import io
        import zipfile
        from threading import Barrier
        import product_reuse as products
        commit, issuer = "a" * 40, "b" * 40
        source = {"sha": commit, "tree": {"sha": "c" * 40},
                  "parents": [{"sha": "d" * 40}, {"sha": "e" * 40}]}
        run = {"id": 123, "run_attempt": 1, "path": ".github/workflows/portable-reuse-proof.yml",
               "event": "pull_request", "head_sha": commit,
               "repository": {"full_name": qualification.REPOSITORY, "fork": False},
               "head_repository": {"full_name": qualification.REPOSITORY, "fork": False},
               "pull_requests": [{"number": 31, "base": {"sha": "d" * 40}, "head": {"sha": "e" * 40}}],
               "referenced_workflows": [{"path": f"{qualification.REPOSITORY}/{qualification.ISSUER_WORKFLOW}@{issuer}",
                                         "sha": issuer}]}
        job = {"id": 456, "run_id": 123, "head_sha": commit, "name": "cold / qualify",
               "status": "completed", "conclusion": "success", "started_at": "2026-10-05T01:00:00Z",
               "completed_at": "2026-10-05T01:02:00Z"}
        def archive(extra=False):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as output:
                for name in ("qualification.json", "bundle.jsonl", "qualification-issue.json", "proof.json",
                             "prepare.json", "cache-save.json"):
                    output.writestr(name, b"{}\n")
                if extra:
                    output.writestr("private-key", b"untrusted")
            return stream.getvalue()
        raw = archive()
        artifact = {"id": 789, "digest": sha256_bytes(raw), "expired": False,
                    "name": "reuse-qualification-123-1", "created_at": "2026-10-05T01:01:00Z",
                    "archive_download_url": f"https://api.github.com/repos/{qualification.REPOSITORY}/actions/artifacts/789/zip",
                    "workflow_run": {"id": 123, "head_sha": commit}, "size_in_bytes": len(raw)}
        # All three independent issuer reads must overlap, including failures.
        reads = Barrier(3, timeout=5)
        def api(url, token):
            if "/actions/artifacts/" in url:
                return artifact
            reads.wait()
            if "/git/commits/" in url:
                return source
            return run
        jobs = [job]
        def list_jobs(*args):
            reads.wait()
            return jobs
        with tempfile.TemporaryDirectory(prefix="qualification-transport-test-") as temporary, \
                patch.object(products, "api_json", side_effect=api) as observed, \
                patch.object(products, "paginated_items", side_effect=list_jobs), \
                patch.object(products, "download_artifact", return_value=raw) as download, \
                patch.object(qualification, "authenticate", return_value={"localTransportTest": True}) as native:
            options = dict(artifact_id=789, artifact_sha256=artifact["digest"], run_id=123, run_attempt=1,
                           signer_commit=issuer, source_commit=commit, token="synthetic")
            result = qualification.fetch_qualification(Path(temporary) / "valid", **options)
            self.assertEqual(result["downloadedQualificationBytes"], len(raw))
            self.assertCountEqual([call.args[0] for call in observed.call_args_list], [
                f"https://api.github.com/repos/{qualification.REPOSITORY}/git/commits/{commit}",
                f"https://api.github.com/repos/{qualification.REPOSITORY}/actions/runs/123/attempts/1",
                artifact["archive_download_url"].removesuffix("/zip")])
            self.assertEqual(native.call_args.kwargs["signer_commit"], issuer)
            self.assertEqual(native.call_args.kwargs["source_commit"], commit)
            for field, changed in (("sha", "f" * 40), ("parents", source["parents"][::-1])):
                original = source[field]
                source[field] = changed
                with self.subTest(source=field), self.assertRaises(ValueError):
                    qualification.fetch_qualification(Path(temporary) / ("source-" + field), **options)
                source[field] = original
            for bad_jobs in ([job, dict(job)], [None]):
                jobs = bad_jobs
                with self.subTest(jobs=bad_jobs), self.assertRaises(ValueError):
                    qualification.fetch_qualification(Path(temporary) / "bad-jobs", **options)
            jobs = [job]
            for field, changed in (("event", "workflow_dispatch"), ("run_attempt", 2),
                                   ("path", ".github/workflows/ci.yml")):
                original = run[field]
                run[field] = changed
                with self.subTest(field=field), self.assertRaises(ValueError):
                    qualification.fetch_qualification(Path(temporary) / field, **options)
                run[field] = original
            job["conclusion"] = "failure"
            with self.assertRaisesRegex(ValueError, "did not succeed"):
                qualification.fetch_qualification(Path(temporary) / "failed", **options)
            job["conclusion"] = "success"
            artifact["created_at"] = "2026-10-05T01:03:00Z"
            with self.assertRaisesRegex(ValueError, "outside"):
                qualification.fetch_qualification(Path(temporary) / "wrong-window", **options)
            artifact["created_at"] = "2026-10-05T01:01:00Z"
            artifact["size_in_bytes"] = 32 * 1024 * 1024 + 1
            with self.assertRaisesRegex(ValueError, "transport limit"):
                qualification.fetch_qualification(Path(temporary) / "oversized", **options)
            artifact["size_in_bytes"] = len(raw)
            self.assertEqual(native.call_count, 1)
            self.assertEqual(download.call_count, 1)
            bad = archive(extra=True)
            download.return_value = bad
            artifact.update(digest=sha256_bytes(bad), size_in_bytes=len(bad))
            with self.assertRaisesRegex(ValueError, "unexpected"):
                qualification.fetch_qualification(Path(temporary) / "extra", **{**options, "artifact_sha256": artifact["digest"]})
            self.assertEqual(native.call_count, 1)
