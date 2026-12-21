"""Mocked original upload transport; captured bytes still require full replay."""
import copy
import io
from pathlib import Path
import stat
import unittest
from unittest import mock
import zipfile

from ci.tests import association_fixture
from ci.tests import test_runtime_supervisor_capture as supervisor_fixture
from ci.tests.test_product_resume_capture import archive, product_reuse
from ci.products.inventory import (load_canonical_json, publish_regular_tree as actual_publish_regular_tree,
                                   sha256_bytes)


class RuntimeResumeCaptureTest(unittest.TestCase):
    def setUp(self):
        fixture = supervisor_fixture.RuntimeSupervisorCaptureTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        for name in ("root", "plan_path", "environment", "producer", "pin", "run", "commit", "job", "artifact",
                     "association"):
            setattr(self, name, copy.deepcopy(getattr(fixture, name)))
        self.job["name"] = "product-validation / product-resume"
        self.contents = {
            "product-resume-inputs/plan/impact-plan.json": self.plan_path.read_bytes(),
            "product-resume-inputs/transport.json": b"untrusted nested provenance is retained, not authority\n",
            "product-resume-state/reuse-wave-result.json": b"synthetic state; full replay deliberately not exercised\n",
            "product-resume-state/raw/gradle.log": b"",
        }
        self.raw = archive(self.contents)
        self.artifact.update(name=f"codex-agent-product-resume-{self.producer['tree']}",
                             digest=sha256_bytes(self.raw), size_in_bytes=len(self.raw))

    def capture(self, destination, *, run=None, commit=None, jobs=None, artifact=None, raw=None,
                original_run_id=None, original_run_attempt=None, environment=None):
        with mock.patch.object(product_reuse, "api_json", side_effect=association_fixture.sequence([
            self.artifact if artifact is None else artifact,
            self.run if run is None else run, self.commit if commit is None else commit,
            self.artifact if artifact is None else artifact,
        ], self.association)) as query, mock.patch.object(product_reuse, "paginated_items", return_value=(
            [self.job] if jobs is None else jobs
        )) as listing, mock.patch.object(product_reuse, "download_artifact_to_file",
            side_effect=lambda artifact, token, destination, **kwargs:
                Path(destination).write_bytes(self.raw if raw is None else raw)) as download:
            result = product_reuse.capture_runtime_resume_upload(
                self.plan_path, destination, artifact_id=101, artifact_sha256=self.artifact["digest"],
                trusted_workflow_sha=self.pin, repository_root=self.root,
                environ=self.environment if environment is None else environment,
                original_run_id=original_run_id, original_run_attempt=original_run_attempt,
                token="not-a-real-token")
        return result, query, listing, download

    def test_later_dispatch_selects_explicit_original_run_without_spoofing_environment(self):
        later = {**self.environment, "GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "1"}
        result, _, listing, _ = self.capture(
            self.root / "build/later-run-resume-capture", environment=later,
            original_run_id=91, original_run_attempt=3)
        self.assertEqual(self.producer, result["captureProducer"])
        listing.assert_called_once_with(
            "https://api.github.com/repos/codex-agent-labs/codex-agent/actions/runs/91/attempts/3/jobs",
            "jobs", "not-a-real-token")

    def test_retry_locates_original_attempt_before_full_source_authentication(self):
        environment = {**self.environment, "GITHUB_RUN_ATTEMPT": "4"}
        original_job = {**self.job, "started_at": "2026-01-01T10:00:00Z",
                        "completed_at": "2026-01-01T11:00:00Z"}
        artifact = {**self.artifact, "created_at": "2026-01-01T10:30:00Z"}
        def jobs(url, *args):
            # GitHub also projects this old window into the later attempt,
            # changing the job ID without executing the successful job again.
            return [dict(original_job, id=999, run_attempt=4)] if "/attempts/4/" in url else [dict(original_job, run_attempt=3)]
        def query(url, *args):
            if "/artifacts/" in url: return artifact
            if url in self.association: return self.association[url]
            if "/commits/" in url: return self.commit
            attempt = int(url.rsplit("/", 1)[1])
            return {**self.run, "run_attempt": attempt, "run_started_at":
                    "2026-01-01T12:00:00Z" if attempt == 4 else "2026-01-01T09:59:00Z"}
        def selected_jobs(url, *args):
            if url.endswith("/artifacts"):
                return [artifact]
            return jobs(url, *args) if any(f"/attempts/{i}/" in url for i in (3, 4)) else []
        with mock.patch.object(product_reuse, "api_json", side_effect=query), \
                mock.patch.object(product_reuse, "paginated_items", side_effect=selected_jobs), \
                mock.patch.object(product_reuse, "download_artifact_to_file",
                    side_effect=lambda artifact, token, destination, **kw: Path(destination).write_bytes(self.raw)):
            result = product_reuse.capture_runtime_resume_upload(self.plan_path,
                self.root / "build/retry-original-state", artifact_id=101,
                artifact_sha256=artifact["digest"], trusted_workflow_sha=self.pin,
                repository_root=self.root, environ=environment, token="synthetic", allow_earlier_attempt=True)
        self.assertEqual(self.producer, result["captureProducer"])
        self.assertEqual("4", environment["GITHUB_RUN_ATTEMPT"])

    def test_wave_four_relay_requires_the_single_actual_execution(self):
        # Reuse the same validated plan and the same small ZIP for every arm.
        raw = archive({**self.contents, "runtime-state/value": b"unchanged"})
        prefix = f"codex-agent-runtime-wave-4-state-{self.producer['tree']}-attempt-"
        env = self.environment
        def stamp(hour):
            return f"2026-01-01T{hour:02d}:00:00Z"

        def capture(tag, current, executed, *, relay=True, fault=None):
            directory = self.root / "build" / tag
            artifact = dict(self.artifact, name=prefix + str(executed), digest=sha256_bytes(raw),
                            size_in_bytes=len(raw), created_at=stamp(10), updated_at=stamp(10))
            listed = [artifact]
            if fault == "duplicate":
                listed.append(dict(artifact, id=102))
            elif fault == "window":
                artifact["created_at"] = stamp(8)
            elif fault == "update":
                artifact["updated_at"] = stamp(12)
            elif fault == "head":
                artifact["workflow_run"] = dict(artifact["workflow_run"], head_sha="0" * 40)
            elif fault == "digest":
                artifact["digest"] = "sha256:" + "0" * 64
            elif fault == "id":
                artifact["id"] = 102
            elif fault == "name":
                artifact["name"] = prefix + "3"
            elif fault == "run":
                artifact["workflow_run"] = dict(artifact["workflow_run"], id=92)

            def get(url, *args):
                if "/artifacts/" in url:
                    return artifact
                if url in self.association:
                    return self.association[url]
                if "/commits/" in url:
                    return self.commit
                attempt = int(url.rsplit("/", 1)[1])
                run = dict(self.run, run_attempt=attempt, run_started_at=stamp(8 if attempt == 1 else 12))
                if fault == f"workflow-{attempt}":
                    run["referenced_workflows"] = [dict(run["referenced_workflows"][0], sha="0" * 40)]
                return run

            def page(url, *args):
                if url.endswith("/artifacts"):
                    return listed
                attempt = int(url.split("/attempts/")[1].split("/")[0])
                job = dict(self.job, name="product-validation / runtime-collect-4",
                           id=900 + attempt, run_attempt=attempt, started_at=stamp(9), completed_at=stamp(11))
                if attempt == 2 and (executed == 2 or fault in ("superseded", "failed")):
                    job.update(started_at=stamp(13), completed_at=stamp(15))
                    if fault == "failed":
                        job["conclusion"] = "failure"
                if fault == "job-head":
                    job["head_sha"] = "1" * 40
                return [job]

            if executed == 2 and fault is None:
                artifact.update(created_at=stamp(14), updated_at=stamp(14))
            with mock.patch.object(product_reuse, "api_json", side_effect=get), \
                    mock.patch.object(product_reuse, "paginated_items", side_effect=page), \
                    mock.patch.object(product_reuse, "download_artifact_to_file",
                        side_effect=lambda a, t, destination, **kw: Path(destination).write_bytes(raw)):
                result = product_reuse.capture_runtime_resume_upload(
                    self.plan_path, directory, artifact_id=101, artifact_sha256=sha256_bytes(raw),
                    trusted_workflow_sha=self.pin, repository_root=self.root, state_wave=4,
                    environ=dict(env, GITHUB_RUN_ATTEMPT=str(current)), token="synthetic",
                    allow_earlier_attempt=relay)
            self.assertEqual(executed, result["captureProducer"]["runAttempt"])
            self.assertEqual(900 + executed, result["observed"][0]["jobs"][0]["id"])
            self.assertEqual(b"unchanged", (directory / "original/runtime-state/value").read_bytes())
            return result

        for attempt in (1, 2):
            # For a fresh execution the exact transport record is unchanged.
            self.assertEqual(capture(f"direct-{attempt}", attempt, attempt, relay=False),
                             capture(f"relay-{attempt}", attempt, attempt))
        capture("carried", 2, 1)
        for fault in ("superseded", "failed", "duplicate", "workflow-1", "workflow-2", "head",
                      "job-head", "window", "update", "digest", "id", "name", "run"):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                capture(fault, 2, 1, fault=fault)
            self.assertFalse((self.root / "build" / fault).exists())
        for fault in ("workflow-1", "head", "job-head", "window", "update", "digest", "id", "name", "run"):
            with self.subTest(first=fault), self.assertRaises(ValueError):
                capture("first-" + fault, 1, 1, fault=fault)
        with self.assertRaises(ValueError):
            capture("future", 1, 2)

    def capture_members(self, destination, members):
        raw = archive(members)
        original = self.artifact
        self.artifact = {**original, "digest": sha256_bytes(raw), "size_in_bytes": len(raw)}
        try:
            return self.capture(destination, raw=raw)
        finally:
            self.artifact = original

    def test_exact_original_upload_preserves_empty_logs_nested_claims_and_caller_plan(self):
        before = self.plan_path.read_bytes()
        destination = self.root / "build/resume-capture"
        result, query, listing, download = self.capture(destination)
        originals = destination / "original"
        self.assertEqual({"product-resume-inputs", "product-resume-state"}, {path.name for path in originals.iterdir()})
        self.assertEqual(set(self.contents), {path.relative_to(originals).as_posix()
                                            for path in originals.rglob("*") if path.is_file()})
        for name, contents in self.contents.items():
            self.assertEqual(contents, (originals / name).read_bytes(), name)
        self.assertEqual(before, self.plan_path.read_bytes())
        self.assertEqual(result, load_canonical_json(destination / "capture-transport.json"))
        self.assertEqual(self.producer, result["captureProducer"])
        self.assertEqual(self.artifact, result["artifact"])
        self.assertEqual(self.run, result["observed"][0]["run"])
        self.assertEqual(self.commit, result["observed"][0]["testedCommit"])
        self.assertEqual([self.job], result["observed"][0]["jobs"])
        self.assertEqual(4 + len(self.association), query.call_count)
        listing.assert_called_once_with(
            "https://api.github.com/repos/codex-agent-labs/codex-agent/actions/runs/91/attempts/3/jobs",
            "jobs", "not-a-real-token")
        self.assertEqual((self.artifact, "not-a-real-token"), download.call_args.args[:2])
        self.assertEqual(product_reuse._CATALOG_LIMIT, download.call_args.kwargs["max_bytes"])
        # The fixture state is not valid JSON; capture therefore proves no phase replay.
        self.assertNotIn("fullReuse", result)

    def test_planned_native_upload_keeps_exact_job_window_plan_and_envelope_gates(self):
        from runtime_reference_transport import stage_original_reference_handoff
        roots = {name: self.root / 'planned-inputs' / name for name in
                 ('product-resume-inputs', 'product-resume-state')}
        for name, raw in self.contents.items():
            path = self.root / 'planned-inputs' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        (roots['product-resume-state'] / 'duplicate-plan.json').write_bytes(self.plan_path.read_bytes())
        # Mixed-producer original observations can exceed 16 MiB in aggregate,
        # without a large member or any product body in the transport.
        for label in ('a', 'b'):
            (roots['product-resume-state'] / f'observations-{label}.json').write_bytes(
                b'"' + label.encode() * (9 * 1024**2) + b'"\n')
        thin = self.root / 'thin-planned'
        stage_original_reference_handoff(roots, [], thin)
        physical = {path.relative_to(thin).as_posix(): path.read_bytes()
                    for path in thin.rglob('*') if path.is_file()}
        self.assertGreater(len(archive(physical)), 16 * 1024**2)
        self.job.update(name='product-validation / plan', started_at='2026-01-01T01:00:00Z',
                        completed_at='2026-01-01T01:02:00Z')
        self.artifact.update(name=f"codex-agent-planned-product-resume-{self.producer['tree']}",
                             created_at='2026-01-01T01:01:00Z')
        result, query, _, _ = self.capture_members(self.root / 'build/planned-success', physical)
        self.assertEqual('product-validation / plan', result['observed'][0]['jobs'][0]['name'])
        self.assertEqual(self.artifact['name'], result['artifact']['name'])
        self.assertEqual(4 + len(self.association), query.call_count)
        for index, (owner, change) in enumerate((
                ('job', {'conclusion': 'failure'}), ('job', {'name': 'product-validation / unrelated'}),
                ('artifact', {'created_at': '2026-01-01T01:03:00Z'}),
                ('artifact', {'expired': True}),
                ('artifact', {'name': f"codex-agent-planned-product-resume-{'0' * 40}"}))):
            with self.subTest(change=change), mock.patch.object(self, owner, {**getattr(self, owner), **change}), \
                    self.assertRaises(ValueError):
                self.capture_members(self.root / f'build/planned-rejected-{index}', physical)
        with self.assertRaisesRegex(ValueError, 'original-reference envelope'):
            self.capture_members(self.root / 'build/planned-unbounded-format', self.contents)
        with self.assertRaisesRegex(ValueError, 'transport limit'):
            self.capture(self.root / 'build/planned-oversized',
                         artifact={**self.artifact, 'size_in_bytes':
                                   product_reuse._PLANNED_RESUME_ZIP_LIMITS['max_archive_bytes'] + 1})

    def test_late_original_mutation_cannot_publish(self):
        destination = self.root / "build/rejected-resume-late-copy"

        def mutate_during_copy(source, output, **kwargs):
            (Path(source) / "original/product-resume-state/reuse-wave-result.json").write_bytes(
                b"changed during copy")
            actual_publish_regular_tree(source, output, **kwargs)

        with mock.patch.object(product_reuse, "publish_regular_tree", side_effect=mutate_during_copy), \
                self.assertRaisesRegex(ValueError, "pinned inventory"):
            self.capture(destination)
        self.assertFalse(destination.exists())

    def test_cli_forwards_only_explicit_upload_and_workflow_bindings(self):
        destination = self.root / "build/cli-resume-capture"
        with mock.patch.object(product_reuse, "capture_runtime_resume_upload") as capture, \
                mock.patch.dict(product_reuse.os.environ, {"GITHUB_TOKEN": "not-a-real-token"}, clear=True):
            self.assertEqual(0, product_reuse.main([
                "capture-runtime-resume-upload", "--plan", str(self.plan_path),
                "--destination", str(destination), "--artifact-id", "101",
                "--artifact-sha256", self.artifact["digest"], "--trusted-workflow-sha", self.pin]))
        capture.assert_called_once_with(
            self.plan_path, destination, artifact_id=101, artifact_sha256=self.artifact["digest"],
            trusted_workflow_sha=self.pin, token="not-a-real-token")

    def test_failed_unrelated_duplicate_or_crosspaired_original_job_is_rejected(self):
        cases = [dict(jobs=[]), dict(jobs=[self.job, self.job])]
        cases.extend(dict(jobs=[{**self.job, **changes}]) for changes in (
            {"name": "product-validation / runtime-linux-arm64-supervisor"},
            {"status": "in_progress"}, {"conclusion": "failure"},
            {"run_id": 92}, {"head_sha": "f" * 40},
        ))
        cases.extend(dict(run={**self.run, **changes}) for changes in (
            {"run_attempt": 2}, {"referenced_workflows": []}, {"event": "push"},
            {"pull_requests": [{**self.run["pull_requests"][0], "number": 999}]},
        ))
        cases.extend((dict(commit={**self.commit, "tree": {"sha": "f" * 40}}),
                      dict(commit={**self.commit, "parents": list(reversed(self.commit["parents"]))})))
        for index, case in enumerate(cases):
            destination = self.root / f"build/rejected-resume-job-{index}"
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.capture(destination, **case)
            self.assertFalse(destination.exists())

    def test_original_upload_id_name_digest_size_and_run_are_mandatory(self):
        cases = [dict(raw=b"not the caller-pinned archive bytes")]
        cases.extend(dict(artifact={**self.artifact, **changes}) for changes in (
            {"id": 102}, {"name": "codex-agent-product-resume-wrong-tree"}, {"expired": True},
            {"digest": "sha256:" + "0" * 64}, {"size_in_bytes": 1},
            {"workflow_run": {"id": 92, "head_sha": self.producer["commit"]}},
            {"workflow_run": {"id": 91, "head_sha": "f" * 40}},
            {"archive_download_url": "https://untrusted.invalid/archive.zip"},
        ))
        for index, case in enumerate(cases):
            destination = self.root / f"build/rejected-resume-upload-{index}"
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.capture(destination, **case)
            self.assertFalse(destination.exists())

    def test_root_shape_and_exact_caller_plan_binding_fail_closed(self):
        plan_name = "product-resume-inputs/plan/impact-plan.json"
        cases = [
            {name: contents for name, contents in self.contents.items() if not name.startswith("product-resume-state/")},
            {name: contents for name, contents in self.contents.items() if name != plan_name},
            {**self.contents, plan_name: b"different caller plan\n"},
            {**self.contents, plan_name: self.contents[plan_name] + b"\n"},
            {**self.contents, "unexpected/extra": b"extra"},
            {**self.contents, "unexpected-file": b"extra"},
            {**{name: data for name, data in self.contents.items() if not name.startswith("product-resume-state/")},
             "product-resume-state": b"not a directory"},
        ]
        for index, members in enumerate(cases):
            destination = self.root / f"build/rejected-resume-shape-{index}"
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.capture_members(destination, members)
            self.assertFalse(destination.exists())

    def test_hostile_archive_and_existing_destination_preserve_original_files(self):
        before = self.plan_path.read_bytes()
        destination = self.root / "build/resume-existing"
        destination.mkdir(parents=True)
        sentinel = destination / "original"
        sentinel.write_bytes(b"immutable prior capture")
        with mock.patch.object(product_reuse, "api_json") as query:
            with self.assertRaises(ValueError):
                product_reuse.capture_runtime_resume_upload(
                    self.plan_path, destination, artifact_id=101, artifact_sha256=self.artifact["digest"],
                    trusted_workflow_sha=self.pin, repository_root=self.root,
                    environ=self.environment, token="not-a-real-token")
        query.assert_not_called()
        self.assertEqual(b"immutable prior capture", sentinel.read_bytes())
        traversal_destination = self.root / "build/rejected-resume-traversal"
        with self.assertRaises(ValueError):
            self.capture_members(traversal_destination, {**self.contents, "../escape": b"bad"})
        self.assertFalse(traversal_destination.exists())
        self.assertFalse((self.root / "escape").exists())
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as zipped:
            for name, contents in sorted(self.contents.items()):
                zipped.writestr(name, contents)
            member = zipfile.ZipInfo("product-resume-state/symbolic")
            member.create_system = 3
            member.external_attr = (stat.S_IFLNK | 0o777) << 16
            zipped.writestr(member, "../../original")
        raw = output.getvalue()
        self.artifact.update(digest=sha256_bytes(raw), size_in_bytes=len(raw))
        symbolic_destination = self.root / "build/rejected-resume-symbolic"
        with self.assertRaises(ValueError):
            self.capture(symbolic_destination, raw=raw)
        self.assertFalse(symbolic_destination.exists())
        self.assertEqual(before, self.plan_path.read_bytes())
