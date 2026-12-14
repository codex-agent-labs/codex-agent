"""SDK final routing over an explicit mocked authenticated inspection boundary.

Fixtures use the real result field names and registered identities, not product
or CI proof. The production inspector retains all original evidence validation.
"""

from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import Mock, patch

from ci import sdk_completion as completion
from products.inventory import canonical_json_bytes
from products.registry import PHASE_INSTANCE_IDS


def inspected(phases):
    complete = all(row["state"] in {"retained", "reused"} for row in phases)
    return {"result": {"schemaVersion": 1, "result": "complete" if complete else "build-required",
        "fullReuse": complete, "phases": phases, "matrices": {"contract": [], "runtime": [], "sdk": []},
        "continuationRequirements": []}, "readyPlans": []}


def phase(identity, state="retained"):
    done = state in {"retained", "reused"}
    return {"product": identity.product, "component": identity.component, "phase": identity.phase,
        "target": identity.target, "state": state, "buildKey": "sha256:" + "a" * 64 if state != "waiting" else None,
        "receiptSha256": "sha256:" + "b" * 64 if done else None,
        "objectSha256": "sha256:" + "c" * 64 if done else None,
        "source": "stable" if state == "reused" else None, "transportSource": None, "misses": []}


class SdkCompletionTest(unittest.TestCase):
    def setUp(self):
        self.sdk = sorted(identity for identity in PHASE_INSTANCE_IDS if identity.product == "sdk")
        self.paths = (Path("/original/plan"), Path("/original/discovery"), Path("/original/state"))
        self.root = Path("/caller/repository")
        self.environment = {"CALLER": "original environment"}

    def call(self, value, **changes):
        with patch.object(completion.products, "inspect_products", return_value=value) as inspect:
            result = completion.require_sdk_completion(*self.paths, repository_root=self.root,
                environ=self.environment, **changes)
        self.inspect = inspect
        return result

    def test_all_registered_sdk_phases_must_be_retained_or_reused_and_originals_stay_unchanged(self):
        value = inspected([phase(identity, "retained" if index % 2 else "reused") for index, identity in enumerate(self.sdk)])
        original = deepcopy(value)
        self.assertEqual({"complete": True, "phaseCount": len(self.sdk), "fullReuse": True}, self.call(value))
        self.assertEqual(original, value)
        self.inspect.assert_called_once_with(*self.paths, repository_root=self.root, environ=self.environment)

    def test_repository_completion_uses_full_authenticated_dag_without_rewriting_originals(self):
        value = inspected([phase(identity) for identity in sorted(PHASE_INSTANCE_IDS)])
        original = deepcopy(value)
        policy = object()
        with patch.object(completion.products, "inspect_products", return_value=value) as inspect:
            report = completion.require_repository_completion(*self.paths,
                repository_root=self.root, environ=self.environment, completed_frozen=policy)
        inspect.assert_called_once_with(*self.paths, repository_root=self.root,
            environ=self.environment, completed_frozen=policy)
        self.assertEqual("passed", report["result"])
        self.assertEqual(len(PHASE_INSTANCE_IDS), report["phaseCount"])
        self.assertEqual(["contract", "runtime", "sdk"], [row["product"] for row in report["products"]])
        self.assertEqual([("contract", "runtime"), ("contract", "sdk"), ("runtime", "sdk")],
                         [(row["producerProduct"], row["consumerProduct"]) for row in report["edges"]])
        self.assertEqual(value["result"]["phases"], report["originalPhases"])
        self.assertEqual(original, value)
        # Every edge is transitive in the actual registry, not an invented
        # direct reference added to one of the immutable metadata receipts.
        terminals = {row["product"]: completion.products._identity(row) for row in report["products"]}
        for producer, consumer in (("contract", "runtime"), ("contract", "sdk"), ("runtime", "sdk")):
            self.assertNotIn(terminals[producer],
                             completion.products.phase_instance_dependencies(terminals[consumer]))

    def test_repository_completion_rejects_partial_state_and_authentication_failure(self):
        rows = [phase(identity) for identity in sorted(PHASE_INSTANCE_IDS)]
        for bad in (rows[:-1], rows + [rows[-1]], rows[1:] + rows[:1], []):
            with self.subTest(count=len(bad)), \
                    patch.object(completion.products, "inspect_products", return_value=inspected(bad)), \
                    self.assertRaises(ValueError):
                completion.require_repository_completion(*self.paths)
        for identity in PHASE_INSTANCE_IDS:
            bad = [phase(item, "waiting" if item == identity else "retained")
                   for item in sorted(PHASE_INSTANCE_IDS)]
            with self.subTest(identity=identity), \
                    patch.object(completion.products, "inspect_products", return_value=inspected(bad)), \
                    self.assertRaises(ValueError):
                completion.require_repository_completion(*self.paths)
        with patch.object(completion.products, "inspect_products", side_effect=ValueError("bad original")):
            with self.assertRaisesRegex(ValueError, "bad original"):
                completion.require_repository_completion(*self.paths)

    def test_repository_cli_holds_authority_until_exit_and_never_emits_failed_report(self):
        argv = ["--repository", "--plan", str(self.paths[0]), "--discovery-root", str(self.paths[1]),
                "--state-root", str(self.paths[2]), "--repository-root", str(self.root)]
        report = {"schemaVersion": 1, "result": "passed", "phaseCount": len(PHASE_INSTANCE_IDS)}
        for fail_exit in (False, True):
            @contextmanager
            def authority(_):
                yield {"completed_frozen": "fixture boundary, not genuine authority"}
                if fail_exit:
                    raise ValueError("authority changed")
            stdout = io.StringIO()
            with patch.object(completion, "completed_frozen_options", authority), \
                    patch.object(completion, "require_repository_completion", return_value=report) as verify, \
                    redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                if fail_exit:
                    with self.assertRaises(SystemExit):
                        completion.main(argv)
                    self.assertEqual("", stdout.getvalue())
                else:
                    self.assertEqual(0, completion.main(argv))
                    self.assertEqual(canonical_json_bytes(report).decode(), stdout.getvalue())
                verify.assert_called_once_with(*self.paths, repository_root=self.root, environ=os.environ,
                    completed_frozen="fixture boundary, not genuine authority")
        for extra in (["--partial-catalog-destination", "/unused"], ["--github-output", "/unused"]):
            with patch.object(completion, "require_repository_completion") as verify, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(argv + extra)
            verify.assert_not_called()

    def test_local_repository_uses_current_inputs_and_original_capability_without_ci_identity(self):
        import reuse_qualification as native
        from products import reuse
        instances = tuple(sorted(PHASE_INSTANCE_IDS))
        revision = "d" * 40
        policy = dict(schemaVersion=1, kind="completed-frozen-reuse", consumerCommit=revision,
            verifierPolicySha256="sha256:" + "a" * 64, artifactId=123, artifactSha256="sha256:" + "b" * 64,
            runId=45, runAttempt=1, signerCommit="e" * 40, sourceCommit="e" * 40)
        authorities = [dict(zip(completion.products._IDENTITY_KEYS, (
            item.product, item.component, item.phase, item.target)),
            flagsDigest="sha256:" + "c" * 64, toolchainProfileDigest="sha256:" + "e" * 64,
            outputSchemaVersion=1) for item in instances]
        phases = {item: phase(item) for item in instances}
        capability = Mock()
        capability.completed_phases.return_value = instances
        capability._values.return_value = ({}, phases)
        capability.envelope.side_effect = lambda row: {"original": row}
        expected = inspected(list(phases.values()))["result"]
        with tempfile.TemporaryDirectory(prefix="repository-local-") as temporary:
            root = Path(temporary).resolve()
            pinned = root / "policy.json"
            pinned.write_bytes(canonical_json_bytes(policy))
            for mutation in ("none", "policy", "source", "incomplete"):
                pinned.write_bytes(canonical_json_bytes(policy))
                capability.completed_phases.return_value = instances[:-1] if mutation == "incomplete" else instances
                def planned(*args, **kwargs):
                    if mutation == "policy":
                        pinned.write_bytes(canonical_json_bytes({**policy, "artifactId": 124}))
                    return deepcopy(expected), {}
                with patch.object(native, "fetch_completed_frozen", return_value=(capability, {})) as authenticate, \
                        patch.object(completion.products, "_git_value",
                            side_effect=[revision, "f" * 40] if mutation == "source" else lambda *_: revision), \
                        patch.object(completion.products, "_authorities", return_value=(authorities, None)), \
                        patch.object(completion.products, "_versions", return_value={"current": "Git versions"}), \
                        patch.object(reuse, "_phase_git_inventories", return_value={
                            item: ["current Git inventory"] for item in instances}) as inventories, \
                        patch.object(reuse, "advance_reuse", side_effect=planned) as advance:
                    if mutation != "none":
                        with self.assertRaises(ValueError):
                            completion.require_local_repository_completion(root, pinned, environ={"GH_TOKEN": "fixture-token"})
                        if mutation == "incomplete":
                            advance.assert_not_called()
                        continue
                    report = completion.require_local_repository_completion(root, pinned, environ={"GH_TOKEN": "fixture-token"})
                    self.assertEqual({"kind": "local", "commit": revision,
                        "completedPolicySha256": completion.sha256_bytes(canonical_json_bytes(policy))},
                        report["verificationContext"])
                    self.assertEqual(len(instances), report["phaseCount"])
                    self.assertEqual(expected["phases"], report["originalPhases"])
                    self.assertEqual(revision, authenticate.call_args.kwargs["revision"])
                    self.assertEqual(revision, authenticate.call_args.kwargs["consumer_commit"])
                    self.assertNotIn("producer", authenticate.call_args.kwargs)
                    self.assertIs(capability, advance.call_args.kwargs["completed_frozen"])
                    inventories.assert_called_once_with(root, revision, instances)
                    self.assertEqual(instances, advance.call_args.args[0])
                    self.assertEqual(set(instances), set(advance.call_args.args[1]))
                    for row in advance.call_args.args[1].values():
                        self.assertEqual(["current Git inventory"], row["inventory"])
                        self.assertEqual({"current": "Git versions"}, row["versions"])

    def test_local_repository_cli_rejects_hosted_or_mixed_controls_and_does_not_emit_failed_proof(self):
        argv = ["--repository", "--local", "--repository-root", "/actual/repository",
                "--completed-frozen-policy", "/actual/policy.json"]
        report = {"result": "passed", "verificationContext": {"kind": "local"}}
        with patch.object(completion, "require_local_repository_completion", return_value=report) as gate, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, completion.main(argv))
            self.assertEqual(canonical_json_bytes(report).decode(), output.getvalue())
            gate.assert_called_once_with(Path("/actual/repository"), Path("/actual/policy.json"))
        for extra in (["--plan", "/CI/plan"], ["--github-output", "/CI/output"],
                      ["--sdk-validation-tooling", "/CI/tooling"], ["--discovery-root", "/CI/state"]):
            with patch.object(completion, "require_local_repository_completion") as gate, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(argv + extra)
            gate.assert_not_called()
        for environment in ({"GITHUB_ACTIONS": "true"}, {"GITHUB_RUN_ID": "123"}):
            with self.assertRaisesRegex(ValueError, "hosted execution identity"):
                completion.require_local_repository_completion("/unused", "/unused", environ=environment)
        with patch.object(completion, "require_local_repository_completion", side_effect=ValueError("bad original")), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            completion.main(argv)
        self.assertEqual("", output.getvalue())

    def test_local_gradle_routes_only_repository_gate_and_preserves_failure(self):
        argv = ["--repository", "--local", "--gradle", "--repository-root", "/actual/repository",
                "--completed-frozen-policy", "/actual/policy.json"]
        with patch.object(completion, "run_local_repository_gradle", return_value={"result": "passed"}) as gate, \
                patch.object(completion, "require_local_repository_completion") as duplicate, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, completion.main(argv))
            gate.assert_called_once_with(Path("/actual/repository"), Path("/actual/policy.json"))
            duplicate.assert_not_called()
            self.assertEqual('{"result":"passed"}\n', output.getvalue())
        with tempfile.TemporaryDirectory(prefix="repository-gradle-") as temporary:
            root = Path(temporary).resolve()
            policy = root / "caller.json"
            policy.write_text("{}\n")
            report = root / "build/reports/repository/imported-product-evidence.json"
            def gradle(command, **options):
                script = Path(command[command.index("--init-script", command.index("--init-script") + 1) + 1])
                self.assertEqual(completion.LOCAL_REPOSITORY_INIT, script.read_text())
                self.assertEqual(":verifyRepository", command[-1])
                self.assertIn("--offline", command)
                self.assertTrue(options["check"])
                report.parent.mkdir(parents=True)
                report.write_bytes(canonical_json_bytes({"result": "passed"}))
            with patch.object(completion.subprocess, "run", side_effect=gradle) as run:
                self.assertEqual({"result": "passed"}, completion.run_local_repository_gradle(root, policy))
                self.assertEqual(1, run.call_count)
            with patch.object(completion.subprocess, "run", side_effect=completion.subprocess.CalledProcessError(1, "gradle")), \
                    self.assertRaises(completion.subprocess.CalledProcessError):
                completion.run_local_repository_gradle(root, policy)
            self.assertFalse(report.exists())
            report.symlink_to(policy)
            with patch.object(completion.subprocess, "run") as run, self.assertRaises(ValueError):
                completion.run_local_repository_gradle(root, policy)
            run.assert_not_called()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            completion.main(["--gradle", "--repository-root", "/unused"])

    def test_sdk_configuration_cache_lifecycle_keeps_one_init_and_fresh_authentication(self):
        # Real generated init/argv/output lifetime; Gradle and native auth are mocked.
        # This does not establish configuration-cache storage/reuse acceptance.
        with tempfile.TemporaryDirectory(prefix="sdk-cache-adapter-") as temporary:
            root = Path(temporary).resolve()
            policy = root / "caller.json"
            policy.write_bytes(b"{}\n")
            report = root / "build/reports/sdk/completed-sdk-evidence.json"
            for fail_second in (False, True):
                calls = []
                def gradle(command, **options):
                    script = Path(command[command.index("--init-script", command.index("--init-script") + 1) + 1])
                    init = script.read_text()
                    self.assertFalse(report.exists(), "No prior-pass report may survive into fresh verification")
                    self.assertIn("--offline", command)
                    self.assertIn("--no-build-cache", command)
                    self.assertIn("--configuration-cache-problems=fail", command)
                    self.assertNotIn("--no-configuration-cache", command)
                    self.assertEqual(":verifySdk", command[-1])
                    self.assertTrue(options["check"])
                    self.assertIn("abstract org.gradle.process.ExecOperations getProcesses()", init)
                    self.assertLess(init.index("@org.gradle.api.tasks.TaskAction"), init.index("def captured = new ByteArrayOutputStream()"))
                    self.assertIn("}.assertNormalExitValue()", init)
                    self.assertNotIn("doLast", init)
                    self.assertIn("outputs.upToDateWhen { false }", init)
                    self.assertIn("setDependsOn([authenticated])", init)
                    self.assertIn("'--sdk', '--local'", init)
                    self.assertIn("'--parity-policy'", init)
                    self.assertIn("'--parity-archive'", init)
                    self.assertNotIn("verifyRepository", init)
                    calls.append((list(command), script, init))
                    report.parent.mkdir(parents=True, exist_ok=True)
                    report.write_bytes(canonical_json_bytes({"result":"passed", "pass":len(calls)}))
                    if fail_second and len(calls) == 2:
                        raise completion.subprocess.CalledProcessError(1, command)
                with patch.object(completion.subprocess, "run", side_effect=gradle):
                    if fail_second:
                        with self.assertRaises(completion.subprocess.CalledProcessError):
                            completion.run_local_repository_gradle(root, policy, parity_policy=root / "parity.json",
                                parity_archive=root / "parity.zip", configuration_cache=True)
                        self.assertFalse(report.exists())
                    else:
                        self.assertEqual({"result":"passed", "pass":2}, completion.run_local_repository_gradle(
                            root, policy, parity_policy=root / "parity.json", parity_archive=root / "parity.zip",
                            configuration_cache=True))
                self.assertEqual(2, len(calls))
                self.assertEqual(calls[0], calls[1])
                self.assertFalse(calls[0][1].exists(), "Private generated init is removed after both passes")
        argv = ["--sdk", "--local", "--gradle", "--configuration-cache", "--repository-root", "/actual/repository",
            "--completed-frozen-policy", "/actual/completed.json", "--parity-policy", "/actual/parity.json",
            "--parity-archive", "/actual/parity.zip"]
        with patch.object(completion, "run_local_repository_gradle", return_value={"result":"passed"}) as gate, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, completion.main(argv))
            self.assertIs(gate.call_args.kwargs["configuration_cache"], True)
        for omitted in ("--sdk", "--local", "--gradle"):
            with patch.object(completion, "run_local_repository_gradle") as gate, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main([arg for arg in argv if arg != omitted])
            gate.assert_not_called()

    def test_every_unresolved_sdk_identity_rejects_even_when_all_worker_matrices_are_empty(self):
        for identity in self.sdk:
            for state in ("build", "waiting"):
                with self.subTest(identity=identity, state=state):
                    value = inspected([phase(identity, state)])
                    with self.assertRaisesRegex(ValueError, "Selected SDK phases remain unresolved") as error:
                        self.call(value)
                    self.assertIn(f"{identity.component}/{identity.phase}/{identity.target}: {state}", str(error.exception))

    def test_original_parity_consumes_held_bytes_and_checks_exact_inputs_not_retrieval_state(self):
        # Small archive fixture at explicit mocked official observation boundaries.
        # It is not a hosted proof or an independently admissible success marker.
        from products.registry import NATIVE_BINDINGS
        rows = [phase(item) for item in sorted(PHASE_INSTANCE_IDS)]
        producer = dict(repository="codex-agent-labs/codex-agent", workflowPath=".github/workflows/ci.yml",
            commit="a" * 40, tree="b" * 40, event="pull_request", pullRequest=31, runId=12, runAttempt=1)
        job = dict(id=13, name="product-validation / sdk-parity / sdk-parity",
            started_at="2026-10-20T12:00:00Z", completed_at="2026-10-20T13:00:00Z")
        observation = dict(run={"head_sha": "c" * 40}, jobs=[job])
        names = {"canonical-api.json", "canonical-coverage.json", "binding-obligations-m11.json",
            *(name + "-parity.json" for name in (*NATIVE_BINDINGS, "kotlin", "java",
                "javascript-typescript", "swift", "objective-c", "c-abi"))}
        evidence = {name: canonical_json_bytes({"fixture": name}) for name in names}
        digest = lambda value: completion.sha256_bytes(value).removeprefix("sha256:")
        baseline = dict(schemaVersion=2, phase="M11", result="passed", capabilityCount=556,
            languageCount=11, scenarioCount=14, active=6104, pending=0, excluded=12, satisfied=6104, missing=0,
            canonicalApiSha256=digest(evidence["canonical-api.json"]),
            canonicalCoverageSha256=digest(evidence["canonical-coverage.json"]),
            evidenceFiles=[dict(path=name, bytes=len(raw), sha256=digest(raw))
                           for name, raw in sorted(evidence.items())])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            policy_path, archive = root / "policy.json", root / "original.zip"
            for mutation in ("none", "retrieval", "key", "receipt", "duplicate", "missing", "count",
                             "inventory", "extra", "archive", "recipe", "job", "window", "policy", "authentication",
                             "fetch", "oversize"):
                originals, report = deepcopy(rows), deepcopy(baseline)
                if mutation == "retrieval":
                    originals[0].update(state="reused", source="stable", transportSource="stable")
                if mutation in ("key", "receipt"):
                    originals[0]["buildKey" if mutation == "key" else "receiptSha256"] = "sha256:" + "f" * 64
                if mutation == "duplicate":
                    originals.append(originals[-1])
                if mutation == "count":
                    report["satisfied"] -= 1
                if mutation == "inventory":
                    report["evidenceFiles"][0]["sha256"] = "e" * 64
                with zipfile.ZipFile(archive, "w") as zipped:
                    for name, raw in evidence.items():
                        zipped.writestr("m11/" + name, raw)
                    zipped.writestr("sdk-parity.json", canonical_json_bytes(report))
                    if mutation != "missing":
                        zipped.writestr("original-phase-identities.json", canonical_json_bytes(originals))
                    zipped.writestr("consumer.log", b"fixture only\n")
                    if mutation == "extra":
                        zipped.writestr("unexpected", b"extra")
                policy = dict(schemaVersion=1, kind="completed-sdk-parity", producer=producer,
                    workflowSha="d" * 40, jobId=14 if mutation == "job" else 13,
                    artifactId=15, artifactSha256=completion.sha256_bytes(archive.read_bytes()))
                policy_path.write_bytes(canonical_json_bytes(policy))
                metadata = dict(size_in_bytes=archive.stat().st_size, created_at=(
                    "2026-10-21T12:30:00Z" if mutation == "window" else "2026-10-20T12:30:00Z"))
                if mutation == "archive":
                    metadata["size_in_bytes"] += 1
                metadata["name"] = "codex-agent-sdk-binding-parity-" + producer["tree"]
                if mutation == "oversize":
                    metadata["size_in_bytes"] = 32 * 1024 * 1024 + 1
                original_bytes = archive.read_bytes()
                def download(artifact, token, destination, limit, digest, size):
                    self.assertIs(artifact, metadata)
                    self.assertEqual(32 * 1024 * 1024, limit)
                    self.assertEqual(len(original_bytes), size)
                    self.assertEqual(completion.sha256_bytes(original_bytes), digest)
                    with destination.open("xb") as stream:
                        stream.write(original_bytes)
                    return artifact, destination
                def official(*args, **kwargs):
                    if mutation == "policy":
                        policy_path.write_bytes(b"{}\n")
                    return metadata
                with self.subTest(mutation=mutation), \
                        patch.object(completion.products, "_observe_ci_producer_jobs",
                            side_effect=ValueError("failed original") if mutation == "authentication" else None,
                            return_value=[observation]) as observe, \
                        patch.object(completion.products, "_contract_ci_upload_metadata", side_effect=official) as metadata_read, \
                        patch.object(completion.products, "_download_contract_ci_upload_bytes", side_effect=download) as transport, \
                        patch.object(completion.products, "_download_contract_ci_upload",
                            side_effect=AssertionError("A second metadata acquisition is forbidden")), \
                        patch.object(completion, "git_inventory",
                            side_effect=["original", "changed" if mutation == "recipe" else "original"]) as recipe:
                    supplied_archive = None if mutation in {"fetch", "oversize"} else archive
                    if mutation not in ("none", "retrieval", "fetch"):
                        with self.assertRaises(ValueError):
                            completion._completed_parity(root, "e" * 40, inspected(rows)["result"],
                                                         policy_path, supplied_archive, "token")
                        transport.assert_not_called()
                        continue
                    result = completion._completed_parity(root, "e" * 40, inspected(rows)["result"],
                                                         policy_path, supplied_archive, "token")
                    metadata_read.assert_called_once()
                    self.assertEqual(1 if mutation == "fetch" else 0, transport.call_count)
                    self.assertEqual(original_bytes, archive.read_bytes())
                    self.assertEqual(producer, result["producer"])
                    self.assertEqual(112, result["phaseCount"])
                    self.assertEqual(6104, result["satisfied"])
                    self.assertEqual(policy["artifactSha256"], result["artifactSha256"])
                    self.assertEqual(producer["tree"], recipe.call_args_list[0].args[1])
                    self.assertEqual("e" * 40, recipe.call_args_list[1].args[1])
                    self.assertEqual({"parity": {
                        "path": ".github/workflows/sdk-binding-parity.yml", "sha": "d" * 40}},
                        observe.call_args.kwargs["trusted_workflows_by_phase"])
                    self.assertNotIn("native_job_ids_by_phase", observe.call_args.kwargs)

    def test_hosted_parity_reuses_current_private_state_and_rejects_missing_authority_or_phase(self):
        self.assertTrue(hasattr(completion, "require_hosted_sdk_parity"))
        # Native/state authentication and original parity are explicit fixture seams;
        # the real repository closure checker and actual hosted consumer identity run.
        rows = [phase(item) for item in sorted(PHASE_INSTANCE_IDS)]
        environment = {"GITHUB_ACTIONS": "true", "GITHUB_JOB": "sdk-parity", "GITHUB_TOKEN": "fixture",
                       "GITHUB_RUN_ID": "21", "GITHUB_RUN_ATTEMPT": "2"}
        plan = dict(repository="codex-agent-labs/codex-agent", event="pull_request", pullRequest=31,
                    validationCommit="e" * 40, validationTree="f" * 40)
        consumer = completion.products._consumer(plan, environment)
        for mode in ("ok", "incomplete", "authority", "job", "local", "late-state", "late-source"):
            native = Mock()
            selected = inspected(rows[:-1] if mode == "incomplete" else rows)["result"]
            state = Mock(completed_frozen=native, consumer=consumer, producer=consumer["producer"],
                         plan=plan, prior=selected)
            original = deepcopy(selected)
            env = dict(environment)
            if mode == "job":
                env["GITHUB_JOB"] = "not-parity"
            if mode == "local":
                env.pop("GITHUB_ACTIONS")
            def inspect(*args, **options):
                self.assertIs(env, options["environ"])
                self.assertIs(native, options["completed_frozen"])
                options["_verified_state_consumer"](state)
                if mode == "late-state":
                    raise ValueError("late state failure")
                return {"result": selected}
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary, \
                    patch.object(completion.products, "inspect_products", side_effect=inspect) as replay, \
                    patch.object(completion.products, "_git_value",
                        return_value="0" * 40 if mode == "late-source" else plan["validationCommit"]), \
                    patch.object(completion, "_completed_parity", return_value={"result": "passed", "artifactId": 15}) as parity:
                def call():
                    return completion.require_hosted_sdk_parity(*self.paths, repository_root=Path(temporary),
                        parity_policy=Path("/approved/original.json"), environ=env,
                        completed_frozen=None if mode == "authority" else native)
                if mode != "ok":
                    with self.assertRaises(ValueError):
                        call()
                else:
                    report = call()
                    self.assertEqual(112, report["phaseCount"])
                    self.assertEqual("hosted-original-parity-reuse", report["verificationContext"]["kind"])
                    self.assertEqual(consumer["producer"], report["verificationContext"]["producer"])
                    self.assertEqual(rows, report["originalPhases"])
                    native.check_consumer.assert_called_once_with(consumer)
                    parity.assert_called_once_with(Path(temporary).resolve(), plan["validationCommit"],
                        selected, Path("/approved/original.json"), None, "fixture")
                self.assertEqual(original, selected)
                if mode in {"incomplete", "authority", "job", "local"}:
                    parity.assert_not_called()
                if mode in {"authority", "job", "local"}:
                    replay.assert_not_called()

    def test_hosted_parity_cli_keeps_native_lifetime_and_emits_nothing_on_late_failure(self):
        self.assertTrue(hasattr(completion, "require_hosted_sdk_parity"))
        argv = ["--hosted-parity", "--plan", str(self.paths[0]), "--discovery-root", str(self.paths[1]),
                "--state-root", str(self.paths[2]), "--repository-root", str(self.root),
                "--completed-frozen-policy", "/approved/native.json", "--parity-policy", "/approved/parity.json"]
        native = object()
        events = []
        report = {"result": "passed", "fixture": "not hosted evidence"}
        for late in (False, True):
            @contextmanager
            def authority(args):
                self.assertEqual(Path("/approved/native.json"), args.completed_frozen_policy)
                events.append("enter")
                yield {"completed_frozen": native}
                events.append("exit")
                if late:
                    raise ValueError("native policy changed")
            def verify(*args, **options):
                self.assertEqual("enter", events[-1])
                self.assertIs(os.environ, options["environ"])
                self.assertEqual("true", options["environ"]["GITHUB_ACTIONS"])
                self.assertIs(native, options["completed_frozen"])
                self.assertEqual(Path("/approved/parity.json"), options["parity_policy"])
                return report
            stdout = io.StringIO()
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_JOB": "sdk-parity"}), \
                    patch.object(completion, "completed_frozen_options", authority), \
                    patch.object(completion, "require_hosted_sdk_parity", side_effect=verify), \
                    redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                if late:
                    with self.assertRaises(SystemExit):
                        completion.main(argv)
                    self.assertEqual("", stdout.getvalue())
                else:
                    self.assertEqual(0, completion.main(argv))
                    self.assertEqual(canonical_json_bytes(report).decode(), stdout.getvalue())
                self.assertEqual("true", os.environ["GITHUB_ACTIONS"])
        for extra in (["--local"], ["--repository"], ["--parity-archive", "/untrusted/held.zip"],
                      ["--github-output", "/unused"], ["--partial-catalog-destination", "/unused"]):
            with patch.object(completion, "require_hosted_sdk_parity") as verify, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(argv + extra)
            verify.assert_not_called()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            completion.main(argv[:argv.index("--completed-frozen-policy")] + argv[-2:])

    def test_local_sdk_routes_root_to_authenticated_closure_and_original_parity_only(self):
        argv = ["--sdk", "--local", "--repository-root", "/actual/repository",
            "--completed-frozen-policy", "/actual/completed.json",
            "--parity-policy", "/actual/parity.json", "--parity-archive", "/actual/parity.zip"]
        for gradle in (False, True):
            name = "run_local_repository_gradle" if gradle else "require_local_repository_completion"
            with patch.object(completion, name, return_value={"result": "passed"}) as verify, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(0, completion.main(argv + (["--gradle"] if gradle else [])))
                verify.assert_called_once_with(Path("/actual/repository"), Path("/actual/completed.json"),
                    parity_policy=Path("/actual/parity.json"), parity_archive=Path("/actual/parity.zip"))
        for bad in (argv + ["--repository"], argv[:-2], argv[1:], argv + ["--plan", "/unused"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(bad)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            policy = root / "caller.json"
            policy.write_bytes(b"{}\n")
            report = root / "build/reports/sdk/completed-sdk-evidence.json"
            def gradle(command, **options):
                init = Path(command[command.index("--init-script", command.index("--init-script") + 1) + 1]).read_text()
                self.assertIn("root.tasks.named('verifySdk').configure", init)
                self.assertIn("setDependsOn([authenticated])", init)
                self.assertIn("'--sdk', '--local'", init)
                self.assertNotIn("verifyRepository", init)
                self.assertEqual(":verifySdk", command[-1])
                report.parent.mkdir(parents=True)
                report.write_bytes(b'{"result":"passed"}\n')
            with patch.object(completion.subprocess, "run", side_effect=gradle):
                self.assertEqual({"result": "passed"}, completion.run_local_repository_gradle(root, policy,
                    parity_policy=root / "parity.json", parity_archive=root / "parity.zip"))

    def test_runtime_scope_authenticates_all_fifty_originals_without_fetching_sdk_extension(self):
        import reuse_qualification as native
        from products import reuse
        instances = tuple(sorted(item for item in PHASE_INSTANCE_IDS if item.product != "sdk"))
        self.assertEqual(50, len(instances))
        rows = {item: phase(item) for item in instances}
        authorities = [dict(zip(completion.products._IDENTITY_KEYS, (
            item.product, item.component, item.phase, item.target)),
            flagsDigest="sha256:" + "c" * 64, toolchainProfileDigest="sha256:" + "e" * 64,
            outputSchemaVersion=1) for item in instances]
        capability = Mock()
        capability.completed_phases.return_value = instances
        capability._values.return_value = ({}, rows)
        capability.envelope.side_effect = lambda row: {"original": row}
        revision = "d" * 40
        policy = dict(schemaVersion=1, kind="completed-frozen-reuse", consumerCommit=revision,
            verifierPolicySha256="sha256:" + "a" * 64, artifactId=123, artifactSha256="sha256:" + "b" * 64,
            runId=45, runAttempt=1, signerCommit="e" * 40, sourceCommit="e" * 40,
            sdkCompletion={"fixture": "must not be acquired in Runtime scope"})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            pinned = root / "policy.json"
            pinned.write_bytes(canonical_json_bytes(policy))
            with patch.object(native, "validate_completed_reuse_policy"), \
                    patch.object(native, "fetch_completed_frozen", return_value=(capability, {})) as fetch, \
                    patch.object(completion.products, "_git_value", return_value=revision), \
                    patch.object(completion.products, "_authorities", return_value=(authorities, None)), \
                    patch.object(completion.products, "_versions", return_value={}), \
                    patch.object(reuse, "_phase_git_inventories", return_value={item: [] for item in instances}), \
                    patch.object(reuse, "advance_reuse", return_value=(inspected(list(rows.values()))["result"], {})):
                result = completion.require_local_repository_completion(root, pinned,
                    runtime_only=True, environ={"GH_TOKEN": "fixture"})
                self.assertEqual(50, result["phaseCount"])
                self.assertEqual(["contract", "runtime"], [row["product"] for row in result["products"]])
                self.assertEqual(1, len(result["edges"]))
                self.assertNotIn("sdk_completion", fetch.call_args.kwargs)
                capability.completed_phases.return_value = instances[:-1]
                with self.assertRaises(ValueError):
                    completion.require_local_repository_completion(root, pinned,
                        runtime_only=True, environ={"GH_TOKEN": "fixture"})

    def test_standalone_adapter_preserves_settings_contract_gate_and_binds_its_manifest(self):
        argv = ["--runtime", "--local", "--gradle", "--repository-root", "/actual/repository",
            "--completed-frozen-policy", "/actual/completed.json",
            "--runtime-contract-policy", "/actual/contract.json"]
        with patch.object(completion, "run_local_repository_gradle", return_value={"result": "passed"}) as gate, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, completion.main(argv))
            gate.assert_called_once_with(Path("/actual/repository"), Path("/actual/completed.json"),
                                        runtime_contract_policy=Path("/actual/contract.json"))
        for bad in (argv[:-2], argv + ["--sdk"], argv + ["--repository"],
                    argv + ["--runtime-contract-manifest", "/fake/settings-manifest"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(bad)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            policy = root / "inputs.json"
            inputs = dict(schemaVersion=1, contractVersion="0.8.0", runtimeVersion="0.8.0", target="jvm")
            for name in ("contractPayload", "contractMetadataReceipt", "contractAttestation",
                         "contractAttestationSignature", "contractPublicKey"):
                path = root / name
                path.write_bytes(b"{}\n")
                inputs[name] = str(path)
            policy.write_bytes(canonical_json_bytes(inputs))
            report = root / "runtime/build/reports/runtime/completed-runtime-evidence.json"
            def gradle(command, **options):
                init = Path(command[command.index("--init-script", command.index("--init-script") + 1) + 1]).read_text()
                self.assertIn("root.tasks.named('verifyRuntime').configure", init)
                self.assertIn("setDependsOn([authenticated])", init)
                self.assertIn("'--runtime', '--local'", init)
                self.assertIn("get('codexAgent.verifiedContractManifest').absolutePath", init)
                self.assertEqual(str(root / "runtime"), command[command.index("--project-dir") + 1])
                self.assertEqual(":verifyRuntime", command[-1])
                for name, value in inputs.items():
                    if name != "schemaVersion":
                        self.assertIn("-PcodexAgent." + name + "=" + value, command)
                report.parent.mkdir(parents=True)
                report.write_bytes(b'{"result":"passed"}\n')
            with patch.object(completion.subprocess, "run", side_effect=gradle):
                self.assertEqual({"result": "passed"}, completion.run_local_repository_gradle(
                    root, policy, runtime_contract_policy=policy))
            metadata = dict(product="contract", component="contract", phase="metadata", target="common",
                receiptSha256=completion.sha256_bytes(b"{}\n"))
            manifest = root / "runtime/.gradle/verified-contracts/current/contract-manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_bytes(b'{"fixture":"current manifest"}\n')
            digest = "sha256:" + "f" * 64
            with patch.object(completion.products, "validate_phase_receipt",
                    return_value=dict(productVersion="0.8.0", outputs=[dict(bytes=50, sha256=digest)])), \
                    patch.object(completion, "verified_zip_contents", return_value=(
                        [], {"contract-manifest.json": manifest.read_bytes()}, dict(bytes=50, sha256=digest))):
                versions = {"contract": "0.8.0", "runtime-release": "0.8.0"}
                result = completion._bind_runtime_contract(root, {"phases": [metadata]}, policy, manifest, versions)
                self.assertEqual(digest, result["payloadSha256"])
                manifest.write_bytes(b'{"fixture":"tampered manifest"}\n')
                with self.assertRaisesRegex(ValueError, "manifest/payload"):
                    completion._bind_runtime_contract(root, {"phases": [metadata]}, policy, manifest, versions)
                metadata["receiptSha256"] = digest
                with self.assertRaisesRegex(ValueError, "current authenticated"):
                    completion._bind_runtime_contract(root, {"phases": [metadata]}, policy, manifest, versions)

    def test_other_product_misses_and_zero_sdk_selection_do_not_claim_sdk_production(self):
        other = next(identity for identity in PHASE_INSTANCE_IDS if identity.product == "runtime")
        self.assertEqual({"complete": True, "phaseCount": 0, "fullReuse": False}, self.call(inspected([phase(other, "build")])))
        self.assertEqual({"complete": True, "phaseCount": 1, "fullReuse": False}, self.call(inspected([
            phase(other, "waiting"), phase(self.sdk[0])])))
        self.assertEqual({"complete": True, "phaseCount": 0, "fullReuse": True}, self.call(inspected([])))

    def test_exact_caller_tooling_is_forwarded_and_replay_error_cannot_be_overridden(self):
        policy = {"synthetic": "caller-owned policy boundary"}
        apple = {"synthetic": "independent caller-owned Apple policy"}
        before = deepcopy(apple)
        self.call(inspected([]), sdk_validation_tooling=policy, sdk_apple_validation_policy=apple)
        self.assertIs(policy, self.inspect.call_args.kwargs["sdk_validation_tooling"])
        self.assertIs(apple, self.inspect.call_args.kwargs["sdk_apple_validation_policy"])
        self.assertEqual(before, apple)
        self.call(inspected([]), sdk_apple_validation_policy=apple)
        self.inspect.assert_called_once_with(*self.paths, repository_root=self.root,
            environ=self.environment, sdk_apple_validation_policy=apple)
        self.call(inspected([]), sdk_apple_validation_policy=None)
        self.inspect.assert_called_once_with(*self.paths, repository_root=self.root, environ=self.environment)
        with patch.object(completion.products, "inspect_products", side_effect=ValueError("original evidence rejected")):
            with self.assertRaisesRegex(ValueError, "original evidence rejected"):
                completion.require_sdk_completion(*self.paths, sdk_apple_validation_policy=apple)
        self.call(inspected([]), sdk_apple_validation_policy=apple,
                  sdk_original_workflow_sha="d" * 40)
        self.inspect.assert_called_once_with(*self.paths, repository_root=self.root,
            environ=self.environment, sdk_apple_validation_policy=apple,
            sdk_original_workflow_sha="d" * 40)

    def test_metadata_admissions_are_independent_opaque_caller_objects(self):
        admissions = {name: object() for name in (
            "sdk_facade_metadata_admission", "sdk_android_metadata_admission")}
        for selected in ((), tuple(admissions), *((name,) for name in admissions)):
            with self.subTest(selected=selected):
                optional = {name: value if name in selected else None
                            for name, value in admissions.items()}
                self.assertEqual({"complete": True, "phaseCount": 0, "fullReuse": True},
                                 self.call(inspected([]), **optional))
                for name, value in admissions.items():
                    if name in selected:
                        self.assertIs(value, self.inspect.call_args.kwargs[name])
                    else:
                        self.assertNotIn(name, self.inspect.call_args.kwargs)

    def test_completed_capability_is_forwarded_explicitly_and_held_until_replay_finishes(self):
        capability = object()  # Mocked authentication boundary, never evidence.
        self.call(inspected([]), completed_frozen=capability)
        self.assertIs(capability, self.inspect.call_args.kwargs["completed_frozen"])
        events = []
        @contextmanager
        def authority(args):
            self.assertEqual(Path("/caller/completed.json"), args.completed_frozen_policy)
            events.append("enter")
            yield {"completed_frozen": capability}
            events.append("exit")
        def replay(*args, **kwargs):
            self.assertEqual(["enter"], events)
            self.assertIs(capability, kwargs["completed_frozen"])
            return {"complete": True, "phaseCount": 0, "fullReuse": True}
        argv = ["--plan", str(self.paths[0]), "--discovery-root", str(self.paths[1]),
                "--repository-root", str(self.root), "--completed-frozen-policy", "/caller/completed.json"]
        with patch.object(completion, "completed_frozen_options", authority), \
                patch.object(completion, "require_sdk_completion", side_effect=replay), redirect_stdout(io.StringIO()):
            self.assertEqual(0, completion.main(argv))
        self.assertEqual(["enter", "exit"], events)

    def test_capture_completion_uses_one_live_authority_and_full_unchanged_gate(self):
        from products.restore import _VERIFICATION_SESSION
        value = inspected([phase(identity) for identity in sorted(PHASE_INSTANCE_IDS)])
        expected = self.call(value)
        capability = object()
        for state_wave, sdk_wave in ((0, None), (1, None), (0, 8)):
            with self.subTest(state_wave=state_wave, sdk_wave=sdk_wave), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                destination, output = root / "capture", root / "output"
                events = []
                @contextmanager
                def authority(args):
                    self.assertEqual(Path("/policy/native.json"), args.completed_frozen_policy)
                    self.assertIsNotNone(_VERIFICATION_SESSION.get())
                    events.append("enter")
                    yield {"completed_frozen": capability}
                    self.assertIsNotNone(_VERIFICATION_SESSION.get())
                    events.append("exit")
                def capture(*args, **kwargs):
                    self.assertEqual(["enter"], events)
                    self.assertIs(capability, kwargs["completed_frozen"])
                    self.assertTrue(kwargs["allow_earlier_attempt"])
                    self.assertNotIn("requested_scope", kwargs)
                    events.append("capture")
                def inspect(*args, **kwargs):
                    self.assertEqual(["enter", "capture"], events)
                    self.assertIsNotNone(_VERIFICATION_SESSION.get())
                    self.assertIs(capability, kwargs["completed_frozen"])
                    self.assertNotIn("requested_scope", kwargs)
                    original = destination / "original"
                    discovery = original / "product-resume-state"
                    self.assertEqual((original / "product-resume-inputs/plan/impact-plan.json", discovery,
                        original / "runtime-state" if state_wave or sdk_wave is not None else discovery), args)
                    self.assertEqual("d" * 40, kwargs["sdk_original_workflow_sha"])
                    events.append("inspect")
                    return value
                real_output = completion.github_output
                def publish(path, result):
                    self.assertEqual(["enter", "capture", "inspect", "exit"], events)
                    self.assertIsNone(_VERIFICATION_SESSION.get())
                    self.assertEqual(expected, result)
                    events.append("publish")
                    real_output(path, result)
                argv = ["capture", "--plan", str(self.paths[0]), "--destination", str(destination),
                    "--repository-root", str(root), "--github-output", str(output),
                    "--artifact-id", "91", "--artifact-sha256", "sha256:" + "a" * 64,
                    "--trusted-workflow-sha", "d" * 40, "--state-wave", str(state_wave),
                    "--completed-frozen-policy", "/policy/native.json"]
                if sdk_wave is not None:
                    argv += ["--sdk-state-wave", str(sdk_wave)]
                with patch.object(completion, "completed_frozen_options", authority), \
                        patch.object(completion.products, "capture_runtime_resume_upload", side_effect=capture) as captured, \
                        patch.object(completion.products, "inspect_products", side_effect=inspect) as inspected_once, \
                        patch.object(completion, "github_output", side_effect=publish):
                    self.assertEqual(0, completion._capture_main(argv[1:]))
                captured.assert_called_once()
                inspected_once.assert_called_once()
                self.assertEqual(["enter", "capture", "inspect", "exit", "publish"], events)
                self.assertEqual("complete=true\nphaseCount=62\nfullReuse=true\n", output.read_text())

    def test_capture_completion_publishes_nothing_on_capture_gate_or_owner_exit_failure(self):
        from products.restore import verification_session
        for failure in ("capture", "gate", "authority-exit", "session-exit"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve(); output = root / "output"
                @contextmanager
                def authority(args):
                    yield {"completed_frozen": object()}
                    if failure == "authority-exit":
                        raise ValueError("authority lifetime changed")
                @contextmanager
                def session():
                    with verification_session():
                        yield
                    if failure == "session-exit":
                        raise ValueError("session exit failed")
                value = inspected([phase(identity) for identity in self.sdk])
                if failure == "gate":
                    value = inspected([phase(self.sdk[0], "waiting")])
                argv = ["capture", "--plan", str(self.paths[0]), "--destination", str(root / "capture"),
                    "--repository-root", str(root), "--github-output", str(output),
                    "--artifact-id", "91", "--artifact-sha256", "sha256:" + "a" * 64,
                    "--trusted-workflow-sha", "d" * 40]
                with patch.object(completion, "completed_frozen_options", authority), \
                        patch.object(completion, "verification_session", session), \
                        patch.object(completion.products, "capture_runtime_resume_upload",
                            side_effect=ValueError("original capture failed") if failure == "capture" else None), \
                        patch.object(completion.products, "inspect_products", return_value=value) as inspect, \
                        redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    completion._capture_main(argv[1:])
                self.assertFalse(output.exists())
                self.assertEqual(0 if failure == "capture" else 1, inspect.call_count)

    def test_completed_apple_validations_do_not_complete_unresolved_ios_metadata(self):
        validations = sorted(identity for identity in self.sdk
                             if identity.component == "sdk-ios" and identity.phase == "validation")
        self.assertEqual(["ios-arm64", "ios-simulator-arm64"], [identity.target for identity in validations])
        metadata = next(identity for identity in self.sdk
                        if (identity.component, identity.phase, identity.target) == ("sdk-ios", "metadata", "ios"))
        for state in ("build", "waiting"):
            value = inspected([*(phase(identity) for identity in validations), phase(metadata, state)])
            before = deepcopy(value)
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "sdk-ios/metadata/ios: " + state):
                self.call(value, sdk_apple_validation_policy={"synthetic": "caller policy"})
            self.assertEqual(before, value)

    def test_malformed_or_duplicate_inspected_rows_cannot_claim_completion(self):
        row = phase(self.sdk[0])
        for rows in ([row, row], [{**row, "state": "success"}], [{**row, "receiptSha256": None}],
                     [{**row, "phase": "unknown"}], [{**row, "extra": True}],
                     [{key: value for key, value in row.items() if key != "state"}]):
            value = inspected([row])
            value["result"]["phases"] = rows
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.call(value)
        for changes in ({"schemaVersion": True}, {"result": "success"}, {"fullReuse": "true"}):
            value = inspected([])
            value["result"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.call(value)

    def test_cli_canonical_policy_paths_and_output_only_after_success(self):
        with tempfile.TemporaryDirectory(prefix="sdk-completion-cli-") as temporary:
            root = Path(temporary).resolve()
            policy_path, output = root / "policy.json", root / "github-output"
            apple_path = root / "apple-policy.json"
            policy = {"synthetic": "caller policy"}
            apple = {"synthetic": "caller Apple policy"}
            policy_path.write_bytes(canonical_json_bytes(policy))
            apple_path.write_bytes(canonical_json_bytes(apple))
            argv = ["--plan", str(self.paths[0]), "--discovery-root", str(self.paths[1]),
                "--state-root", str(self.paths[2]), "--repository-root", str(self.root),
                "--sdk-validation-tooling", str(policy_path), "--sdk-apple-validation-policy", str(apple_path),
                "--github-output", str(output)]
            with patch.object(completion, "require_sdk_completion", return_value={"complete": True, "phaseCount": 2, "fullReuse": False}) as gate:
                self.assertEqual(0, completion.main(argv))
            gate.assert_called_once_with(*self.paths, repository_root=self.root, environ=os.environ,
                                         sdk_validation_tooling=policy, sdk_apple_validation_policy=apple)
            self.assertEqual("complete=true\nphaseCount=2\nfullReuse=false\n", output.read_text())
            self.assertEqual(canonical_json_bytes(apple), apple_path.read_bytes())
            with patch.object(completion, "require_sdk_completion", return_value={"complete": True, "phaseCount": 2, "fullReuse": False}) as gate:
                self.assertEqual(0, completion.main([*argv, "--sdk-original-workflow-sha", "d" * 40]))
            self.assertEqual("d" * 40, gate.call_args.kwargs["sdk_original_workflow_sha"])
            output.unlink()
            with patch.object(completion, "require_sdk_completion", side_effect=ValueError("unresolved")), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(argv)
            self.assertFalse(output.exists())
            for bad in (argv + ["--phase", "metadata"], argv + ["--command", "arbitrary"],
                        argv + ["--repository", str(self.root)]):
                with patch.object(completion, "require_sdk_completion") as gate, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    completion.main(bad)
                gate.assert_not_called()
            for malformed in (b'{"synthetic": "noncanonical"}', b'{"a":1,"a":2}\n'):
                apple_path.write_bytes(malformed)
                with patch.object(completion, "require_sdk_completion") as gate, redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit):
                    completion.main(argv)
                gate.assert_not_called()
                self.assertFalse(output.exists())

    def test_cli_omitted_policy_preserves_legacy_shape_and_prints_concise_summary(self):
        argv = ["--plan", str(self.paths[0]), "--discovery-root", str(self.paths[1]), "--repository-root", str(self.root)]
        stdout = io.StringIO()
        with patch.object(completion, "require_sdk_completion", return_value={"complete": True, "phaseCount": 0, "fullReuse": True}) as gate, redirect_stdout(stdout):
            self.assertEqual(0, completion.main(argv))
        gate.assert_called_once_with(*self.paths[:2], None, repository_root=self.root, environ=os.environ)
        self.assertEqual('{"complete":true,"fullReuse":true,"phaseCount":0}\n', stdout.getvalue())


    def test_partial_cli_replays_with_explicit_authority_before_catalog_and_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="sdk-partial-cli-") as temporary:
            root = Path(temporary).resolve()
            plan, discovery, state = (root / name for name in ("plan", "discovery", "state"))
            destination, output = root / "catalog", root / "github-output"
            argv = ["--plan", str(plan), "--discovery-root", str(discovery), "--state-root", str(state),
                    "--repository-root", str(root), "--sdk-original-workflow-sha", "a" * 40,
                    "--partial-catalog-destination", str(destination), "--github-output", str(output)]
            capability, verified = object(), object()
            # S93: a fresh reference-only V is replayed only under the caller-pinned P recapture authority.
            import sdk_ios_original_validation as validation
            held = []
            def authority():
                value = validation._PACKAGE_RECAPTURE.get()
                return None if value is None else (value["trustedWorkflowSha"], value["token"])
            def replayed(*unused, **options):
                held.append(("replay", authority()))
                return verified
            def staged(*unused):
                held.append(("stage", authority()))
                return {"phaseCount": 0, "objectBytes": 0}
            with patch.object(completion, "completed_frozen_options", return_value=nullcontext(
                    {"completed_frozen": capability})), \
                    patch.dict(os.environ, {"GITHUB_TOKEN": "caller-token"}), \
                    patch.object(completion.products, "_verified_product_state", side_effect=replayed) as replay, \
                    patch.object(completion, "stage_partial_catalog", side_effect=staged) as stage:
                self.assertEqual(0, completion.main(argv))
                replay.assert_called_once_with(plan, discovery, state, root, os.environ,
                    sdk_validation_tooling=None, sdk_original_workflow_sha="a" * 40, completed_frozen=capability)
                stage.assert_called_once_with(verified, destination)
            self.assertEqual([("replay", ("a" * 40, "caller-token")), ("stage", ("a" * 40, "caller-token"))], held)
            self.assertIsNone(validation._PACKAGE_RECAPTURE.get())
            self.assertEqual("phaseCount=0\nobjectBytes=0\n", output.read_text())
            output.unlink()
            with patch.object(completion.products, "_verified_product_state", side_effect=ValueError("unqualified missing object")), \
                    patch.object(completion, "stage_partial_catalog") as stage, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion.main(argv)
            stage.assert_not_called()
            self.assertFalse(output.exists())


    def test_fixed_node_and_android_share_one_callback_and_replay(self):
        import sdk_android_evidence_capture as contributions
        for android,node in ((False,True),(True,True)):
            state=object()
            def inspect(*args,**kwargs):
                kwargs['_verified_state_consumer'](state)
                return inspected([phase(identity) for identity in self.sdk])
            with self.subTest(android=android,node=node), \
                    patch.object(completion.products,'inspect_products',side_effect=inspect) as replay, \
                    patch.object(contributions,'retained_validation_contributions',return_value={'fixture':'controls'}) as consume:
                result=completion.require_sdk_completion(*self.paths,repository_root=self.root,environ=self.environment,
                    include_android_contribution=android,include_node_js_contribution=node)
            replay.assert_called_once()
            consume.assert_called_once_with(state,self.paths[0],repository_root=self.root,
                environ=self.environment,android=android,node_js=node)
            self.assertEqual({'fixture':'controls'},result.pop('validationContributions'))
            self.assertEqual({'complete':True,'phaseCount':62,'fullReuse':True},result)

    def test_fixed_android_contribution_reuses_exact_single_state_inspection(self):
        import sdk_android_evidence_capture as android
        state = object()
        contribution = {'kind':'fixture qualified Android contribution'}
        value = inspected([phase(identity) for identity in self.sdk])
        def inspect(*args, **kwargs):
            self.assertNotIn('requested_scope', kwargs)
            kwargs['_verified_state_consumer'](state)
            return value
        with patch.object(completion.products,'inspect_products',side_effect=inspect) as replay, \
                patch.object(android,'retained_validation_contributions',return_value=contribution) as consume:
            result=completion.require_sdk_completion(*self.paths,repository_root=self.root,environ=self.environment,
                include_android_contribution=True)
        replay.assert_called_once()
        consume.assert_called_once_with(state,self.paths[0],repository_root=self.root,
            environ=self.environment,android=True,node_js=False)
        self.assertEqual(contribution,result.pop('validationContributions'))
        self.assertEqual({'complete':True,'phaseCount':62,'fullReuse':True},result)
        with patch.object(completion.products,'inspect_products',return_value=value),self.assertRaisesRegex(ValueError,'single verified state'):
            completion.require_sdk_completion(*self.paths,include_android_contribution=True)

    def test_android_contribution_publishes_after_all_exits_and_never_on_late_failure(self):
        import sdk_android_evidence_capture as android
        from products.restore import _VERIFICATION_SESSION,verification_session
        for failure in ('none','callback','gate','authority-exit','session-exit'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve();output=root/'output';contribution=root/'contribution'
                events=[];held={'live':False};state=object()
                @contextmanager
                def authority(args):
                    held['live']=True;events.append('enter')
                    try:yield {'completed_frozen':object()}
                    finally:held['live']=False;events.append('exit')
                    if failure=='authority-exit':raise ValueError('late authority failure')
                @contextmanager
                def session():
                    with verification_session():yield
                    if failure=='session-exit':raise ValueError('late session failure')
                def consume(*args,**kwargs):
                    self.assertTrue(held['live']);self.assertIsNotNone(_VERIFICATION_SESSION.get())
                    self.assertIs(state,args[0]);events.append('consume')
                    if failure=='callback':raise ValueError('failed native contribution')
                    return {'kind':'fixture native contribution'}
                def inspect(*args,**kwargs):
                    kwargs['_verified_state_consumer'](state)
                    return inspected([phase(item,'waiting' if failure=='gate' else 'retained') for item in self.sdk])
                real_publish=completion.publish_regular_tree
                def publish(*args,**kwargs):
                    self.assertFalse(held['live']);self.assertIsNone(_VERIFICATION_SESSION.get())
                    self.assertEqual(['enter','consume','exit'],events)
                    return real_publish(*args,**kwargs)
                argv=['--plan',str(self.paths[0]),'--destination',str(root/'capture'),
                    '--repository-root',str(root),'--github-output',str(output),
                    '--artifact-id','91','--artifact-sha256','sha256:'+'a'*64,
                    '--trusted-workflow-sha','d'*40,'--completed-frozen-policy','/policy/native.json',
                    '--validation-contribution-directory',str(contribution),'--include-android-contribution']
                with patch.object(completion,'completed_frozen_options',authority), \
                        patch.object(completion,'verification_session',session), \
                        patch.object(completion.products,'capture_runtime_resume_upload') as capture, \
                        patch.object(completion.products,'inspect_products',side_effect=inspect) as replay, \
                        patch.object(android,'retained_validation_contributions',side_effect=consume), \
                        patch.object(completion,'publish_regular_tree',side_effect=publish),redirect_stderr(io.StringIO()):
                    if failure=='none':
                        self.assertEqual(0,completion._capture_main(argv))
                        raw=(contribution/'canonical-contributions.json').read_bytes()
                        self.assertIn('validationContributionsSha256='+completion.sha256_bytes(raw),output.read_text())
                    else:
                        with self.assertRaises(SystemExit):completion._capture_main(argv)
                        self.assertFalse(contribution.exists());self.assertFalse(output.exists())
                    capture.assert_called_once();replay.assert_called_once()


    def test_fixed_installed_android_consumer_shares_replay_and_keeps_default_report(self):
        import sdk_android_validation_workflow as android_consumer
        import sdk_android_evidence_capture as android
        state = object()
        for include_contribution in (False, True):
            with self.subTest(contribution=include_contribution):
                def inspect(*args, **kwargs):
                    self.assertNotIn('requested_scope', kwargs)
                    consume = kwargs['_verified_state_consumer']
                    consume(state)
                    with self.assertRaisesRegex(ValueError, 'more than once'):
                        consume(state)
                    return inspected([phase(identity) for identity in self.sdk])
                with patch.object(completion.products, 'inspect_products', side_effect=inspect) as replay, \
                        patch.object(android_consumer, 'run_retained_android_consumer', return_value=None, create=True) as consume, \
                        patch.object(android, 'retained_validation_contributions', return_value={'kind': 'fixture'}) as contribution:
                    result = completion.require_sdk_completion(*self.paths, repository_root=self.root,
                        environ=self.environment, android_installed_consumer=True,
                        include_android_contribution=include_contribution)
                replay.assert_called_once()
                consume.assert_called_once_with(state, plan_path=self.paths[0],
                    repository_root=self.root, environ=self.environment)
                self.assertEqual(int(include_contribution), contribution.call_count)
                if include_contribution:
                    self.assertEqual({'kind': 'fixture'}, result.pop('validationContributions'))
                self.assertEqual({'complete': True, 'phaseCount': 62, 'fullReuse': True}, result)

    def test_installed_android_capture_outputs_follow_all_owners_and_fail_closed(self):
        import sdk_android_validation_workflow as android_consumer
        from products.restore import _VERIFICATION_SESSION, verification_session
        for failure in ('none', 'consumer', 'gate', 'authority-exit', 'session-exit'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve(); output = root / 'github-output'; state = object()
                events = []; live = {'value': False}
                @contextmanager
                def authority(args):
                    live['value'] = True
                    try:
                        yield {'completed_frozen': object()}
                    finally:
                        live['value'] = False; events.append('authority-exit')
                    if failure == 'authority-exit': raise ValueError('late authority failure')
                @contextmanager
                def session():
                    with verification_session(): yield
                    events.append('session-exit')
                    if failure == 'session-exit': raise ValueError('late session failure')
                def consume(actual, **kwargs):
                    self.assertIs(state, actual); self.assertTrue(live['value'])
                    self.assertIsNotNone(_VERIFICATION_SESSION.get()); events.append('consume')
                    if failure == 'consumer': raise ValueError('failed installed consumer')
                def inspect(*args, **kwargs):
                    kwargs['_verified_state_consumer'](state)
                    return inspected([phase(identity, 'waiting' if failure == 'gate' else 'retained') for identity in self.sdk])
                actual_output = completion.github_output
                def emit(*args):
                    self.assertFalse(live['value']); self.assertIsNone(_VERIFICATION_SESSION.get())
                    self.assertEqual(['consume', 'authority-exit', 'session-exit'], events)
                    actual_output(*args)
                argv = ['--plan', str(self.paths[0]), '--destination', str(root / 'capture'),
                    '--repository-root', str(root), '--github-output', str(output),
                    '--artifact-id', '91', '--artifact-sha256', 'sha256:' + 'a'*64,
                    '--trusted-workflow-sha', 'd'*40, '--completed-frozen-policy', '/policy/native.json',
                    '--android-installed-consumer']
                with patch.object(completion, 'completed_frozen_options', authority), \
                        patch.object(completion, 'verification_session', session), \
                        patch.object(completion.products, 'capture_runtime_resume_upload') as capture, \
                        patch.object(completion.products, 'inspect_products', side_effect=inspect) as replay, \
                        patch.object(android_consumer, 'run_retained_android_consumer', side_effect=consume, create=True), \
                        patch.object(completion, 'github_output', side_effect=emit), redirect_stderr(io.StringIO()):
                    if failure == 'none':
                        self.assertEqual(0, completion._capture_main(argv))
                        self.assertEqual({'complete=true', 'phaseCount=62', 'fullReuse=true'}, set(output.read_text().splitlines()))
                    else:
                        with self.assertRaises(SystemExit): completion._capture_main(argv)
                        self.assertFalse(output.exists())
                    capture.assert_called_once(); replay.assert_called_once()


    def test_seven_fixed_installed_consumers_and_contribution_share_one_live_callback(self):
        import sdk_android_validation_workflow as helper
        import sdk_android_evidence_capture as contribution
        state = object()
        for lane in helper._INSTALLED_CONSUMERS:
            with self.subTest(lane=lane):
                controls = {"record": {"lane": lane}, "consumerReport": b"raw report\n", "mavenInventory": b"raw inventory\n"}
                def inspect(*args, **kwargs):
                    callback = kwargs['_verified_state_consumer']
                    callback(state)
                    with self.assertRaisesRegex(ValueError, 'more than once'): callback(state)
                    return inspected([phase(identity) for identity in self.sdk])
                with patch.object(completion.products, 'inspect_products', side_effect=inspect) as replay, \
                        patch.object(helper, 'run_retained_installed_consumer', return_value=controls) as consume, \
                        patch.object(contribution, 'retained_validation_contributions', return_value={'installedConsumers': []}) as contribute:
                    result = completion.require_sdk_completion(*self.paths, repository_root=self.root,
                        environ=self.environment, installed_consumer=lane, include_installed_consumers=True)
                replay.assert_called_once()
                consume.assert_called_once_with(state, lane=lane, plan_path=self.paths[0],
                    repository_root=self.root, environ=self.environment)
                contribute.assert_called_once_with(state, self.paths[0], repository_root=self.root,
                    environ=self.environment, android=False, node_js=False, installed_consumers=True)
                self.assertIs(controls, result.pop('installedConsumer'))
                self.assertEqual({'installedConsumers': []}, result.pop('validationContributions'))
                self.assertEqual({'complete': True, 'phaseCount': 62, 'fullReuse': True}, result)
        for bad in ('unrelated', 'consumer-ios-device;build', True, []):
            with patch.object(completion.products, 'inspect_products') as replay, self.assertRaises(ValueError):
                completion.require_sdk_completion(*self.paths, installed_consumer=bad)
            replay.assert_not_called()

    def test_installed_control_only_capture_publishes_three_raw_files_after_all_exits(self):
        import sdk_android_validation_workflow as helper
        from products.restore import _VERIFICATION_SESSION, verification_session
        for failure in ('none', 'consumer', 'gate', 'authority-exit', 'session-exit'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve(); output = root / 'github-output'; destination = root / 'controls'
                state = object(); events = []; live = {'value': False}
                controls = {'record': {'schemaVersion': 1, 'lane': 'consumer-node-js'},
                            'consumerReport': b'{"preserved": "report bytes"}\n',
                            'mavenInventory': b'{ "preserved": "inventory bytes" }\n'}
                @contextmanager
                def authority(args):
                    live['value'] = True
                    try: yield {'completed_frozen': object()}
                    finally:
                        live['value'] = False; events.append('authority-exit')
                    if failure == 'authority-exit': raise ValueError('late authority failure')
                @contextmanager
                def session():
                    with verification_session(): yield
                    events.append('session-exit')
                    if failure == 'session-exit': raise ValueError('late session failure')
                def consume(actual, **kwargs):
                    self.assertIs(state, actual); self.assertTrue(live['value'])
                    self.assertIsNotNone(_VERIFICATION_SESSION.get()); events.append('consume')
                    self.assertFalse(destination.exists())
                    if failure == 'consumer': raise ValueError('consumer failed')
                    return controls
                def inspect(*args, **kwargs):
                    kwargs['_verified_state_consumer'](state)
                    return inspected([phase(identity, 'waiting' if failure == 'gate' else 'retained') for identity in self.sdk])
                real_publish = completion.publish_regular_tree
                def publish(source, target):
                    self.assertFalse(live['value']); self.assertIsNone(_VERIFICATION_SESSION.get())
                    self.assertEqual(['consume', 'authority-exit', 'session-exit'], events)
                    self.assertEqual({'installed-consumer.json', 'kmp-consumer-node-js.json', 'maven-inventory-node-js.json'},
                                     {file.name for file in source.iterdir()})
                    real_publish(source, target)
                argv = ['--plan', str(self.paths[0]), '--destination', str(root / 'capture'),
                    '--repository-root', str(root), '--github-output', str(output),
                    '--artifact-id', '91', '--artifact-sha256', 'sha256:' + 'a'*64,
                    '--trusted-workflow-sha', 'd'*40, '--completed-frozen-policy', '/policy/native.json',
                    '--installed-consumer', 'consumer-node-js', '--installed-consumer-output', str(destination)]
                with patch.object(completion, 'completed_frozen_options', authority), \
                        patch.object(completion, 'verification_session', session), \
                        patch.object(completion.products, 'capture_runtime_resume_upload') as capture, \
                        patch.object(completion.products, 'inspect_products', side_effect=inspect) as replay, \
                        patch.object(helper, 'run_retained_installed_consumer', side_effect=consume), \
                        patch.object(completion, 'publish_regular_tree', side_effect=publish), redirect_stderr(io.StringIO()):
                    if failure == 'none':
                        self.assertEqual(0, completion._capture_main(argv))
                        self.assertEqual(controls['consumerReport'], (destination/'kmp-consumer-node-js.json').read_bytes())
                        self.assertEqual(controls['mavenInventory'], (destination/'maven-inventory-node-js.json').read_bytes())
                        self.assertIn('installedConsumerSha256=sha256:', output.read_text())
                    else:
                        with self.assertRaises(SystemExit): completion._capture_main(argv)
                        self.assertFalse(output.exists()); self.assertFalse(destination.exists())
                    capture.assert_called_once(); replay.assert_called_once()

    def test_installed_capture_requires_fixed_selector_native_policy_fresh_separate_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            base = ['--plan', str(root/'plan'), '--destination', str(root/'capture'),
                '--repository-root', str(root), '--github-output', str(root/'github-output'),
                '--artifact-id', '91', '--artifact-sha256', 'sha256:'+'a'*64, '--trusted-workflow-sha', 'd'*40]
            cases = [
                ['--installed-consumer', 'consumer-node-js'],
                ['--installed-consumer-output', str(root/'controls')],
                ['--installed-consumer', 'consumer-node-js', '--installed-consumer-output', str(root/'controls')],
                ['--installed-consumer', 'arbitrary-command', '--installed-consumer-output', str(root/'controls')],
                ['--installed-consumer', 'consumer-node-js', '--installed-consumer-output', str(root/'capture/sub'),
                 '--completed-frozen-policy', '/policy/native.json'],
                ['--installed-consumer', 'consumer-android', '--installed-consumer-output', str(root/'controls'),
                 '--completed-frozen-policy', '/policy/native.json', '--android-installed-consumer'],
                ['--include-installed-consumers', '--completed-frozen-policy', '/policy/native.json'],
            ]
            for flags in cases:
                with self.subTest(flags=flags), patch.object(completion.products, 'capture_runtime_resume_upload') as capture, \
                        patch.object(completion, 'completed_frozen_options') as authority, redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit):
                    completion._capture_main(base + flags)
                capture.assert_not_called(); authority.assert_not_called()
            destination = root/'controls';destination.mkdir()
            (destination/'existing').write_bytes(b'preserve')
            with patch.object(completion.products, 'capture_runtime_resume_upload') as capture, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion._capture_main(base + ['--installed-consumer', 'consumer-common', '--installed-consumer-output',
                    str(destination), '--completed-frozen-policy', '/policy/native.json'])
            capture.assert_not_called();self.assertEqual(b'preserve', (destination/'existing').read_bytes())


    def test_installed_capture_enforces_combined_upload_bound_with_zip_allowance(self):
        import sdk_android_evidence_capture as shared
        from products.inventory import canonical_json_bytes
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for extra in (0, 1):
                with self.subTest(bytesBeyondLimit=extra):
                    output = root / f"output-{extra}"
                    destination = root / f"controls-{extra}"
                    record = {"schemaVersion": 1, "lane": "consumer-common"}
                    record_raw = canonical_json_bytes(record)
                    report = b"report-bytes"
                    inventory = b"i" * (shared._CONTRIBUTION_LIMIT - 4096 - len(record_raw) - len(report) + extra)
                    result = {"complete": True, "phaseCount": 62, "fullReuse": True,
                        "installedConsumer": {"record": record, "consumerReport": report, "mavenInventory": inventory}}
                    argv = ['--plan', str(root/'plan'), '--destination', str(root/'capture'),
                        '--repository-root', str(root), '--github-output', str(output), '--artifact-id', '91',
                        '--artifact-sha256', 'sha256:'+'a'*64, '--trusted-workflow-sha', 'd'*40,
                        '--completed-frozen-policy', '/policy/native.json', '--installed-consumer', 'consumer-common',
                        '--installed-consumer-output', str(destination)]
                    with patch.object(completion, 'completed_frozen_options', return_value=nullcontext({'completed_frozen': object()})), \
                            patch.object(completion.products, 'capture_runtime_resume_upload'), \
                            patch.object(completion, 'require_sdk_completion', return_value=result), redirect_stderr(io.StringIO()):
                        if extra:
                            with self.assertRaises(SystemExit): completion._capture_main(argv)
                            self.assertFalse(destination.exists()); self.assertFalse(output.exists())
                        else:
                            self.assertEqual(0, completion._capture_main(argv))
                            self.assertEqual(shared._CONTRIBUTION_LIMIT - 4096,
                                sum(path.stat().st_size for path in destination.iterdir()))
                            self.assertTrue(output.exists())


class CurrentHeadAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="current-head-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.plan_path, self.destination = self.root / "impact-plan.json", self.root / "accepted"
        self.plan = dict(repository="codex-agent-labs/codex-agent", event="pull_request", pullRequest=31,
            validationCommit="a" * 40, validationTree="b" * 40, mergeReady=True,
            remoteBuildAuthorized=True, remoteBuildAuthorizationReason="pull-request-final")
        self.plan_raw = (json.dumps(self.plan, indent=2) + "\n").encode()
        self.plan_path.write_bytes(self.plan_raw)
        self.environment = dict(completion._ACCEPTANCE_FLAGS, GITHUB_ACTIONS="true", GITHUB_JOB="merge-gate",
            GITHUB_TOKEN="fixture-only", GITHUB_REPOSITORY=self.plan["repository"], GITHUB_EVENT_NAME="pull_request",
            GITHUB_SHA=self.plan["validationCommit"], GITHUB_RUN_ID="21", GITHUB_RUN_ATTEMPT="2")
        self.producer = completion.products._consumer(self.plan, self.environment)["producer"]
        self.report = completion._repository_report(inspected([phase(item) for item in sorted(PHASE_INSTANCE_IDS)])["result"])
        self.report.update(verificationContext={"kind": "hosted-original-parity-reuse", "producer": self.producer},
            sdkParity=dict(result="passed", reportSha256="sha256:" + "d" * 64,
                phaseCount=112, languageCount=11, satisfied=6104, excluded=12, scenarioCount=14,
                producer=dict(self.producer, commit="e" * 40, tree="f" * 40, runId=12, runAttempt=1),
                jobId=13, artifactId=14, artifactSha256="sha256:" + "1" * 64,
                policySha256="sha256:" + "2" * 64, verifierInputsSha256="sha256:" + "3" * 64))
        names = ("product-validation / sdk-parity / sdk-parity", "product-validation / workflow-lint",
                 "product-validation / product-resume", "product-validation / sdk-completion-full-reuse")
        self.jobs = [dict(id=100 + i, name=name, run_id=21, head_sha="9" * 40,
            status="completed", conclusion="success", started_at="2026-11-01T10:00:00Z",
            completed_at="2026-11-01T10:05:00Z") for i, name in enumerate(names)]
        self.observation = dict(run={"id": 21, "head_sha": "9" * 40, "status": "in_progress"}, jobs=self.jobs)
        self.report_raw = canonical_json_bytes(self.report)
        self.set_archive({"hosted-parity-report.json": self.report_raw})

    def set_archive(self, members):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, raw in members.items():
                archive.writestr(name, raw)
        self.archive_raw = stream.getvalue()
        self.artifact = dict(id=22, name="codex-agent-hosted-parity-report-" + self.producer["tree"],
            digest=completion.sha256_bytes(self.archive_raw), size_in_bytes=len(self.archive_raw), expired=False,
            archive_download_url="https://api.github.com/repos/codex-agent-labs/codex-agent/actions/artifacts/22/zip",
            workflow_run={"id": 21, "head_sha": "9" * 40}, created_at="2026-11-01T10:03:00Z")
        self.options = dict(report_sha256=completion.sha256_bytes(self.report_raw), report_artifact_id=22,
            report_artifact_sha256=self.artifact["digest"], trusted_workflow_sha="4" * 40,
            repository_root=self.root, destination=self.destination, environ=self.environment)

    @contextmanager
    def authenticated(self):
        def download(artifact, producer, run, token, *, destination, limit, artifact_sha256, size):
            self.assertIs(self.artifact, artifact)
            self.assertEqual(self.producer, producer)
            self.assertEqual("fixture-only", token)
            self.assertEqual(1024 * 1024, limit)
            self.assertEqual(self.options["report_artifact_sha256"], artifact_sha256)
            self.assertEqual(self.artifact["size_in_bytes"], size)
            destination.write_bytes(self.archive_raw)
            return artifact, destination
        with patch.object(completion.products, "_validate_plan", return_value=self.plan) as plan, \
                patch.object(completion.products, "_git_value",
                    side_effect=lambda root, command, revision: self.producer["tree" if "tree" in revision else "commit"]), \
                patch.object(completion.products, "_observe_ci_producer_jobs", return_value=[self.observation]) as observe, \
                patch.object(completion.products, "api_json", return_value=self.artifact) as api, \
                patch.object(completion.products, "_reuse_contract_ci_upload", side_effect=download) as transfer, \
                patch.object(completion.products, "inspect_products", side_effect=AssertionError("No native/body replay")), \
                patch.object(completion, "completed_frozen_options", side_effect=AssertionError("No requalification")), \
                patch.object(completion, "_completed_parity", side_effect=AssertionError("No parity replay")):
            yield plan, observe, api, transfer

    def call(self):
        return completion.write_current_head_acceptance(self.plan_path, **self.options)

    def test_exact_report_and_plan_survive_single_acquisition_and_owner_exits(self):
        events = []
        @contextmanager
        def owner():
            events.append("enter")
            yield
            events.append("exit")
        original_publish = completion.publish_regular_tree
        def publish(*args, **kwargs):
            self.assertEqual(["enter", "exit"], events)
            original_publish(*args, **kwargs)
        with self.authenticated() as (plan, observe, api, transfer), \
                patch.object(completion, "verification_session", owner), \
                patch.object(completion, "publish_regular_tree", side_effect=publish):
            result = self.call()
            plan.assert_called_once_with(self.plan_path, self.root)
            observe.assert_called_once()
            self.assertEqual(set(self.jobs[i]["name"] for i in range(4)),
                             set(observe.call_args.kwargs["jobs_by_phase"].values()))
            self.assertEqual({key: self.producer for key in ("parity", "controls", "resume", "completion")},
                             observe.call_args.args[0])
            for role, value in observe.call_args.kwargs["trusted_workflows_by_phase"].items():
                self.assertEqual({"sha": "4" * 40, "path": ".github/workflows/" + (
                    "sdk-binding-parity.yml" if role == "parity" else "product-validation.yml")}, value)
            api.assert_called_once()
            transfer.assert_called_once()
        self.assertEqual({"impact-plan.json", "hosted-parity-report.json", "current-head-acceptance.json"},
                         {path.name for path in self.destination.iterdir()})
        self.assertEqual(self.plan_raw, (self.destination / "impact-plan.json").read_bytes())
        self.assertEqual(self.report_raw, (self.destination / "hosted-parity-report.json").read_bytes())
        self.assertEqual("current-head-product-acceptance", result["kind"])
        self.assertEqual(self.producer, result["producer"])
        self.assertEqual({"parity": 100, "controls": 101, "resume": 102, "completion": 103}, result["jobs"])
        self.assertNotIn("lanes", result)
        self.assertEqual(canonical_json_bytes(result), (self.destination / "current-head-acceptance.json").read_bytes())

    def test_gate_flags_and_current_environment_fail_before_acceptance(self):
        original = dict(self.environment)
        for field in (*completion._ACCEPTANCE_FLAGS, "GITHUB_ACTIONS", "GITHUB_JOB", "GITHUB_TOKEN",
                      "GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
            self.environment.update(original)
            self.environment[field] = "" if field == "GITHUB_TOKEN" else "wrong"
            with self.subTest(field=field), self.authenticated() as (_, observe, _, transfer), self.assertRaises(ValueError):
                self.call()
            self.assertFalse(self.destination.exists())
            observe.assert_not_called()
            transfer.assert_not_called()
        self.environment.update(original)

    def test_structural_reader_rejects_incomplete_or_inconsistent_reports(self):
        mutations = [lambda r: r.update(phaseCount=111), lambda r: r.update(schemaVersion=True),
            lambda r: r["originalPhases"].pop(),
            lambda r: r["originalPhases"].__setitem__(1, deepcopy(r["originalPhases"][0])),
            lambda r: r["originalPhases"][0].update(state="waiting"),
            lambda r: r["products"][0].update(receiptSha256="sha256:" + "0" * 64),
            lambda r: r["edges"].pop(), lambda r: r["edges"][0].update(producerReceiptSha256="sha256:" + "0" * 64),
            lambda r: r["verificationContext"].update(kind="local"),
            lambda r: r["verificationContext"]["producer"].update(runId=20),
            lambda r: r["sdkParity"].update(result="failed"),
            lambda r: r["sdkParity"].update(satisfied=6103),
            lambda r: r["sdkParity"].update(artifactId=True),
            lambda r: r["sdkParity"].update(policySha256="unpinned"),
            lambda r: r["sdkParity"]["producer"].update(event="merge_group", pullRequest=None),
            lambda r: r.update(unexpected=True)]
        for index, mutate in enumerate(mutations):
            report = deepcopy(self.report)
            mutate(report)
            with self.subTest(index=index), self.assertRaises(ValueError):
                completion.validate_current_head_report(report, self.producer)

    def test_official_upload_identity_window_and_transport_fail_closed(self):
        original = deepcopy(self.artifact)
        for field, value in (("id", 23), ("name", "unrelated"), ("expired", True),
                ("digest", "sha256:" + "0" * 64), ("workflow_run", {"id": 20, "head_sha": "9" * 40}),
                ("created_at", "2026-11-01T11:00:00Z"), ("size_in_bytes", 1024 * 1024 + 1)):
            self.artifact.clear()
            self.artifact.update(deepcopy(original), **{field: value})
            with self.subTest(field=field), self.authenticated() as (_, _, _, transfer), self.assertRaises(ValueError):
                self.call()
            transfer.assert_not_called()
            self.assertFalse(self.destination.exists())
        self.artifact.clear()
        self.artifact.update(original)
        self.archive_raw += b"corruption"
        with self.authenticated(), self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.destination.exists())

    def test_exact_archive_member_and_report_semantics_required(self):
        cases = [{"other.json": self.report_raw},
            {"hosted-parity-report.json": self.report_raw, "extra": b"extra"},
            {"hosted-parity-report.json": self.report_raw.replace(b'"phaseCount":112', b'"phaseCount":111')},
            {"hosted-parity-report.json": b" " + self.report_raw}]
        for members in cases:
            self.set_archive(members)
            with self.subTest(members=list(members)), self.authenticated(), self.assertRaises(ValueError):
                self.call()
            self.assertFalse(self.destination.exists())
        malformed = deepcopy(self.report)
        malformed["edges"].pop()
        self.report_raw = canonical_json_bytes(malformed)
        self.set_archive({"hosted-parity-report.json": self.report_raw})
        with self.authenticated(), self.assertRaises(ValueError):
            self.call()
        self.assertFalse(self.destination.exists())

    def test_authentication_late_scope_and_input_failure_publish_nothing(self):
        for failure in ("official", "scope-exit", "plan-replaced", "source-changed", "environment-changed"):
            self.plan_path.write_bytes(self.plan_raw)
            @contextmanager
            def owner():
                yield
                if failure == "scope-exit":
                    raise ValueError("late verification failure")
                if failure == "plan-replaced":
                    self.plan_path.unlink()
                    self.plan_path.write_bytes(self.plan_raw)
                if failure == "environment-changed":
                    self.environment["GITHUB_RUN_ATTEMPT"] = "3"
            with self.subTest(failure=failure), self.authenticated() as (_, observe, _, _), \
                    patch.object(completion, "verification_session", owner):
                if failure == "official":
                    observe.side_effect = ValueError("unsuccessful original job")
                if failure == "source-changed":
                    completion.products._git_value.side_effect = lambda *args: "0" * 40
                with self.assertRaises(ValueError):
                    self.call()
                self.assertFalse(self.destination.exists())

    def test_plan_and_destination_safety_precede_network(self):
        original = self.plan_path.with_name("original.json")
        self.plan_path.rename(original)
        self.plan_path.symlink_to(original)
        with self.authenticated() as (_, observe, _, _), self.assertRaises(ValueError):
            self.call()
        observe.assert_not_called()
        self.plan_path.unlink()
        original.rename(self.plan_path)
        self.destination.mkdir()
        with self.authenticated() as (_, observe, _, _), self.assertRaises(ValueError):
            self.call()
        observe.assert_not_called()

    def test_acceptance_cli_contract_and_failure_output(self):
        argv = ["--plan", str(self.plan_path), "--report-sha256", self.options["report_sha256"],
            "--report-artifact-id", "22", "--report-artifact-sha256", self.options["report_artifact_sha256"],
            "--trusted-workflow-sha", "4" * 40, "--repository-root", str(self.root),
            "--destination", str(self.destination)]
        with patch.dict(os.environ, self.environment, clear=True), self.authenticated(), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, completion._acceptance_main(argv))
        self.assertEqual("current-head-product-acceptance", json.loads(output.getvalue())["kind"])
        for extra in (["--local"], ["--completed-frozen-policy", "/unused"], ["--report-directory", "/unused"]):
            with patch.object(completion, "write_current_head_acceptance") as writer, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                completion._acceptance_main(argv + extra)
            writer.assert_not_called()
        with patch.object(completion, "write_current_head_acceptance", side_effect=ValueError("bad original")), \
                redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            completion._acceptance_main(argv)
        self.assertEqual("", output.getvalue())


if __name__ == "__main__":
    unittest.main()
