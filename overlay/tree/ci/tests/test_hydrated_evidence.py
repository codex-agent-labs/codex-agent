"""Cache storage cannot manufacture qualified identities or portable trust."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import shutil
import unittest
from unittest.mock import patch

from ci.tests.test_runtime_original_ci import adapter  # Establish existing ci imports.
import hydrated_evidence as cache
from products.inventory import sha256_bytes


class HydratedEvidenceTest(unittest.TestCase):
    def test_hosted_storage_path_survives_child_without_creating_authority(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(cache.root())
            os.environ.update(GITHUB_ACTIONS="true", RUNNER_TEMP=str(Path(tempfile.gettempdir()).resolve()))
            expected = Path(os.environ["RUNNER_TEMP"]) / "hydrated-evidence"
            self.assertEqual(expected, cache.root())
            os.environ["CODEX_AGENT_HYDRATED_EVIDENCE"] = str(expected / "explicit")
            self.assertEqual(expected / "explicit", cache.root())
            os.environ["CODEX_AGENT_HYDRATED_EVIDENCE"] = "relative"
            with self.assertRaisesRegex(ValueError, "must be absolute"):
                cache.root()

    def test_windows_retention_uses_verified_bytes_and_atomic_no_replace(self):
        # Exercise the Windows branch locally; no claim of genuine Windows execution.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "original"
            source.write_bytes(b"immutable")
            record = {"bytes": 9, "sha256": sha256_bytes(b"immutable")}
            with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(root / "cache")}), \
                    patch.object(cache, "_is_windows", return_value=True, create=True), \
                    patch.object(cache, "_open_directory", side_effect=AssertionError("POSIX directory API")):
                cache.retain(record, source)
                self.assertTrue(cache.copy(record, root / "restored"))
                cache.retain(record, source)
                target = cache.blob(record)
                target.unlink()
                source.write_bytes(b"corrupted")
                with self.assertRaises(ValueError):
                    cache.retain(record, source)
                self.assertFalse(target.exists())
                self.assertEqual([], list(target.parent.iterdir()))
                source.write_bytes(b"immutable")
                for contents in (b"immutable", b"corrupted"):
                    def concurrent_writer(_source, destination):
                        destination.write_bytes(contents)
                        raise FileExistsError(destination)

                    with patch.object(cache.os, "rename", side_effect=concurrent_writer):
                        if contents == b"immutable":
                            cache.retain(record, source)
                        else:
                            with self.assertRaises(ValueError):
                                cache.retain(record, source)
                    self.assertEqual(contents, target.read_bytes())
                    self.assertEqual([target], list(target.parent.iterdir()))
                    target.unlink()
                target.parent.rmdir()
                outside = root / "outside"
                outside.mkdir()
                target.parent.symlink_to(outside, target_is_directory=True)
                with self.assertRaises(ValueError):
                    cache.retain(record, source)
                self.assertEqual([], list(outside.iterdir()))

    def test_hosted_manifest_includes_aggregate_unique_bytes_and_excludes_aliases(self):
        import json
        from ci.tests.test_products import phase_receipt
        from products.receipt import compute_build_key
        from products.inventory import canonical_json_bytes
        sources, references, inventory = [], [], []
        for component, phase, target, kind, body in (
                ("linux-x64", "binary", "linux-x64", "phase", b"phase"),
                ("runtime-aggregate", "metadata", "aggregate", "aggregate", b"aggregate")):
            receipt = phase_receipt()
            receipt.update(product="runtime", component=component, phase=phase, target=target)
            receipt["buildKey"] = compute_build_key(**{key: receipt[key] for key in
                ("product", "component", "phase", "target", "inputs")})
            prefix = (f"product-resume-state/prior-failed-runtime/{component}/{phase}/{target}/phases/{phase}/original"
                      if kind == "phase" else "product-resume-state/runtime-aggregate-release-evidence/0/handoffs/"
                      + sha256_bytes(canonical_json_bytes(receipt))[7:])
            sources.append(dict(relativePath=prefix, kind=kind, receipt=receipt,
                                artifactId=len(sources) + 1, artifactSha256=sha256_bytes(body)))
            row = dict(relativePath=prefix + "/body", bytes=len(body), sha256=sha256_bytes(body))
            inventory.append(row)
            references.append(dict(**row, source=prefix, sourcePath="body"))
        alias = {**inventory[0], "relativePath": "product-resume-inputs/alias"}
        inventory.append(alias)
        references.append(dict(**alias, source=sources[0]["relativePath"], sourcePath="body"))
        value = dict(schemaVersion=1, inventory=sorted(inventory, key=lambda r: r["relativePath"]),
                     sources=sorted(sources, key=lambda r: r["relativePath"]),
                     references=sorted(references, key=lambda r: r["relativePath"]))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {"CODEX_AGENT_HOSTED_CACHE_BACKEND": "local-fixture",
                    "CODEX_AGENT_CACHE_NODE": "local-node", "CODEX_AGENT_HYDRATED_EVIDENCE": str(root)}), \
                    patch.object(cache.subprocess, "run") as execute:
                for mode in ("restore", "save"):
                    cache.hosted(mode, value, root)
                    records = json.loads((root / f"cache-{mode}-manifest.json").read_text())
                    self.assertEqual({sha256_bytes(b"phase"), sha256_bytes(b"aggregate")},
                                     {row["sha256"] for row in records})
                    self.assertEqual(2, len(records))
                self.assertEqual(2, execute.call_count)

                import hosted_reuse_proof as proof
                from products.restore import verification_session
                spec = root / "fixture-spec.json"
                spec.write_bytes(b"{}\n")

                def prepare(_spec, work, _token):
                    (work / "original").mkdir()
                    (work / "original/runtime-original-references.json").write_bytes(canonical_json_bytes(value))

                def capture(_plan, _producer, source, rows, destination, **_options):
                    for row in rows:
                        path = destination / row["relativePath"]
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(b"phase" if source["kind"] == "phase" else b"aggregate")
                    return {"source": source["relativePath"]}

                def backend(_command, **options):
                    if options["env"]["INPUT_MODE"] == "save":
                        records = json.loads(Path(options["env"]["INPUT_MANIFEST"]).read_text())
                        self.assertEqual(2, len(records))
                        for row in records:
                            self.assertEqual(row["sha256"], sha256_bytes(cache.blob(row).read_bytes()))

                execute.side_effect = backend
                with verification_session(), patch.object(proof, "SPEC", spec), \
                        patch.object(proof, "prepare", side_effect=prepare), \
                        patch.object(proof.products, "_capture_runtime_original_reference_members", side_effect=capture) as captured, \
                        patch.object(proof.products, "_register_qualified_original_projections") as register:
                    proof.qualify_checkpoint(proof.PRODUCER, root / "checkpoint", "fixture-token",
                                             trusted_workflow_sha="a" * 40)
                self.assertEqual({"phase", "aggregate"}, {call.args[2]["kind"] for call in captured.call_args_list})
                self.assertEqual(["phase"], [source["kind"] for source in register.call_args.args[1]["sources"]])
                self.assertEqual(1, len(register.call_args.args[2]))

    def test_hosted_body_manifest_carries_only_authenticated_hash_and_size(self):
        import json
        row = {'relativePath': 'shard/object.zip', 'sha256': sha256_bytes(b'object'), 'bytes': 6,
               'gzipLevel': 0}  # A record cannot opt itself into a transport hint.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {'CODEX_AGENT_HOSTED_CACHE_BACKEND': 'fixture',
                    'CODEX_AGENT_CACHE_NODE': 'node', 'CODEX_AGENT_HYDRATED_EVIDENCE': str(root)}), \
                    patch.object(cache.subprocess, 'run') as execute:
                cache.hosted_records('restore', [row], root)
                self.assertEqual([{'sha256': row['sha256'], 'bytes': 6}],
                                 json.loads((root / 'cache-restore-manifest.json').read_text()))
                self.assertTrue(execute.call_args.kwargs['check'])
                cache.hosted_records('save', [row], root, already_compressed=True)
                self.assertEqual([{'sha256': row['sha256'], 'bytes': 6, 'gzipLevel': 0}],
                                 json.loads((root / 'cache-save-manifest.json').read_text()))

    def test_expired_private_projection_rehydrates_but_changed_custody_rejects(self):
        # Local fixture and mocked native envelope authentication, not hosted evidence.
        from ci.tests.test_runtime_original_ci import RuntimeOriginalCiTest, TARGET
        from products.inventory import canonical_json_bytes, load_canonical_json_bytes, snapshot_regular_tree
        from products.restore import verification_session, _stage_fingerprint, verify_phase_shard
        from products.verified_evidence import _source_identity
        import reuse_qualification
        case = RuntimeOriginalCiTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        captured = case.root / "projection-seed"
        with patch("reuse.api_request", side_effect=case.api()), \
                patch.object(adapter, "download_artifact_to_file", side_effect=case.download_fixture):
            adapter.capture_runtime_original_ci_phases({"binary": case.receipts["binary"]}, captured,
                target=TARGET, trusted_workflow_sha=case.pin, token="not-a-real-token", recovery_projection=True)
        original = captured / "phases/binary/original"
        instance = adapter._identity(load_canonical_json_bytes(case.receipts["binary"].read_bytes()))
        verified = verify_phase_shard(original / "shard", instance)
        rows = load_canonical_json_bytes((captured / "transport/original-ci-phases.json").read_bytes())[
            "recoveryProjection"]["originalFiles"]["binary"]
        locator = {"fixture": "process-private custody lifetime"}
        key = canonical_json_bytes(locator)
        record = {"identity": {"locator": locator}, "receipt": verified["receipt"],
                  "receiptSha256": sha256_bytes(verified["receiptBytes"]),
                  "objectSha256": verified["objectSha256"], "originalFiles": rows}
        envelope, bundle = case.root / "fixture-qualification.json", case.root / "fixture-bundle.jsonl"
        envelope.write_bytes(b"fixture qualification; native authentication mocked\n")
        bundle.write_bytes(b"fixture signature, not genuine native authority\n")
        with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(case.root / "lifetime-cache")}), \
                verification_session() as session, \
                patch.object(reuse_qualification, "_authenticate_bytes",
                             return_value={"originals": [record]}) as authenticate:
            for row in rows:
                if not row["relativePath"].startswith("inputs/"):
                    cache.retain(row, original / row["relativePath"])
            session["portableQualificationInputs"] = dict(path=envelope, bundle=bundle,
                signer_commit="a" * 40, source_commit="b" * 40)
            for condition in ("mutated", "symlink", "expired"):
                with self.subTest(condition=condition):
                    with tempfile.TemporaryDirectory(dir=case.root) as temporary:
                        source = Path(temporary).resolve() / "projection/original"
                        snapshot_regular_tree(original, source, allow_empty=True)
                        witness = source, _stage_fingerprint(source.parent), rows, _source_identity()
                        session["qualifiedOriginalProjections"] = {key: witness}
                        self.assertEqual(witness, adapter._qualified_original_projection(locator))
                        if condition == "mutated":
                            (source / "shard/phase-receipt.json").write_bytes(b"changed")
                        elif condition == "symlink":
                            shutil.rmtree(source)
                            source.symlink_to(Path(temporary) / "missing", target_is_directory=True)
                        if condition != "expired":
                            with self.assertRaises(ValueError):
                                adapter._qualified_original_projection(locator)
                            authenticate.assert_not_called()
                    if condition == "expired":
                        self.assertFalse(source.exists())
                        restored = adapter._qualified_original_projection(locator)
                        authenticate.assert_called_once()
                        self.assertNotEqual(source, restored[0])
                        self.assertTrue(restored[0].is_relative_to(session["root"]))
                        self.assertEqual(verified["receipt"],
                                         verify_phase_shard(restored[0] / "shard", instance)["receipt"])
                        self.assertEqual(1, session["qualificationHits"])

    def test_restored_bytes_require_fresh_provenance_and_current_policy(self):
        from ci.tests.test_runtime_original_ci import RuntimeOriginalCiTest, TARGET
        from products.inventory import load_canonical_json_bytes, snapshot_regular_tree
        from products.restore import verification_session
        from runtime_reference_transport import stage_original_reference_handoff, resolve_original_reference_handoff
        case = RuntimeOriginalCiTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        with patch("reuse.api_request", side_effect=case.api()), \
                patch.object(adapter, "download_artifact_to_file", side_effect=case.download_fixture):
            captured = case.root / "initial-cold"
            adapter.capture_runtime_original_ci_phases({"binary": case.receipts["binary"]}, captured,
                target=TARGET, trusted_workflow_sha=case.pin, token="not-a-real-token", recovery_projection=True)
        receipt = load_canonical_json_bytes(case.receipts["binary"].read_bytes())
        prefix = f"product-resume-state/prior-failed-runtime/{TARGET}/binary/{TARGET}/phases/binary/original"
        source = {"relativePath": prefix, "kind": "phase", "receipt": receipt,
                  "artifactId": case.artifacts["binary"]["id"], "artifactSha256": case.artifacts["binary"]["digest"]}
        inputs = case.root / "inputs"
        snapshot_regular_tree(captured, inputs / f"product-resume-state/prior-failed-runtime/{TARGET}/binary/{TARGET}", allow_empty=True)
        (inputs / "product-resume-inputs").mkdir()
        (inputs / "product-resume-inputs/control.json").write_bytes(b"current authenticated envelope\n")
        thin = case.root / "thin"
        refs = stage_original_reference_handoff({name: inputs / name for name in
            ("product-resume-inputs", "product-resume-state")}, [source], thin)
        # Copy only raw bodies to the restored storage. Drop every private seal.
        shutil.rmtree(case.root / "persistent-cache")
        with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(case.root / "restored-storage")}):
            for row in refs["references"]:
                if row["source"] is not None:
                    cache.retain(row, inputs / row["relativePath"])
            for policy_changed in (False, True):
                restored = case.root / f"restored-{policy_changed}"
                snapshot_regular_tree(thin, restored, allow_empty=True)
                transports = []
                with verification_session() as session, patch("reuse.api_request", side_effect=case.api()) as requests, \
                        patch.object(adapter, "download_artifact_to_file", side_effect=case.download_fixture) as download:
                    def capture_source(source, rows, target):
                        transports.append(adapter._capture_runtime_original_reference_members(
                            {"event": "pull_request", "pullRequest": case.producer["pullRequest"],
                             "repository": case.producer["repository"]}, {**case.producer, "runId": 100},
                            source, rows, target, trusted_workflow_sha=case.pin, token="not-a-real-token"))
                    resolve_original_reference_handoff(restored, refs, capture_source)
                    adapter._register_qualified_original_projections(restored, refs, transports,
                                                                    trusted_workflow_sha=case.pin)
                    self.assertEqual(0, transports[0]["rangeBytes"])
                    if policy_changed:
                        # A witness from a different policy is never a hit.
                        session["qualifiedOriginalProjections"] = {
                            key: (*value[:3], "prior-policy") for key, value in
                            session["qualifiedOriginalProjections"].items()}
                    result = adapter.capture_runtime_original_ci_phases(
                        {"binary": restored / prefix / "shard/phase-receipt.json"},
                        case.root / f"replayed-{policy_changed}", target=TARGET,
                        trusted_workflow_sha=case.pin, token="not-a-real-token", recovery_projection=True)
                    cold_downloads = download.call_count + sum(call.args[0].endswith("/zip") for call in requests.call_args_list)
                    self.assertEqual(1 if policy_changed else 0, cold_downloads)
                    self.assertEqual(case.artifacts["binary"]["digest"], result["artifacts"]["binary"]["digest"])
                    if not policy_changed:
                        from products.registry import PhaseInstanceId
                        instance = PhaseInstanceId("runtime", TARGET, "binary", TARGET)
                        with patch("reuse.api_request", side_effect=case.api(run=case.failed_run())):
                            recovered = adapter.capture_prior_failed_runtime_phases(
                                {"event": "pull_request", "pullRequest": case.producer["pullRequest"],
                                 "repository": case.producer["repository"]}, {"runId": 100, "runAttempt": 1},
                                {instance: receipt["buildKey"]}, case.root / "qualified-discovery",
                                trusted_workflow_sha=case.pin, token="not-a-real-token", attempts=(case.failed_run(),))
                        self.assertEqual({instance}, set(recovered))
                        self.assertEqual(0, download.call_count)
                        _, artifact, raw, job = case.second_attempt_phase("binary", changed_output=True)
                        with patch("reuse.api_request", side_effect=case.two_attempt_api(
                                {"binary": artifact}, [job], {"binary": raw})), \
                                patch.object(adapter, "download_artifact_to_file",
                                             side_effect=lambda _artifact, _token, destination, **_options: destination.write_bytes(raw)), \
                                self.assertRaisesRegex(ValueError, "conflicting output inventories"):
                            adapter.capture_prior_failed_runtime_phases(
                                {"event": "pull_request", "pullRequest": case.producer["pullRequest"],
                                 "repository": case.producer["repository"]}, {"runId": 100, "runAttempt": 1},
                                {instance: receipt["buildKey"]}, case.root / "conflicting-qualified-discovery",
                                trusted_workflow_sha=case.pin, token="not-a-real-token",
                                attempts=(case.failed_run(), case.failed_run(72, 3)))
                    with patch("products.verified_evidence._source_identity", return_value="changed-live-policy"), \
                            self.assertRaisesRegex(ValueError, "policy changed"):
                        adapter.capture_runtime_original_ci_phases(
                            {"binary": restored / prefix / "shard/phase-receipt.json"},
                            case.root / f"changed-live-{policy_changed}", target=TARGET,
                            trusted_workflow_sha=case.pin, token="not-a-real-token", recovery_projection=True)
            changed_job = [{**job, "conclusion": "failure"} for job in case.jobs]
            with patch("reuse.api_request", side_effect=case.api(jobs=changed_job)), self.assertRaises(ValueError):
                adapter._capture_runtime_original_reference_members(
                    {"event": "pull_request", "pullRequest": case.producer["pullRequest"],
                     "repository": case.producer["repository"]}, {**case.producer, "runId": 100}, source,
                    [row for row in refs["references"] if row["source"] == prefix], case.root / "wrong-provenance",
                    trusted_workflow_sha=case.pin, token="not-a-real-token")

    def test_miss_hit_tamper_and_wrong_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(root / "cache")}):
                source = root / "original"
                source.write_bytes(b"preserved immutable bytes")
                record = {"bytes": source.stat().st_size, "sha256": sha256_bytes(source.read_bytes())}
                self.assertFalse(cache.copy(record, root / "missing"))
                cache.retain(record, source)
                self.assertTrue(cache.copy(record, root / "restored"))
                self.assertEqual(source.read_bytes(), (root / "restored").read_bytes())
                self.assertFalse(cache.copy({**record, "sha256": "sha256:" + "0" * 64}, root / "wrong"))
                cache.blob(record).write_bytes(b"tampered")
                with self.assertRaises(ValueError):
                    cache.copy(record, root / "tampered")
                with self.assertRaises(ValueError):
                    cache.retain(record, source)
                self.assertEqual(b"preserved immutable bytes", source.read_bytes())

    def test_restored_symlinks_never_enter_trust(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(root / "cache")}):
                source = root / "original"
                source.write_bytes(b"immutable")
                record = {"bytes": 9, "sha256": sha256_bytes(b"immutable")}
                blob = cache.blob(record)
                blob.parent.mkdir(parents=True)
                blob.symlink_to(source)
                with self.assertRaises(ValueError):
                    cache.copy(record, root / "restored")
                blob.unlink()
                blob.parent.rmdir()
                outside = root / "outside"
                outside.mkdir()
                blob.parent.symlink_to(outside, target_is_directory=True)
                with self.assertRaises(ValueError):
                    cache.retain(record, source)
                self.assertEqual([], list(outside.iterdir()))


    def test_s95_eviction_frees_only_completed_blobs_on_the_checked_volume(self):
        # S95 sdk-collect-5: a capacity control may drop this job's stored bytes; no verdict depends on them.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            environ = {"CODEX_AGENT_HYDRATED_EVIDENCE": str(root / "cache")}
            source = root / "original"
            records = []
            for contents in (b"runtime member", b"another runtime member"):
                source.write_bytes(contents)
                record = {"bytes": len(contents), "sha256": sha256_bytes(contents)}
                with patch.dict(os.environ, environ):
                    cache.retain(record, source)
                records.append((record, contents))
            with patch.dict(os.environ, environ):
                shard = cache.blob(records[0][0]).parent
            pending = shard / ".pending-in-flight"
            pending.write_bytes(b"concurrent write")
            stray = shard / "not-a-blob"
            stray.write_bytes(b"left alone")
            misplaced = shard / (("0" if shard.name != "00" else "1") * 64)  # A digest outside its shard.
            misplaced.write_bytes(b"left alone")
            self.assertIsNone(cache.evict(root, {}))  # No storage root: nothing to free.
            with patch.object(cache.os, "stat", return_value=os.stat_result((0,) * 10)):
                self.assertIsNone(cache.evict(root, environ))  # Another volume frees nothing here.
            with patch.dict(os.environ, environ):
                self.assertTrue(all(cache.blob(record).is_file() for record, _ in records))
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(root / "cache" / "blobs", cache.evict(root, environ))
            report = json.loads(err.getvalue().split("hydrated-evidence-eviction ", 1)[1])
            self.assertEqual({"blobs": 2, "bytes": sum(len(contents) for _, contents in records),
                              "root": str(root / "cache" / "blobs")}, report)
            self.assertEqual(b"concurrent write", pending.read_bytes())
            self.assertEqual(b"left alone", stray.read_bytes())
            self.assertEqual(b"left alone", misplaced.read_bytes())
            with redirect_stderr(io.StringIO()):
                self.assertIsNone(cache.evict(root, environ))  # Nothing left to free.
            with patch.dict(os.environ, environ):
                for record, contents in records:
                    self.assertFalse(cache.blob(record).exists())
                    self.assertFalse(cache.copy(record, root / "miss"))
                    source.write_bytes(contents)
                    cache.retain(record, source)
                    restored = root / ("restored-" + record["sha256"][7:])
                    self.assertTrue(cache.copy(record, restored))
                    self.assertEqual(contents, restored.read_bytes())
            outside = root / "outside"
            foreign = outside / "blobs" / "ab" / ("ab" * 32)
            foreign.parent.mkdir(parents=True)
            foreign.write_bytes(b"not this job's storage")
            link = root / "linked"
            link.mkdir()
            (link / "blobs").symlink_to(outside / "blobs", target_is_directory=True)
            with redirect_stderr(io.StringIO()):
                self.assertIsNone(cache.evict(root, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(link)}))
            self.assertTrue(foreign.is_file())

    def test_blob_evicted_mid_copy_is_a_miss_and_mid_retain_is_stored_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.dict(os.environ, {"CODEX_AGENT_HYDRATED_EVIDENCE": str(root / "cache")}):
                source = root / "original"
                source.write_bytes(b"immutable")
                record = {"bytes": 9, "sha256": sha256_bytes(b"immutable")}
                cache.retain(record, source)
                target = cache.blob(record)

                def evicted_before_open(path, *_args, **_kwargs):
                    Path(path).unlink()
                    raise FileNotFoundError(path)
                with patch.object(cache, "_copy_exact", side_effect=evicted_before_open):
                    self.assertFalse(cache.copy(record, root / "restored"))
                self.assertFalse((root / "restored").exists())
                cache.retain(record, source)
                with patch.object(cache, "_copy_exact", side_effect=FileNotFoundError("other")), \
                        self.assertRaises(FileNotFoundError):
                    cache.copy(record, root / "restored")  # The blob is still there: not an eviction.
                with patch.object(cache, "sha256_file", side_effect=evicted_before_open):
                    cache.retain(record, source)
                self.assertEqual(b"immutable", target.read_bytes())


if __name__ == "__main__":
    unittest.main()
