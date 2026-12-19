"""Offline orchestration checks; existing capture and selector suites own admission."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ci import sdk_facade_original_inputs as inputs
from products.inventory import canonical_json_bytes, load_canonical_json_bytes, sha256_bytes, sha256_file
from products.registry import SDK_FACADE_TARGETS


class OriginalFacadeInputsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="core-inputs-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "repository"
        self.root.mkdir()
        self.plan = self.root / "plan.json"
        self.plan.write_bytes(b"current plan\n")
        self.producer = {"repository": "codex-agent-labs/codex-agent", "workflowPath": ".github/workflows/ci.yml",
            "event": "pull_request", "pullRequest": 31, "runId": 40000000000, "runAttempt": 1,
            "commit": "a" * 40, "tree": "b" * 40}
        self.paths = {}
        for target in ("common", *SDK_FACADE_TARGETS):
            path = self.root / f"{target}-original-receipt.json"
            path.write_bytes(canonical_json_bytes({"product": "sdk", "component": "sdk-core",
                "phase": "metadata" if target == "common" else "validation", "target": target,
                "buildKey": "sha256:" + "2" * 64, "producer": self.producer, "original": True}))
            self.paths[target] = path
        self.expected = {target: sha256_bytes(path.read_bytes()) for target, path in self.paths.items()}
        self.policy = {"validations": {target: {
            "validationReceipt": str(self.paths[target]),
            "facadeRequest": str(self.root / f"{target}-request.json"),
            **({"nativeCompilerArchive": str(self.root / f"{target}-compiler.zip")}
               if target in ("linux-arm64", "windows-x64") else {}),
        } for target in SDK_FACADE_TARGETS}}
        self.events = []

    def call(self, **changes):
        arguments = dict(catalog=object(), catalog_source="same-pr",
            metadata_receipt_path=self.paths["common"],
            expected_receipt_sha256=self.expected, replay_policy=self.policy,
            trusted_workflow_sha="c" * 40, repository_root=self.root,
            token="synthetic-token")
        arguments.update(changes)
        return inputs.held_original_facade_metadata_policy(self.plan, **arguments)

    def locator(self, path, *, expected_receipt_sha256, trusted_workflow_sha, token):
        target = next(target for target, value in self.paths.items() if value == path)
        self.assertEqual(self.expected[target], expected_receipt_sha256)
        self.assertEqual("c" * 40, trusted_workflow_sha)
        self.assertEqual("synthetic-token", token)
        self.events.append(("locate", target))
        return {"artifact_id": 700 + len(self.events), "artifact_sha256": sha256_bytes(target.encode())}

    def capture(self, plan, destination, **arguments):
        target = destination.name
        self.assertEqual(self.plan, plan)
        self.assertEqual(self.paths[target], arguments[
            "metadata_receipt_path" if target == "common" else "validation_receipt_path"])
        self.assertEqual(self.root, arguments["repository_root"])
        self.assertEqual("synthetic-token", arguments["token"])
        self.assertFalse(destination.exists())
        destination.mkdir()
        (destination / "original-upload.bin").write_bytes(target.encode())
        self.events.append(("capture", target))

    def select(self, plan, destination, **arguments):
        self.assertEqual(self.plan, plan)
        self.assertEqual(self.paths["common"], arguments["metadata_receipt_path"])
        evidence = arguments["evidence_root"]
        self.assertNotIn(self.root, evidence.parents)
        self.assertEqual({"common", *SDK_FACADE_TARGETS}, {path.name for path in evidence.iterdir()})
        policy = arguments["policy"]
        self.assertEqual(set(SDK_FACADE_TARGETS), set(policy["validations"]))
        for target in SDK_FACADE_TARGETS:
            self.assertEqual(str(evidence / target), policy["validations"][target]["captureRoot"])
            self.assertEqual(self.policy["validations"][target]["nativeCompilerArchive"]
                if "nativeCompilerArchive" in self.policy["validations"][target] else None,
                policy["validations"][target].get("nativeCompilerArchive"))
        self.assertEqual(sorted(self.expected.values()),
            [row["receiptSha256"] for row in arguments["records"]])
        self.events.append(("select", "common"))
        destination.write_bytes(canonical_json_bytes({"allEleven": True}))

    def mocks(self):
        return (patch.object(inputs, "locate_original_facade_upload", side_effect=self.locator),
            patch.object(inputs, "capture_sdk_facade_validation_upload", side_effect=self.capture),
            patch.object(inputs, "capture_sdk_facade_metadata_upload", side_effect=self.capture),
            patch.object(inputs, "write_selected_facade_metadata_policy", side_effect=self.select))

    def test_all_originals_are_officially_located_and_captured_before_strict_selection(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            for mock in self.mocks(): stack.enter_context(mock)
            with self.call() as descriptor:
                self.assertEqual({"allEleven": True}, load_canonical_json_bytes(descriptor.read_bytes()))
                self.assertTrue(descriptor.exists())
        self.assertEqual(25, len(self.events))
        self.assertEqual([( "locate", target) for target in (*SDK_FACADE_TARGETS, "common")],
            self.events[::2][:-1])
        self.assertEqual(("select", "common"), self.events[-1])
        self.assertFalse(descriptor.exists())
        self.assertFalse(any("captureRoot" in value for value in self.policy["validations"].values()))

    def test_missing_or_wrong_independent_receipt_selection_never_observes_official_api(self):
        with patch.object(inputs, "locate_original_facade_upload") as locate:
            with self.assertRaises(ValueError):
                with self.call(expected_receipt_sha256={key: value for key, value in self.expected.items()
                    if key != "jvm"}): pass
            locate.assert_not_called()
            with self.assertRaisesRegex(ValueError, "independent selection"):
                with self.call(expected_receipt_sha256={**self.expected, "jvm": "sha256:" + "0" * 64}): pass
            locate.assert_not_called()

    def test_mutation_after_location_fails_before_any_capture_or_selector(self):
        original = self.paths["jvm"].read_bytes()
        def mutate(path, **arguments):
            result = self.locator(path, **arguments)
            if path == self.paths["jvm"]:
                path.write_bytes(b"changed\n")
            return result
        try:
            with patch.object(inputs, "locate_original_facade_upload", side_effect=mutate), \
                    patch.object(inputs, "capture_sdk_facade_validation_upload", side_effect=self.capture), \
                    patch.object(inputs, "write_selected_facade_metadata_policy") as select, \
                    self.assertRaisesRegex(ValueError, "changed"):
                with self.call(): pass
            select.assert_not_called()
        finally:
            self.paths["jvm"].write_bytes(original)

    def fresh_call(self, *, capture_only=False, **changes):
        policy = {**self.policy, "plan": str(self.plan), "toolingEvidence": str(self.root),
            "toolingPublicKey": str(self.plan), "javaExecutable": str(self.plan),
            "toolingKeyring": None, "toolingKeysDirectory": None,
            "toolingTrustDomain": "development", "contractDigest": "sha256:" + "1" * 64,
            "componentDigests": {}}
        arguments = dict(expected_build_key="sha256:" + "2" * 64, replay_policy=policy,
            trusted_workflow_sha="c" * 40, repository_root=self.root, environ={}, token="synthetic-token")
        arguments.update(changes)
        selected = (inputs.held_captured_facade_metadata_policy if capture_only
                    else inputs.held_fresh_facade_metadata_policy)
        return selected(self.plan, self.root / "discovery",
            self.root / "discovery", **arguments)

    def fresh_mocks(self):
        discovery = self.root / "discovery"
        discovery.mkdir()
        (discovery / "state.json").write_bytes(b"fixed state")
        ready = {"buildKey": "sha256:" + "2" * 64}
        elected = SimpleNamespace(prior_ready_plans={inputs._FRESH_INSTANCE: ready},
                                  plan={"validationCommit": "a" * 40}, producer=self.producer)
        def materialize(_plan, _discovery, _state, _instance, destination, **_kwargs):
            self.assertEqual(17, len(_kwargs["materialized_scope"]))
            self.assertFalse(any(item.product == "runtime" for item in _kwargs["materialized_scope"]))
            self.assertEqual(set(SDK_FACADE_TARGETS), {item.target for item in _kwargs["materialized_scope"]
                if item.product == "sdk" and item.phase == "validation"})
            destination.mkdir()
            package = destination / "sdk-sdk-core-package-common"
            package.mkdir()
            (package / "phase-receipt.json").write_bytes(b"package\n")
            stage = package / "stage"
            stage.mkdir()
            (stage / "payload").write_bytes(b"package-stage")
            for target in SDK_FACADE_TARGETS:
                selected = destination / f"sdk-sdk-core-validation-{target}"
                selected.mkdir()
                (selected / "phase-receipt.json").write_bytes(self.paths[target].read_bytes())
                stage = selected / "stage"
                stage.mkdir()
                (stage / "payload").write_bytes(target.encode())
            return ready
        def arguments(policy):
            self.assertEqual(set(SDK_FACADE_TARGETS), set(policy["validations"]))
            self.assertNotIn("originalContext", policy)
            self.assertTrue(all("captureRoot" in row for row in policy["validations"].values()))
            return {"validations": policy["validations"], "contract_digest": policy["contractDigest"],
                "component_digests": {}, "tooling_evidence": self.root,
                "tooling_public_key": self.plan, "java_executable": self.plan,
                "required_trust_domain": "development", "tooling_keyring": None,
                "tooling_keys_directory": None}
        @contextmanager
        def verified(**_kwargs):
            base = next(self.root.glob("fresh-core-predecessors-*/inputs"))
            result = {"package": {"receiptBytes": b"package\n",
                "stage": base / "sdk-sdk-core-package-common/stage"}, "validations": {}}
            for target in SDK_FACADE_TARGETS:
                selected = base / f"sdk-sdk-core-validation-{target}"
                result["validations"][target] = {"receiptBytes": self.paths[target].read_bytes(),
                    "stage": selected / "stage"}
            yield result
        return (patch.object(inputs, "_fresh_policy_sources", return_value=(
            {path: sha256_file(path) for path in self.paths.values()}, {})),
            patch.object(inputs.product_reuse, "_verified_product_state", return_value=elected),
            patch.object(inputs.product_reuse, "materialize_product_predecessors", side_effect=materialize),
            patch.object(inputs, "validate_phase_receipt", side_effect=lambda value: {
                "product": "sdk", "component": "sdk-core", "phase": "validation", "target": value["target"]}),
            patch.object(inputs, "locate_original_facade_upload", side_effect=self.locator),
            patch.object(inputs, "capture_sdk_facade_validation_upload", side_effect=self.capture),
            patch.object(inputs, "fresh_metadata_arguments", side_effect=arguments),
            patch.object(inputs, "verified_facade_metadata_inputs", side_effect=verified))

    def test_relay_binds_original_execution_to_current_matrix_job_and_child(self):
        import sdk_apple_upload_locator as relay
        consumer = dict(self.producer, runAttempt=3)
        sha = "d" * 40

        def observe(producers, *, jobs_by_phase, trusted_workflows_by_phase, build_keys_by_phase, token):
            phase, = producers
            n = producers[phase]["runAttempt"]
            seen.append((n, jobs_by_phase[phase], trusted_workflows_by_phase[phase], build_keys_by_phase[phase]))
            run = dict(id=consumer["runId"], head_sha=consumer["commit"], run_attempt=n,
                       run_started_at=f"2026-12-17T0{n}:00:00Z")
            job = dict(id=100+n, run_id=run["id"], head_sha=run["head_sha"], run_attempt=n,
                       name=f"{jobs_by_phase[phase]} ({build_keys_by_phase[phase]}, ...",
                       status="completed", conclusion="success", started_at="2026-12-17T01:01:00Z",
                       completed_at="2026-12-17T01:10:00Z")
            if n == 3:
                job.update(change)
            return [dict(run=run, jobs=[job])]

        cases = [("core", "validation", target) for target in SDK_FACADE_TARGETS]
        cases.extend([("core", "metadata", "common"), ("android", "validation", "android"),
                      ("android", "metadata", "android")])
        with patch.object(relay.products, "_observe_ci_producer_jobs", side_effect=observe):
            for kind, phase, target in cases:
                seen, change = [], {}
                receipt = dict(load_canonical_json_bytes(self.paths["common"].read_bytes()),
                               component="sdk-"+kind, phase=phase, target=target)
                stem = f"sdk-{kind}-{phase}"
                child = f"sdk-{kind}-validation" if phase == "validation" else stem + "-validation"
                job = f"product-validation / {stem}-{'wave' if kind == 'core' else 'result'} / {stem}-{target}"
                with self.subTest(job=job):
                    self.assertTrue(inputs._same_campaign_original(receipt, consumer, sha, "token"))
                    self.assertEqual([(n, job, {"path": f".github/workflows/{child}.yml", "sha": sha},
                                       receipt["buildKey"]) for n in (3, 2, 1)], seen)
            for change in (dict(conclusion="failure"), dict(started_at="2026-12-17T03:01:00Z",
                                                           completed_at="2026-12-17T03:10:00Z"),
                           dict(started_at="2026-12-17T01:00:01Z"), dict(name="different")):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    inputs._same_campaign_original(receipt, consumer, sha, "token")
            for changed in (dict(tree="a"*40), dict(commit="b"*40), dict(runAttempt=4)):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    inputs._same_campaign_original(dict(receipt, producer=dict(self.producer, **changed)),
                                                   consumer, sha, "token")

    def test_fresh_descriptor_uses_elected_eleven_without_metadata_receipt(self):
        with ExitStack() as stack:
            for mock in self.fresh_mocks():
                stack.enter_context(mock)
            with self.fresh_call() as descriptor:
                value = load_canonical_json_bytes(descriptor.read_bytes())
                self.assertEqual([], value["records"])
                self.assertNotIn("originalContext", value["policy"])
                self.assertEqual({*SDK_FACADE_TARGETS}, {path.name for path in
                    Path(value["evidenceRoot"]).iterdir()})
                self.assertEqual(11, len([event for event in self.events if event[0] == "capture"]))
        self.assertFalse(descriptor.exists())

    def test_fresh_metadata_after_qualified_13_holds_captures_for_android_and_checks_pins(self):
        with ExitStack() as stack:
            for mocked in self.fresh_mocks():
                stack.enter_context(mocked)
            elected = inputs.product_reuse._verified_product_state.return_value
            elected.consumer = {"producer": self.producer}
            native = {inputs.PhaseInstanceId("sdk", "sdk-core", "validation", target):
                      {"receiptBytes": self.paths[target].read_bytes()} for target in SDK_FACADE_TARGETS}
            elected.prior_by_instance = {identity: identity for identity in native}
            stack.enter_context(patch.object(inputs, "_qualified_predecessors", return_value=native))
            def observe(identity, **kwargs):
                return None, {"id": 701 + len(self.events), "digest": sha256_bytes(identity.target.encode())}, None
            completed = SimpleNamespace(observe_extended_sdk=observe)
            with self.fresh_call(completed_frozen=completed) as descriptor:
                doc = load_canonical_json_bytes(descriptor.read_bytes())
                for target, row in doc["policy"]["validations"].items():
                    self.assertEqual(Path(doc["evidenceRoot"]) / target, Path(row["captureRoot"]))
                    self.assertNotIn("artifactId", row)
                verified = inputs.verified_facade_metadata_inputs.call_args.kwargs["validations"]
                self.assertTrue(all("artifactId" in row and "captureRoot" not in row for row in verified.values()))
            completed.observe_extended_sdk = lambda *a, **kw: (None, {"id": 1, "digest": sha256_bytes(b"x")}, None)
            with self.assertRaisesRegex(ValueError, "qualified original"):
                with self.fresh_call(completed_frozen=completed):
                    self.fail("mismatched upload accepted")

    def test_fresh_private_snapshots_close_before_downstream_replay_but_captures_remain_held(self):
        with ExitStack() as stack:
            for mocked in self.fresh_mocks():
                stack.enter_context(mocked)
            reader = inputs.verified_facade_metadata_inputs
            verify = reader.side_effect
            closed = []

            @contextmanager
            def tracked(**kwargs):
                with verify(**kwargs) as originals:
                    yield originals
                closed.append(True)
                if len(closed) == 2:
                    raise ValueError("snapshot exit failed")

            reader.side_effect = tracked
            with self.assertRaisesRegex(ValueError, "carriers or descriptor changed"):
                with self.fresh_call() as descriptor:
                    self.assertEqual([True], closed)
                    captures = Path(load_canonical_json_bytes(descriptor.read_bytes())["evidenceRoot"])
                    self.assertEqual(set(SDK_FACADE_TARGETS), {p.name for p in captures.iterdir()})
                    (captures / "jvm" / "changed").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "snapshot exit failed"):
                with self.fresh_call():
                    self.fail("published before clean exit")

    def test_controller_acquisition_holds_full_captures_without_duplicate_semantic_replay(self):
        with ExitStack() as stack:
            for mocked in self.fresh_mocks():
                stack.enter_context(mocked)
            replay = stack.enter_context(patch.object(inputs, "verified_facade_metadata_inputs",
                side_effect=AssertionError("The controller owns the single full replay")))
            with self.fresh_call(capture_only=True) as descriptor:
                value = load_canonical_json_bytes(descriptor.read_bytes())
                self.assertEqual([], value["records"])
                self.assertEqual(11, len([event for event in self.events if event[0] == "capture"]))
                self.assertEqual(set(SDK_FACADE_TARGETS), set(value["policy"]["validations"]))
            replay.assert_not_called()
            with self.assertRaisesRegex(ValueError, "carriers or descriptor changed"):
                with self.fresh_call(capture_only=True) as descriptor:
                    descriptor.write_bytes(b"changed")

    def test_retained_android_uses_original_workflow_and_upload_in_both_metadata_paths(self):
        from sdk_campaign_original_locator import _REVIEWED_WORKERS, retained_core_origin, RETAINED_CORE_ANDROID_VALIDATION_KEY
        rows = load_canonical_json_bytes(
            (Path(__file__).parent / "data/retired-pr31-worker-originals.json").read_bytes())["siblings"]
        self.enterContext(patch.dict(_REVIEWED_WORKERS,
            {(component, phase, target, key): row for component, phase, target, key, row in rows}))
        origin = retained_core_origin("validation", RETAINED_CORE_ANDROID_VALIDATION_KEY,
            self.producer, target="android")
        receipt = load_canonical_json_bytes(self.paths["android"].read_bytes())
        receipt.update(buildKey=RETAINED_CORE_ANDROID_VALIDATION_KEY, producer=origin["producer"])
        self.paths["android"].write_bytes(canonical_json_bytes(receipt))
        self.expected["android"] = sha256_bytes(self.paths["android"].read_bytes())
        self.assertIsNone(inputs._retained_validation_origin(canonical_json_bytes({**receipt,
            "producer": self.producer}), self.producer))
        def locate(path, **arguments):
            target = next(target for target, value in self.paths.items() if value == path)
            self.assertEqual(origin["workflow_sha"] if target == "android" else "c" * 40,
                arguments["trusted_workflow_sha"])
            result = self.locator(path, **{**arguments, "trusted_workflow_sha": "c" * 40})
            return {name: origin[name] for name in ("artifact_id", "artifact_sha256")} if target == "android" else result
        def capture(plan, destination, **arguments):
            self.assertEqual(origin["workflow_sha"] if destination.name == "android" else "c" * 40,
                arguments["trusted_workflow_sha"])
            self.capture(plan, destination, **arguments)
        for fresh in (False, True):
            with self.subTest(fresh=fresh), ExitStack() as stack:
                for mocked in (self.fresh_mocks() if fresh else self.mocks()): stack.enter_context(mocked)
                stack.enter_context(patch.object(inputs, "locate_original_facade_upload", side_effect=locate))
                stack.enter_context(patch.object(inputs, "capture_sdk_facade_validation_upload", side_effect=capture))
                with (self.fresh_call() if fresh else self.call()): pass
        with ExitStack() as stack:
            for mocked in self.mocks(): stack.enter_context(mocked)
            def wrong_upload(path, **arguments):
                result = locate(path, **arguments)
                return {**result, "artifact_id": 999} if path == self.paths["android"] else result
            stack.enter_context(patch.object(inputs, "locate_original_facade_upload", side_effect=wrong_upload))
            with self.assertRaisesRegex(ValueError, "reviewed original upload"), self.call(): pass

    def test_fresh_wrong_key_fails_before_official_observation(self):
        with ExitStack() as stack:
            for mock in self.fresh_mocks():
                stack.enter_context(mock)
            with self.assertRaisesRegex(ValueError, "exact elected build key"):
                with self.fresh_call(expected_build_key="sha256:" + "0" * 64):
                    pass
        self.assertFalse(self.events)

    def test_reviewed_checkpoint_selects_exact_prior_receipt_in_both_metadata_paths(self):
        receipt = load_canonical_json_bytes(self.paths["android"].read_bytes())
        receipt["producer"] = {**self.producer, "runId": self.producer["runId"] - 1, "commit": "d" * 40}
        raw = canonical_json_bytes(receipt)
        self.paths["android"].write_bytes(raw)
        self.expected["android"] = sha256_bytes(raw)
        identity = {name: receipt[name] for name in ("product", "component", "phase", "target")}
        pin = {**identity, "artifactId": 123, "artifactSha256": "sha256:" + "7" * 64,
               "jobId": 456, "workflowSha": "e" * 40}
        spec = {"schemaVersion": 3, "completedPhases": [{**identity,
            "buildKey": receipt["buildKey"], "receiptSha256": sha256_bytes(raw)}], "originals": [pin]}

        def recipe(root, revision, path, **kwargs):
            self.assertEqual(self.producer["commit"], revision)
            self.assertEqual("ci/tests/data/requalified-sdk-completed-resume.json", path)
            return canonical_json_bytes(spec)

        def locate(path, **kwargs):
            if path != self.paths["android"]:
                return self.locator(path, **kwargs)
            self.assertEqual("e" * 40, kwargs["trusted_workflow_sha"])
            self.assertEqual(sha256_bytes(raw), kwargs["expected_receipt_sha256"])
            return {"artifact_id": 123, "artifact_sha256": pin["artifactSha256"]}

        def capture(plan, destination, **kwargs):
            self.assertEqual("e" * 40 if destination.name == "android" else "c" * 40,
                             kwargs["trusted_workflow_sha"])
            self.capture(plan, destination, **kwargs)

        with patch.object(inputs, "git_regular_blob_bytes", side_effect=recipe):
            for fresh in (False, True):
                with self.subTest(fresh=fresh), ExitStack() as stack:
                    for mocked in (self.fresh_mocks() if fresh else self.mocks()):
                        stack.enter_context(mocked)
                    stack.enter_context(patch.object(inputs, "locate_original_facade_upload", side_effect=locate))
                    stack.enter_context(patch.object(inputs, "capture_sdk_facade_validation_upload", side_effect=capture))
                    with (self.fresh_call() if fresh else self.call()):
                        pass
            # A collected extension (schema 4) names its originals the same way.
            for schema, selected in ((2, True), (3, True), (4, True), (1, False), (5, False)):
                with self.subTest(schema=schema):
                    spec["schemaVersion"] = schema
                    origin = inputs._retained_validation_origin(raw, self.producer)
                    self.assertEqual(123 if selected else None, origin and origin["artifact_id"])
            spec["schemaVersion"] = 4
            spec["completedPhases"][0]["receiptSha256"] = "sha256:" + "0" * 64
            with self.assertRaisesRegex(ValueError, "exact selected receipt"):
                inputs._retained_validation_origin(raw, self.producer)
            spec["completedPhases"][0]["receiptSha256"] = sha256_bytes(raw)
            spec["originals"].append(pin)
            with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                inputs._retained_validation_origin(raw, self.producer)

    def test_fresh_receipt_mutation_after_official_location_fails_before_capture(self):
        original = self.paths["jvm"].read_bytes()
        def mutate(path, **arguments):
            result = self.locator(path, **arguments)
            if path == self.paths["jvm"]:
                path.write_bytes(b"changed\n")
            return result
        try:
            with ExitStack() as stack:
                for mock in self.fresh_mocks():
                    stack.enter_context(mock)
                stack.enter_context(patch.object(inputs, "locate_original_facade_upload", side_effect=mutate))
                with self.assertRaisesRegex(ValueError, "caller policy changed"):
                    with self.fresh_call():
                        pass
            self.assertNotIn(("capture", "jvm"), self.events)
        finally:
            self.paths["jvm"].write_bytes(original)


if __name__ == "__main__":
    unittest.main()
