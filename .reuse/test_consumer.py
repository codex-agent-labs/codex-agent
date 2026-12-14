import copy
import contextlib
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("consumer", Path(__file__).with_name("consumer.py"))
consumer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consumer)
APPROVAL = {**json.loads(Path(__file__).with_name("approvals.json").read_text()), "authorityCommit": "a" * 40}
RECORD = APPROVAL["qualifications"][0]


class AcquisitionTests(unittest.TestCase):

    def test_historical_checkpoint_owners_require_current_protected_exact_policy(self):
        from products.inventory import canonical_json_bytes, sha256_bytes
        from completed_sdk_reuse import validate_checkpoint_history
        descriptor = json.loads(Path(__file__).with_name("checkpoint-owner.json").read_bytes())
        self.assertIn("product-validation / sdk-collect-6", descriptor["collectors"])
        self.assertIn("product-validation / sdk-collect-8", descriptor["collectors"])
        document = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        current = consumer.checkpoint_owner_policy(canonical_json_bytes(descriptor), APPROVAL, document)
        self.assertEqual(APPROVAL["authorityCommit"], current["issuerCommit"])
        original = descriptor["historicalPolicies"][0]
        self.assertNotEqual(current["issuerCommit"], original["policy"]["issuerCommit"])
        self.assertEqual(original["sha256"], sha256_bytes(canonical_json_bytes(original["policy"])))
        for fault in ("digest", "duplicate", "nested", "parent", "revoked"):
            changed=copy.deepcopy(descriptor); value=copy.deepcopy(APPROVAL)
            if fault=="digest":changed["historicalPolicies"][0]["sha256"]="sha256:"+"0"*64
            elif fault=="duplicate":changed["historicalPolicies"].append(copy.deepcopy(original))
            elif fault=="nested":
                changed["historicalPolicies"][0]["policy"]["historicalPolicies"]=[]
            elif fault=="parent":
                record=changed["historicalPolicies"][0]
                record["policy"]["parentProofSha256"]="sha256:"+"0"*64
                record["sha256"]=sha256_bytes(canonical_json_bytes(record["policy"]))
            else:value["approvedVerifiers"].remove(original["policy"]["bootstrap"]["signerCommit"])
            with self.subTest(fault=fault),self.assertRaises(ValueError):
                consumer.checkpoint_owner_policy(canonical_json_bytes(changed),value,document)
        legacy={key:value for key,value in descriptor.items() if key!="historicalPolicies"}
        self.assertEqual(current,consumer.checkpoint_owner_policy(canonical_json_bytes(legacy),APPROVAL,document))
        history={"schemaVersion":1,"kind":"sdk-checkpoint-history","consumerCommit":APPROVAL["activeVerifier"],
                 "currentOwner":current,"historicalPolicies":descriptor["historicalPolicies"]}
        self.assertEqual(history,validate_checkpoint_history(history))

    def test_historical_policy_provision_pins_small_current_owned_file_and_rejects_late_change(self):
        from products.inventory import canonical_json_bytes, sha256_bytes
        document=json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        descriptor=Path(__file__).with_name("checkpoint-owner.json").read_bytes()
        for late in (False,True):
            with self.subTest(late=late),tempfile.TemporaryDirectory() as temporary:
                root=Path(temporary).resolve();work=root/"proof";work.mkdir()
                counts={}
                def contents(path,revision,**kwargs):
                    self.assertEqual(APPROVAL["authorityCommit"],revision)
                    counts[path]=counts.get(path,0)+1
                    if path==".reuse/completed-reuse.json":return canonical_json_bytes(document)
                    self.assertEqual(".reuse/checkpoint-owner.json",path)
                    if late and counts[path]==2:
                        (work/"checkpoint-owner-history.json").write_bytes(b"changed")
                    return descriptor
                with patch.object(consumer.authority,"contents",side_effect=contents),                        patch.object(consumer,"histories",return_value=[{} for _ in document["gitHistory"]]),                        patch.object(consumer,"retained_sdk_binding_current",return_value=True),                        patch.object(consumer,"completed_sdk_spec",return_value=({"sdkInputs":{"source":document["retainedSdkInputsSource"]}},62)):
                    if late:
                        with self.assertRaisesRegex(ValueError,"history changed"):
                            consumer.completed_environment(root,work,APPROVAL,checkpoint=True)
                        continue
                    result,environment=consumer.completed_environment(root,work,APPROVAL,checkpoint=True)
                runtime=json.loads(Path(environment["CODEX_AGENT_COMPLETED_REUSE_POLICY"]).read_bytes())
                reference=runtime.pop("sdkCheckpointHistory")
                self.assertEqual(document["policy"],runtime)
                self.assertEqual(sha256_bytes(Path(reference["path"]).read_bytes()),reference["sha256"])
                history=json.loads(Path(reference["path"]).read_bytes())
                self.assertEqual(APPROVAL["activeVerifier"],history["consumerCommit"])
                self.assertEqual(json.loads(descriptor)["historicalPolicies"],history["historicalPolicies"])
                self.assertEqual("required by each explicit consumer",result["nativeAuthentication"])

    def test_completed_history_bound_preserves_exact_identities(self):
        with patch.dict(consumer.sys.modules):
            from products.inventory import canonical_json_bytes
            original = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
            original["policy"].pop("requalificationBaseline", None)
            self.assertIn(len(original["gitHistory"]), (154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 164))
            baseline = {"repository": consumer.authority.REPOSITORY,
                "commit": "79a57b87dbdec7ea0393b1f8e1eddb6bab75cdad",
                "tree": "3d98d91bdeb41ec2591b7c110526982fb8b66c76"}
            retained = canonical_json_bytes(original["gitHistory"][:154])
            expanded = copy.deepcopy(original)
            if len(expanded["gitHistory"]) == 154:
                expanded["gitHistory"].append(baseline)
            self.assertEqual(expanded["gitHistory"][154], baseline)
            expanded["policy"]["requalificationBaseline"] = baseline["commit"]
            self.assertEqual(consumer.completed_descriptor(canonical_json_bytes(expanded), APPROVAL), expanded)
            self.assertEqual(canonical_json_bytes(expanded["gitHistory"][:154]), retained)
            self.assertEqual(consumer.completed_descriptor(canonical_json_bytes(original), APPROVAL), original)
            for count in (1, 8, 10, 16, 17, 32, 33, 64, 65, 128, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 142, 143, 144, 145, 146, 147, 148, 149, 150, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 164):
                value = copy.deepcopy(original)
                value["gitHistory"] = [{"repository": consumer.authority.REPOSITORY,
                    "commit": f"{index + 1:040x}", "tree": "d" * 40} for index in range(count)]
                self.assertEqual(consumer.completed_descriptor(canonical_json_bytes(value), APPROVAL), value)
            for fault in ("empty", "excessive", "duplicate", "repository", "commit", "tree", "extra"):
                with self.subTest(fault=fault):
                    value = copy.deepcopy(original)
                    rows = value["gitHistory"]
                    if fault == "empty": rows.clear()
                    elif fault == "excessive": rows[:] = [{"repository": consumer.authority.REPOSITORY,
                        "commit": f"{index + 1:040x}", "tree": "d" * 40} for index in range(165)]
                    elif fault == "duplicate": rows[-1] = dict(rows[0])
                    elif fault == "extra": rows[0]["untrusted"] = True
                    else: rows[0][fault] = "unreviewed"
                    with self.assertRaises(ValueError):
                        consumer.completed_descriptor(canonical_json_bytes(value), APPROVAL)

    def test_bridge_history_preserves_155_rows_and_requires_exact_approved_baseline(self):
        from products.inventory import canonical_json_bytes
        document = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        retained = copy.deepcopy(document["gitHistory"][:155])
        self.assertEqual(len(retained), 155)
        # Actual local Git identities; this descriptor-shape test is not issuer authentication.
        additions = [
            {"repository": consumer.authority.REPOSITORY,
             "commit": "8013684c8e30198c88ae03870da66158fb1f4691",
             "tree": "6bcde1da86d19d5fcc613536db654f05c4eeac7e"},
            {"repository": consumer.authority.REPOSITORY,
             "commit": "ca2db367c818acea4aa2d16b85525b20f1924d33",
             "tree": "331a98f714d5af9fc8af371e1d385ab57798d614"},
        ]
        document["gitHistory"] = retained + additions
        document["policy"]["requalificationBaseline"] = additions[0]["commit"]
        approval = copy.deepcopy(APPROVAL)
        if additions[0]["commit"] not in approval["approvedVerifiers"]:
            approval["approvedVerifiers"].append(additions[0]["commit"])
        self.assertEqual(consumer.completed_descriptor(canonical_json_bytes(document), approval), document)
        self.assertEqual(canonical_json_bytes(document["gitHistory"][:155]), canonical_json_bytes(retained))
        for fault in ("revoked-baseline", "missing-baseline", "duplicate-issuer"):
            changed, approvals = copy.deepcopy(document), copy.deepcopy(approval)
            if fault == "revoked-baseline":
                approvals["approvedVerifiers"].remove(additions[0]["commit"])
            elif fault == "missing-baseline":
                changed["gitHistory"].pop(155)
            else:
                changed["gitHistory"][-1] = copy.deepcopy(changed["gitHistory"][0])
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                consumer.completed_descriptor(canonical_json_bytes(changed), approvals)

    def test_completed_source_and_parent_use_their_independently_pinned_recipe(self):
        from products.inventory import canonical_json_bytes
        issuer, parent = "a" * 40, "b" * 40
        document = {"policy": {"sdkCompletion": {"signerCommit": issuer}}}
        value = {"approvedVerifiers": [issuer, parent]}
        root, token = Path("unused"), "synthetic-content-read-token"
        original = {"schemaVersion": 1, "sdkInputs": {"source": "exact original"}}
        extension = {"schemaVersion": 3, "parent": {"signerCommit": parent, "sourceCommit": parent},
                     "completedPhases": [{"phase": "package"}]}
        for version in (1, 2, 3, 4):
            current = {**extension, "schemaVersion": version}
            if version == 4:
                # Source observations are validated by _spec; none adds a claim.
                current["sourcePredecessors"] = [{"observed": index} for index in range(51)]
            inherited = version != 1
            rows = [canonical_json_bytes(current), canonical_json_bytes(original)] if inherited else [canonical_json_bytes(original)]
            with self.subTest(version=version), \
                    patch("reuse_qualification._ensure_native_issuer_commit") as acquire, \
                    patch("reuse_qualification._sdk_completed_spec_path", side_effect=lambda root, commit: commit + ".json") as select, \
                    patch("products.inventory.git_regular_blob_bytes", side_effect=rows) as read, \
                    patch("completed_sdk_reuse._spec") as validate:
                self.assertEqual((original, 2 if inherited else 1), consumer.completed_sdk_spec(root, document, value, token))
                self.assertEqual([issuer, parent] if inherited else [issuer], [call.args[1] for call in select.call_args_list])
                self.assertEqual([(root, commit, token) for commit in ([issuer, parent] if inherited else [issuer])],
                    [call.args for call in acquire.call_args_list])
                self.assertEqual([call.args[1] + ".json" for call in read.call_args_list], [call.args[2] for call in read.call_args_list])
                if inherited:
                    validate.assert_called_once_with(current)
                else:
                    validate.assert_not_called()
        with patch("reuse_qualification._ensure_native_issuer_commit"), \
                patch("reuse_qualification._sdk_completed_spec_path", return_value="fixed.json"), \
                patch("products.inventory.git_regular_blob_bytes", return_value=canonical_json_bytes(current)) as read, \
                patch("completed_sdk_reuse._spec", side_effect=ValueError("invalid source context")), \
                self.assertRaisesRegex(ValueError, "invalid source context"):
            consumer.completed_sdk_spec(root, document, value, token)
        self.assertEqual(1, read.call_count)
        with patch("reuse_qualification._ensure_native_issuer_commit"), \
                patch("reuse_qualification._sdk_completed_spec_path", return_value="fixed.json"), \
                patch("products.inventory.git_regular_blob_bytes", return_value=canonical_json_bytes(extension)) as read, \
                patch("completed_sdk_reuse._spec"), self.assertRaisesRegex(ValueError, "independently approved"):
            consumer.completed_sdk_spec(root, document, {"approvedVerifiers": [issuer]}, token)
        self.assertEqual(1, read.call_count)

    def test_completed_sdk_recipe_acquires_missing_approved_issuer_and_parent(self):
        from products.inventory import canonical_json_bytes
        issuer, parent = "a" * 40, "b" * 40
        root, token = Path("unused"), "synthetic-content-read-token"
        document = {"policy": {"sdkCompletion": {"signerCommit": issuer}}}
        value = {"approvedVerifiers": [issuer, parent]}
        original = {"schemaVersion": 1, "sdkInputs": {"source": "exact original"}}
        for version in (1, 2, 3, 4):
            current = {"schemaVersion": version, "parent": {
                "signerCommit": parent, "sourceCommit": parent}, "completedPhases": [{}]}
            available, events = set(), []

            def acquire(actual_root, commit, actual_token):
                self.assertEqual((root, token), (actual_root, actual_token))
                self.assertIn(commit, value["approvedVerifiers"])
                events.append(("acquire", commit))
                available.add(commit)

            def select(actual_root, commit):
                self.assertEqual(root, actual_root)
                if commit not in available:
                    raise subprocess.CalledProcessError(128, ["git", "ls-tree", commit])
                events.append(("read", commit))
                return commit + ".json"

            rows = [canonical_json_bytes(current), canonical_json_bytes(original)] if version != 1 else [canonical_json_bytes(original)]
            with self.subTest(version=version), \
                    patch("reuse_qualification._ensure_native_issuer_commit", side_effect=acquire), \
                    patch("reuse_qualification._sdk_completed_spec_path", side_effect=select), \
                    patch("products.inventory.git_regular_blob_bytes", side_effect=rows), \
                    patch("completed_sdk_reuse._spec"):
                self.assertEqual((original, 2 if version != 1 else 1),
                    consumer.completed_sdk_spec(root, document, value, token))
                self.assertEqual([("acquire", issuer), ("read", issuer)] + (
                    [("acquire", parent), ("read", parent)] if version != 1 else []), events)

    def test_completed_sdk_recipe_rejects_unapproved_or_unavailable_commits_before_read(self):
        from products.inventory import canonical_json_bytes
        issuer, parent = "a" * 40, "b" * 40
        document = {"policy": {"sdkCompletion": {"signerCommit": issuer}}}
        extension = {"schemaVersion": 4, "parent": {
            "signerCommit": parent, "sourceCommit": parent}, "completedPhases": [{}]}
        for fault in ("issuer-approval", "parent-approval", "parent-source-approval", "issuer-fetch", "parent-fetch"):
            value = {"approvedVerifiers": [parent] if fault == "issuer-approval" else [issuer, parent]}
            current = copy.deepcopy(extension)
            if fault == "parent-approval": value["approvedVerifiers"].remove(parent)
            if fault == "parent-source-approval": current["parent"]["sourceCommit"] = "c" * 40

            def acquire(root, commit, token):
                if fault == "issuer-fetch" or (fault == "parent-fetch" and commit == parent):
                    raise ValueError("exact issuer acquisition failed")

            with self.subTest(fault=fault), \
                    patch("reuse_qualification._ensure_native_issuer_commit", side_effect=acquire) as ensure, \
                    patch("reuse_qualification._sdk_completed_spec_path", return_value="fixed.json") as select, \
                    patch("products.inventory.git_regular_blob_bytes", return_value=canonical_json_bytes(current)) as read, \
                    patch("completed_sdk_reuse._spec"), self.assertRaises(ValueError):
                consumer.completed_sdk_spec(Path("unused"), document, value, "synthetic-token")
            self.assertEqual(0 if fault == "issuer-approval" else 2 if fault == "parent-fetch" else 1, ensure.call_count)
            self.assertEqual(0 if fault in ("issuer-approval", "issuer-fetch") else 1, select.call_count)
            self.assertEqual(select.call_count, read.call_count)

    def test_requalification_requires_an_approved_baseline_with_exact_git_custody(self):
        from products.inventory import canonical_json_bytes
        original = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        baseline = original["policy"].get("requalificationBaseline", next(row["commit"] for row in original["gitHistory"] if row["commit"] in APPROVAL["approvedVerifiers"]))
        original["policy"]["requalificationBaseline"] = baseline
        if not any(row["commit"] == baseline for row in original["gitHistory"]):
            original["gitHistory"].append({"repository": consumer.authority.REPOSITORY,
                "commit": baseline, "tree": "d" * 40})
        self.assertEqual(original, consumer.completed_descriptor(canonical_json_bytes(original), APPROVAL))
        for fault in ("approval", "history", "mutable-baseline"):
            value, approvals = copy.deepcopy(original), copy.deepcopy(APPROVAL)
            if fault == "approval": approvals["approvedVerifiers"].remove(baseline)
            elif fault == "history": value["gitHistory"] = [r for r in value["gitHistory"] if r["commit"] != baseline]
            else: value["policy"]["requalificationBaseline"] = "HEAD"
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                consumer.completed_descriptor(canonical_json_bytes(value), approvals)

    def test_requalification_never_exports_the_stale_sdk_input_binding(self):
        from products.inventory import canonical_json_bytes
        original = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        for requalifying in (False, True):
            document = copy.deepcopy(original)
            if requalifying:
                document["policy"]["requalificationBaseline"] = APPROVAL["activeVerifier"]
            else:
                document["policy"].pop("requalificationBaseline", None)
            with self.subTest(requalifying=requalifying), tempfile.TemporaryDirectory() as temporary, \
                    patch.object(consumer.authority, "contents", return_value=canonical_json_bytes(document)), \
                    patch.object(consumer, "completed_descriptor", return_value=document), \
                    patch.object(consumer, "histories", return_value=[{} for _ in document["gitHistory"]]), \
                    patch.object(consumer, "retained_sdk_binding_current", return_value=not requalifying), \
                    patch.object(consumer, "completed_sdk_spec", return_value=(
                        {"sdkInputs": {"source": document["retainedSdkInputsSource"]}}, 11)):
                _, environment = consumer.completed_environment(Path(temporary), Path(temporary), APPROVAL)
                self.assertEqual(requalifying, environment["CODEX_AGENT_RETAINED_SDK_INPUTS_SOURCE"] == "")
                self.assertTrue(environment["CODEX_AGENT_COMPLETED_REUSE_POLICY"])

    def test_adapter_only_requalification_retains_the_input_locator_not_authority(self):
        from products import selection
        from products.registry import NATIVE_BINDINGS, PhaseInstanceId
        document = {"policy": {"consumerCommit": "a" * 40, "requalificationBaseline": "b" * 40}}
        for component, expected in (("sdk-android", True), *((name, True) for name in NATIVE_BINDINGS),
                                    ("contract", False), ("runtime-aggregate", False),
                                    ("sdk-core", False), ("sdk-ios", False), ("javascript", False)):
            phase = PhaseInstanceId("sdk", component, "binary", "test")
            with self.subTest(component=component), \
                    patch("products.inventory.tree_entries", side_effect=[[("p", "old")], [("p", "new")]]) as trees, \
                    patch("products.registry.PHASE_INSTANCE_IDS", (phase,)), \
                    patch.object(selection, "phase_inventory_paths", return_value=("p",)):
                self.assertEqual(expected, consumer.retained_sdk_binding_current(Path("unused"), document))
                self.assertEqual(["b" * 40, "a" * 40], [call.args[1] for call in trees.call_args_list])
        with patch("products.inventory.tree_entries", side_effect=ValueError("missing Git")), \
                self.assertRaisesRegex(ValueError, "missing Git"):
            consumer.retained_sdk_binding_current(Path("unused"), document)
        with patch("products.inventory.tree_entries") as trees:
            self.assertTrue(consumer.retained_sdk_binding_current(Path("unused"), {"policy": {}}))
            trees.assert_not_called()

    def test_input_locator_uses_real_shared_product_ownership(self):
        document = {"policy": {"consumerCommit": "a" * 40, "requalificationBaseline": "b" * 40}}
        for path, expected in (("ci/native_wrappers.py", True), ("ci/products/sdk_native.py", True),
                ("ci/products/sdk_inputs.py", False), ("ci/products/sdk_compatibility.py", False),
                ("gradle/release/versions/sdk.txt", False),
                ("gradle/release/keys/sdk-runtime-root.pub", False),
                ("ci/products/contract.py", False), ("ci/products/runtime_aggregate.py", False),
                ('gradle/build-logic/src/main/kotlin/JavaScriptSdkPackage.kt', True),
                ('gradle/build-logic/src/main/kotlin/codexagent.javascript-sdk.gradle.kts', True),
                ('gradle/release/toolchains/sdk/javascript.json', True),
                ('gradle/build-logic/src/main/kotlin/AppleDistributionFileTasks.kt', True),
                ('gradle/build-logic/src/main/kotlin/IosAppleDistributionTasks.kt', True),
                ('gradle/build-logic/src/main/kotlin/IosAppleReleaseVerificationTasks.kt', True),
                ('gradle/build-logic/src/main/kotlin/AppleVerifiedDistributionModel.kt', True),
                ('gradle/release/toolchains/sdk/ios-package.json', True),
                ("unknown/input", False)):
            with self.subTest(path=path), patch("products.inventory.tree_entries", side_effect=[[(path,"old")],[(path,"new")]]):
                self.assertEqual(expected, consumer.retained_sdk_binding_current(Path("unused"), document))
        # A producer-only change never masks changed shared input or trust policy.
        for producer in ("gradle/build-logic/src/main/kotlin/JavaScriptSdkPackage.kt",
                         "gradle/build-logic/src/main/kotlin/AppleVerifiedDistributionModel.kt"):
            for shared in ("ci/products/sdk_inputs.py", "ci/products/sdk_compatibility.py",
                           "gradle/release/versions/sdk.txt", "gradle/release/keys/sdk-runtime-root.pub",
                           "ci/products/contract.py", "ci/products/runtime_aggregate.py", "unknown/input"):
                with self.subTest(producer=producer, shared=shared), patch(
                        "products.inventory.tree_entries", side_effect=[[(producer,"old"),(shared,"old")],
                                                                      [(producer,"new"),(shared,"new")]]):
                    self.assertFalse(consumer.retained_sdk_binding_current(Path("unused"), document))

    def test_batched_blobs_keep_exact_bytes_and_reject_protocol_corruption(self):
        oid = "b" * 40
        header = (oid + " blob 3\n").encode()
        with patch.object(consumer, "git", side_effect=[header, header + b"abc\n"]) as command:
            self.assertEqual(consumer.blobs(Path("unused"), [oid, oid]), {oid: b"abc"})
            self.assertEqual(command.call_count, 2)
            self.assertEqual(command.call_args.kwargs["data"], (oid + "\n").encode())
        for metadata, response in ((b"", b""), (header * 2, b""),
                (header.replace(b"blob", b"tree"), b""),
                (header.replace(b"3\n", b"-1\n"), b""),
                (header.replace(b"3\n", b"16777217\n"), b""),
                (header, header.replace(b"blob", b"tree") + b"abc\n"),
                (header, header + b"ab\n"), (header, header + b"abc!"),
                (header, header + b"abc\nextra")):
            with self.subTest(metadata=metadata, response=response), \
                    patch.object(consumer, "git", side_effect=[metadata, response]), self.assertRaises(ValueError):
                consumer.blobs(Path("unused"), [oid])
        objects = [f"{i:040x}" for i in range(5)]
        metadata = b"".join((x + " blob 16777216\n").encode() for x in objects)
        with patch.object(consumer, "git", return_value=metadata) as command, self.assertRaisesRegex(ValueError, "total bound"):
            consumer.blobs(Path("unused"), objects)
        command.assert_called_once()

    def test_sdk_parity_descriptor_is_canonical_bounded_original_policy(self):
        from products.inventory import canonical_json_bytes
        raw = Path(__file__).with_name("completed-sdk-parity.json").read_bytes()
        policy = json.loads(raw)
        self.assertEqual(consumer.sdk_parity_policy(raw), policy)
        self.assertEqual(policy["artifactId"], 12602670281)
        self.assertEqual(policy["jobId"], 121177434633)
        self.assertNotEqual(policy["workflowSha"], APPROVAL["authorityCommit"])
        for fault in ("extra", "kind", "version", "repository", "workflow", "pr", "run",
                      "job", "artifact", "digest", "publisher", "canonical", "bound"):
            value = copy.deepcopy(policy)
            if fault == "extra": value["consumerCommit"] = APPROVAL["activeVerifier"]
            elif fault == "kind": value["kind"] = "completed-frozen-reuse"
            elif fault == "version": value["schemaVersion"] = True
            elif fault == "repository": value["producer"]["repository"] = "untrusted/fork"
            elif fault == "workflow": value["producer"]["workflowPath"] = ".github/workflows/other.yml"
            elif fault == "pr": value["producer"]["pullRequest"] = 32
            elif fault == "run": value["producer"]["runId"] = True
            elif fault == "job": value["jobId"] = 0
            elif fault == "artifact": value["artifactId"] = True
            elif fault == "digest": value["artifactSha256"] = "wrong"
            elif fault == "publisher": value["workflowSha"] = "reuse-authority"
            modified = canonical_json_bytes(value)
            if fault == "canonical": modified += b" "
            if fault == "bound": modified += b" " * 4096
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                consumer.sdk_parity_policy(modified)

    def test_sdk_parity_provision_uses_same_authority_and_rejects_changed_policy(self):
        from products.inventory import canonical_json_bytes
        document = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        raw = canonical_json_bytes(document)
        parity = Path(__file__).with_name("completed-sdk-parity.json").read_bytes()
        protection = {"restrictions": {"users": [{"login": "ciurlaro", "id": 19213191}], "teams": [], "apps": []},
            **{name: {"enabled": enabled} for name, enabled in (("enforce_admins", True),
                ("block_creations", True), ("allow_force_pushes", False), ("allow_deletions", False))}}
        original = Path.cwd()
        for fault in ("off", None, "source", "descriptor", "local", "late-local", "occupied", "symlink", "branch"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve();work = root / "private";work.mkdir();export = root / "env"
                policy_path = work / "completed-sdk-parity-policy.json";reads = []
                value = {**APPROVAL, **({"activeVerifier": "f" * 40} if fault == "source" else {})}
                if fault == "occupied": policy_path.write_bytes(parity)
                if fault == "symlink": policy_path.symlink_to(root / "missing")
                def fetch(path, revision):
                    self.assertEqual(revision, APPROVAL["authorityCommit"]);reads.append(path)
                    if path == ".reuse/completed-reuse.json": return raw
                    self.assertEqual(path, ".reuse/completed-sdk-parity.json")
                    if reads.count(path) == 2:
                        if fault == "descriptor": return parity + b" "
                        if fault == "local": policy_path.write_bytes(parity + b" ")
                    return parity
                def observe(path):
                    if path.endswith("/protection"): return protection
                    self.assertEqual(path, "branches/reuse-authority")
                    if fault == "late-local": policy_path.write_bytes(parity + b" ")
                    return {"commit": {"sha": "f" * 40 if fault == "branch" else APPROVAL["authorityCommit"]}}
                try:
                    with patch.dict(os.environ, {"GITHUB_ENV": str(export)}, clear=True), \
                            patch.object(consumer.sys, "argv", ["consumer", "provision", "--repository-root", str(root),
                                "--work", str(work), *([] if fault == "off" else ["--sdk-parity"])]), \
                            patch.object(consumer, "approved", return_value=value) as approved, \
                            patch.object(consumer, "snapshot", return_value={}) as snapshot, \
                            patch.object(consumer.authority, "contents", side_effect=fetch), \
                            patch.object(consumer.authority, "api", side_effect=observe), \
                            patch.object(consumer, "histories", return_value=[{} for _ in document["gitHistory"]]) as history, \
                            patch.object(consumer, "retained_sdk_binding_current", return_value=True), \
                            patch.object(consumer, "completed_sdk_spec", return_value=({"sdkInputs": {
                                "source": document["retainedSdkInputsSource"]}}, 62)), contextlib.redirect_stdout(io.StringIO()):
                        if fault not in (None, "off"):
                            with self.assertRaises((ValueError, FileExistsError)): consumer.main()
                            self.assertFalse(export.exists())
                            self.assertFalse((work / "provision.json").exists())
                        else:
                            consumer.main()
                            approved.assert_called_once_with(None)
                            snapshot.assert_called_once_with(root, value, work)
                            history.assert_called_once_with(root, document["gitHistory"])
                            self.assertEqual(reads.count(".reuse/completed-sdk-parity.json"), 0 if fault == "off" else 2)
                            result = json.loads((work / "provision.json").read_bytes())
                            self.assertEqual(result["productArtifactDownloads"], 0)
                            self.assertEqual(result["nativeAuthentication"], "required by each explicit consumer")
                            if fault == "off":
                                self.assertNotIn("SDK_PARITY_POLICY", export.read_text())
                                self.assertFalse(policy_path.exists())
                            else:
                                self.assertEqual(policy_path.read_bytes(), parity)
                                self.assertIn("CODEX_AGENT_COMPLETED_SDK_PARITY_POLICY=" + str(policy_path), export.read_text())
                                self.assertEqual(result["sdkParityAuthentication"], "required by each explicit consumer")
                finally: os.chdir(original)

    def test_sdk_parity_selector_is_provision_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            for mode in ("setup", "restore", "verify"):
                with self.subTest(mode=mode), patch.object(consumer.sys, "argv", ["consumer", mode,
                        "--repository-root", temporary, "--work", temporary + "/work", "--sdk-parity"]), \
                        patch.object(consumer, "approved") as approved, self.assertRaisesRegex(ValueError, "combined provisioning"):
                    consumer.main()
                approved.assert_not_called()

    def test_installed_consumers_provision_uses_same_authority_and_rejects_changed_policy(self):
        from products.inventory import canonical_json_bytes
        document = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())
        raw = canonical_json_bytes(document)
        parity = canonical_json_bytes(dict(schemaVersion=1,kind="completed-installed-consumers",
            sdkCompletion=document["policy"]["sdkCompletion"], originals={"consumer-common":dict(
                producer=dict(repository="codex-agent-labs/codex-agent",workflowPath=".github/workflows/ci.yml",
                    event="pull_request",pullRequest=31,commit="7"*40,tree="8"*40,runId=20,runAttempt=1),
                workflowSha="6"*40,jobId=23,artifactId=23,artifactSha256="sha256:"+"2"*64,planSha256="sha256:"+"3"*64)}))
        protection = {"restrictions": {"users": [{"login": "ciurlaro", "id": 19213191}], "teams": [], "apps": []},
            **{name: {"enabled": enabled} for name, enabled in (("enforce_admins", True),
                ("block_creations", True), ("allow_force_pushes", False), ("allow_deletions", False))}}
        original = Path.cwd()
        for fault in ("off", None, "source", "descriptor", "local", "late-local", "occupied", "symlink", "branch"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve();work = root / "private";work.mkdir();export = root / "env"
                policy_path = work / "completed-installed-consumers-policy.json";reads = []
                value = {**APPROVAL, **({"activeVerifier": "f" * 40} if fault == "source" else {})}
                if fault == "occupied": policy_path.write_bytes(parity)
                if fault == "symlink": policy_path.symlink_to(root / "missing")
                def fetch(path, revision, **options):
                    self.assertEqual(revision, APPROVAL["authorityCommit"]);reads.append(path)
                    if path == ".reuse/completed-reuse.json": return raw
                    self.assertEqual(path, ".reuse/completed-installed-consumers.json");self.assertEqual(options, {"maximum":16*1024})
                    if reads.count(path) == 2:
                        if fault == "descriptor": return parity + b" "
                        if fault == "local": policy_path.write_bytes(parity + b" ")
                    return parity
                def observe(path):
                    if path.endswith("/protection"): return protection
                    self.assertEqual(path, "branches/reuse-authority")
                    if fault == "late-local": policy_path.write_bytes(parity + b" ")
                    return {"commit": {"sha": "f" * 40 if fault == "branch" else APPROVAL["authorityCommit"]}}
                try:
                    with patch.dict(os.environ, {"GITHUB_ENV": str(export)}, clear=True), \
                            patch.object(consumer.sys, "argv", ["consumer", "provision", "--repository-root", str(root),
                                "--work", str(work), *([] if fault == "off" else ["--installed-consumers"])]), \
                            patch.object(consumer, "approved", return_value=value) as approved, \
                            patch.object(consumer, "snapshot", return_value={}) as snapshot, \
                            patch.object(consumer.authority, "contents", side_effect=fetch), \
                            patch.object(consumer.authority, "api", side_effect=observe), \
                            patch.object(consumer, "histories", return_value=[{} for _ in document["gitHistory"]]) as history, \
                            patch.object(consumer, "retained_sdk_binding_current", return_value=True), \
                            patch.object(consumer, "completed_sdk_spec", return_value=({"sdkInputs": {
                                "source": document["retainedSdkInputsSource"]}}, 62)), contextlib.redirect_stdout(io.StringIO()):
                        if fault not in (None, "off"):
                            with self.assertRaises((ValueError, FileExistsError)): consumer.main()
                            self.assertFalse(export.exists())
                            self.assertFalse((work / "provision.json").exists())
                        else:
                            consumer.main()
                            approved.assert_called_once_with(None)
                            snapshot.assert_called_once_with(root, value, work)
                            history.assert_called_once_with(root, document["gitHistory"])
                            self.assertEqual(reads.count(".reuse/completed-installed-consumers.json"), 0 if fault == "off" else 2)
                            result = json.loads((work / "provision.json").read_bytes())
                            self.assertEqual(result["productArtifactDownloads"], 0)
                            self.assertEqual(result["nativeAuthentication"], "required by each explicit consumer")
                            if fault == "off":
                                self.assertNotIn("INSTALLED_CONSUMERS_POLICY", export.read_text())
                                self.assertFalse(policy_path.exists())
                            else:
                                self.assertEqual(policy_path.read_bytes(), parity)
                                self.assertIn("CODEX_AGENT_COMPLETED_INSTALLED_CONSUMERS_POLICY=" + str(policy_path), export.read_text())
                                self.assertEqual(result["installedConsumerAuthentication"], "required by each explicit consumer")
                finally: os.chdir(original)

    def test_installed_consumers_selector_is_provision_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            for mode in ("setup", "restore", "verify"):
                with self.subTest(mode=mode), patch.object(consumer.sys, "argv", ["consumer", mode,
                        "--repository-root", temporary, "--work", temporary + "/work", "--installed-consumers"]), \
                        patch.object(consumer, "approved") as approved, self.assertRaisesRegex(ValueError, "combined provisioning"):
                    consumer.main()
                approved.assert_not_called()

    def test_native_provision_resolves_once_and_checks_fresh_governance_before_export(self):
        protection = {"restrictions": {"users": [{"login": "ciurlaro", "id": 19213191}], "teams": [], "apps": []},
            **{name: {"enabled": enabled} for name, enabled in (("enforce_admins", True),
                ("block_creations", True), ("allow_force_pushes", False), ("allow_deletions", False))}}
        original = Path.cwd()
        for fault in (None, "branch", "protection", "environment", "snapshot", "pins"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve();work = root / "private";export = root / "env"
                selected = copy.deepcopy(protection)
                if fault == "protection": selected["allow_force_pushes"]["enabled"] = True
                revision = "f" * 40 if fault == "branch" else APPROVAL["authorityCommit"]
                try:
                    with patch.dict(os.environ, {"GITHUB_ENV": str(export)}, clear=True), \
                            patch.object(consumer.sys, "argv", ["consumer.py", "provision", "--repository-root", str(root), "--work", str(work)]), \
                            patch.object(consumer, "approved", return_value=APPROVAL) as approved, \
                            patch.object(consumer, "snapshot", return_value={"portableProfile": "retained"},
                                side_effect=ValueError("snapshot") if fault == "snapshot" else None) as snapshot, \
                            patch.object(consumer, "completed_environment", return_value=({"productArtifactDownloads": 0},
                                {"POLICY": "exact\nforged=value" if fault == "environment" else "exact"}),
                                side_effect=ValueError("pins") if fault == "pins" else None) as pins, \
                            patch.object(consumer.authority, "api", side_effect=[selected, {"commit": {"sha": revision}}]) as api, \
                            contextlib.redirect_stdout(io.StringIO()):
                        if fault:
                            with self.assertRaises(ValueError): consumer.main()
                            self.assertFalse(export.exists())
                            self.assertFalse((work / "provision.json").exists())
                        else:
                            consumer.main()
                            self.assertEqual(export.read_text(), "POLICY=exact\n")
                            approved.assert_called_once_with(None)
                            snapshot.assert_called_once_with(root, APPROVAL, work)
                            pins.assert_called_once_with(root, work, APPROVAL)
                            self.assertEqual([c.args[0] for c in api.call_args_list],
                                ["branches/reuse-authority/protection", "branches/reuse-authority"])
                            result = json.loads((work / "provision.json").read_bytes())
                            self.assertEqual(result["executionSnapshot"]["portableProfile"], "retained")
                finally:
                    os.chdir(original)

    def test_native_provision_rejects_body_selectors_and_unpaired_assertions(self):
        fields = ("REQUESTED_ARTIFACT_SHA", "REQUESTED_RUN", "REQUESTED_ATTEMPT", "REQUESTED_ISSUER", "REQUESTED_SOURCE")
        for field in (None, *fields):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary, \
                    patch.dict(os.environ, {field: "unpaired"} if field else {}, clear=True), \
                    patch.object(consumer.sys, "argv", ["consumer.py", "provision", "--repository-root", temporary,
                        "--work", temporary + "/work", *([] if field else ["--artifact-id", "77"])]), \
                    patch.object(consumer, "approved") as approved, self.assertRaisesRegex(ValueError, "only accepts native"):
                consumer.main()
            approved.assert_not_called()

    def test_action_dispatches_native_once_and_retains_explicit_body_restore(self):
        root = Path(__file__).resolve().parents[1]
        action = (root / ".github/actions/restore-reuse-qualification/action.yml").read_text()
        self.assertIn("if: steps.native.outputs.supported == 'true' && inputs.artifact-id != ''", action)
        block = action.split("      run: |\n", 1)[1].split("    - name:", 1)[0]
        script = "\n".join(line[8:] for line in block.splitlines())
        self.assertIn("sdk-parity:\n    default: 'false'", action)
        for selector, expected, nested, parity, valid in (
                ("", "provision", "", "false", True), ("77", "setup", "", "false", True),
                ("", "provision", "/trusted source", "true", True),
                ("77", "setup", "", "true", False), ("", "provision", "", "unknown", False)):
            with self.subTest(selector=selector, nested=nested, parity=parity):
                env = {**os.environ, "REUSE_AUTHORITY_READ_TOKEN": "test-only", "CHECKPOINT_OWNER": "false", "SDK_PARITY": "false", "APPROVED_ARTIFACT_ID": selector,
                    "GITHUB_ACTION_PATH": str(root / ".github/actions/restore-reuse-qualification"),
                    "GITHUB_WORKSPACE": "/consumer with spaces", "CONSUMER_ROOT": nested, "RUNNER_TEMP": "/runner temp", "SDK_PARITY": parity}
                result = subprocess.run(["bash", "-euc", 'uname() { if [ "$1" = -s ]; then echo Linux; else echo x86_64; fi; }; '
                    'python3() { printf "%s\\n" "$@"; }; bash() { :; };\n' + script],
                    env=env, capture_output=True, text=True)
                if not valid:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines().count("-B"), 1)
                self.assertEqual("--sdk-parity" in result.stdout.splitlines(), parity == "true")
                self.assertEqual(result.stdout.splitlines()[2], expected)
                self.assertEqual(result.stdout.splitlines()[4], nested or env["GITHUB_WORKSPACE"])

    def test_warm_proof_protects_frozen_scope_and_retains_legacy_zero_change_check(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/approved-reuse.yml").read_text()
        block = workflow.split("          q = proof['portableQualification']\n", 1)[1].split("          PY", 1)[0]
        script = "q = proof['portableQualification']\n" + "\n".join(line[10:] for line in block.splitlines())
        proof = {"frozenPhases": 50, "productInventories": 112, "selectedProductPhases": 0,
                 "changedProductInventories": 0, "originalColdArchiveBytes": 0, "originalRangeBytes": 0,
                 "portableQualification": {"qualificationHits": 46, "qualificationMisses": 0,
                    "downloadedArtifactCount": 0, "downloadedArtifactBytes": 0}}
        for changes, accepted in (({}, True), ({"changedProductInventories": 5}, False),
                ({"changedProductInventories": 5, "changedFrozenInventories": 0}, True),
                ({"changedProductInventories": 5, "changedFrozenInventories": 1}, False),
                ({"selectedProductPhases": 1, "changedFrozenInventories": 0}, False)):
            with self.subTest(changes=changes):
                arguments = {"proof": {**proof, **changes}, "storage": {"entries": 1, "hits": 1, "misses": 0}}
                if accepted:
                    exec(compile(script, "warm-proof-check", "exec"), arguments)
                else:
                    with self.assertRaises(AssertionError):
                        exec(compile(script, "warm-proof-check", "exec"), arguments)

    def verdict(self):
        return [{"verificationResult": {"statement": {
            "predicateType": "https://slsa.dev/provenance/v1",
            "subject": [{"name": "qualification.json", "digest": {"sha256": RECORD["qualificationSha256"][7:]}}],
            "predicate": {"buildDefinition": {
                "externalParameters": {"workflow": {"path": ".github/workflows/portable-reuse-proof.yml",
                    "ref": "refs/pull/31/merge", "repository": consumer.REPOSITORY_URL}},
                "resolvedDependencies": [{"uri": "git+" + consumer.REPOSITORY_URL + "@refs/pull/31/merge",
                                          "digest": {"gitCommit": "b" * 40}}]},
                "runDetails": {"builder": {"id": consumer.REPOSITORY_URL +
                    "/.github/workflows/reuse-qualification.yml@" + RECORD["issuerSha"]},
                    "metadata": {"invocationId": consumer.REPOSITORY_URL +
                        f"/actions/runs/{RECORD['runId']}/attempts/{RECORD['runAttempt']}"}}}}}}]

    def test_native_source_is_original_and_cross_pairs_fail(self):
        verdict = self.verdict()
        self.assertEqual(consumer.original_source(verdict, RECORD), "b" * 40)
        for mutation in (
            lambda s: s["subject"][0]["digest"].update(sha256="0" * 64),
            lambda s: s["predicate"]["runDetails"]["builder"].update(id="unreviewed"),
            lambda s: s["predicate"]["runDetails"]["metadata"].update(invocationId="other-run"),
            lambda s: s["predicate"]["buildDefinition"]["externalParameters"]["workflow"].update(repository="other"),
            lambda s: s["predicate"]["buildDefinition"]["resolvedDependencies"].append({}),
            lambda s: s["predicate"]["buildDefinition"]["resolvedDependencies"][0]["digest"].update(gitCommit="latest"),
        ):
            value = copy.deepcopy(verdict); mutation(value[0]["verificationResult"]["statement"])
            with self.assertRaises(ValueError): consumer.original_source(value, RECORD)
        with self.assertRaises(ValueError): consumer.original_source([], RECORD)
        with self.assertRaises(ValueError): consumer.original_source(verdict * 2, RECORD)

    def test_relative_native_builder_requires_exact_approved_issuer_source(self):
        verdict = self.verdict()
        statement = verdict[0]["verificationResult"]["statement"]
        statement["predicate"]["runDetails"]["builder"]["id"] = consumer.REPOSITORY_URL + \
            "/.github/workflows/reuse-qualification.yml@refs/pull/31/merge"
        statement["predicate"]["buildDefinition"]["resolvedDependencies"][0]["digest"]["gitCommit"] = RECORD["issuerSha"]
        self.assertEqual(consumer.original_source(verdict, RECORD), RECORD["issuerSha"])
        for mutation in (
            lambda s: s["predicate"]["buildDefinition"]["resolvedDependencies"][0]["digest"].update(gitCommit="b" * 40),
            lambda s: s["predicate"]["runDetails"]["builder"].update(id=consumer.REPOSITORY_URL +
                "/.github/workflows/reuse-qualification.yml@refs/pull/32/merge"),
            lambda s: s["predicate"]["runDetails"]["metadata"].update(invocationId="other-run"),
        ):
            value = copy.deepcopy(verdict)
            mutation(value[0]["verificationResult"]["statement"])
            with self.assertRaises(ValueError): consumer.original_source(value, RECORD)

    def test_retired_qualification_is_preserved_without_ambiguous_default_selection(self):
        import sys
        # Other cases load verifier modules from their own isolated Git fixture.
        with patch.dict(sys.modules), patch.object(sys, "path", [
                str(Path(__file__).resolve().parents[1] / "ci"), *sys.path]):
            import product_reuse
            new = {**RECORD, "artifactId": RECORD["artifactId"] + 1, "issuerSha": "d" * 40}
            value = {**APPROVAL, "activeVerifier": new["issuerSha"], "qualifications": [RECORD, new]}
            before = copy.deepcopy(value)
            for selector, expected in ((None, new), (RECORD["artifactId"], RECORD)):
                with patch.object(product_reuse, "api_json", side_effect=ValueError("observation boundary")) as observed:
                    with self.assertRaisesRegex(ValueError, "observation boundary"):
                        consumer.restore(Path("."), Path("unused"), value, selector, "test-only")
                    self.assertTrue(observed.call_args.args[0].endswith(f"/artifacts/{expected['artifactId']}"))
            self.assertEqual(before, value)
            with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                consumer.restore(Path("."), Path("unused"), {**value, "qualifications": [new, new]}, None, "test-only")

    def test_composite_uses_protected_root_and_rejects_modified_acquisition(self):
        root = Path(__file__).resolve().parents[1]
        value = {**APPROVAL}
        with patch.object(consumer.authority, "api", return_value={"commit": {"sha": value["authorityCommit"]}}) as observed, \
             patch.object(consumer.authority, "resolve", return_value=value) as resolved, \
             patch.object(consumer.authority, "contents", side_effect=lambda name, revision: (root / name).read_bytes()):
            self.assertEqual(consumer.approved(None), value)
            observed.assert_called_once_with("branches/reuse-authority")
            resolved.assert_called_once_with(value["authorityCommit"])
        with patch.object(consumer.authority, "resolve", return_value=value), \
             patch.object(consumer.authority, "contents", return_value=b"changed"), self.assertRaisesRegex(ValueError, "source differs"):
            consumer.approved(value["authorityCommit"])

    def test_unsupported_native_platform_skips_setup_but_requires_credential(self):
        action = (Path(__file__).resolve().parents[1] / ".github/actions/restore-reuse-qualification/action.yml").read_text()
        guard = action.split('        test -n "$REUSE_AUTHORITY_READ_TOKEN"', 1)[1].split('        source_root=', 1)[0]
        guard = 'test -n "$REUSE_AUTHORITY_READ_TOKEN"' + guard
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            script = 'set -e\nuname() { echo MINGW64_NT/x86_64; }\n' + guard
            environment = {**os.environ, "GITHUB_OUTPUT": str(output), "REUSE_AUTHORITY_READ_TOKEN": "test-only", "CHECKPOINT_OWNER": "false", "SDK_PARITY": "false"}
            subprocess.run(["bash", "-c", script], env=environment, check=True, capture_output=True)
            self.assertEqual(output.read_text(), "supported=false\n")
            output.unlink()
            environment["REUSE_AUTHORITY_READ_TOKEN"] = ""
            result = subprocess.run(["bash", "-c", script], env=environment, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())

    def test_optional_selector_preserves_arguments_under_bash_nounset(self):
        root = Path(__file__).resolve().parents[1]
        action = (root / ".github/actions/restore-reuse-qualification/action.yml").read_text()
        block = action.split("    - name: Provision independent completion pins or authenticate an explicitly selected body qualification", 1)[1]
        script = "\n".join(line[8:] for line in block.split("      run: |\n", 1)[1].splitlines())
        for selector in ("", "77"):
            with self.subTest(selector=selector):
                environment = {**os.environ, "GITHUB_ACTION_PATH": str(root / ".github/actions/restore-reuse-qualification"),
                    "GITHUB_WORKSPACE": "/consumer with spaces", "RUNNER_TEMP": "/runner temp",
                    "APPROVED_ARTIFACT_ID": selector}
                result = subprocess.run(["/bin/bash", "-euc",
                    'python3() { printf "%s\\n" "$@"; }\n' + script],
                    env=environment, check=True, capture_output=True, text=True)
                expected = ["-B", str(root / ".reuse/consumer.py"), "restore", "--repository-root",
                    environment["GITHUB_WORKSPACE"], "--work", "/runner temp/approved-reuse"]
                self.assertEqual(expected + (["--artifact-id", selector] if selector else []),
                                 result.stdout.splitlines())

    def test_entrypoint_uses_current_consumer_directory_for_production_commands(self):
        original = Path.cwd()
        with tempfile.TemporaryDirectory(dir="/private/tmp") as temporary:
            root, work = Path(temporary) / "product", Path(temporary) / "work"
            root.mkdir()
            try:
                with patch.object(consumer.sys, "argv", ["consumer.py", "setup", "--repository-root", str(root), "--work", str(work)]), \
                     patch.object(consumer, "approved", return_value=APPROVAL), \
                     patch.object(consumer, "snapshot", side_effect=lambda actual, value, private: {
                         "currentDirectoryMatches": Path.cwd() == actual}) as operation:
                    consumer.main()
                    operation.assert_called_once()
                    result = json.loads((work / "setup.json").read_text())
                    self.assertTrue(result["currentDirectoryMatches"])
            finally:
                os.chdir(original)

    def test_history_uses_authenticated_commit_tree_and_fixed_remote(self):
        producer = {"repository": consumer.authority.REPOSITORY, "commit": "b" * 40, "tree": "c" * 40}
        with patch.object(consumer, "git", return_value=("c" * 40 + "\n").encode()) as operation:
            self.assertEqual(consumer.history(Path("unused"), producer)["commit"], "b" * 40)
            self.assertEqual(operation.call_args.args[-1], "b" * 40 + "^{tree}")
        with patch.object(consumer, "git", return_value=b"wrong\n"), self.assertRaises(ValueError):
            consumer.history(Path("unused"), producer)
        with patch.object(consumer, "git") as operation, self.assertRaises(ValueError):
            consumer.history(Path("unused"), {**producer, "repository": "other"})
        operation.assert_not_called()
        missing = subprocess.CalledProcessError(1, ["git"])
        with patch.object(consumer, "git", side_effect=[missing, b"", ("c" * 40 + "\n").encode()]) as operation:
            consumer.history(Path("unused"), producer)
            self.assertEqual(operation.call_args_list[1].args[-2:], (consumer.REPOSITORY_URL + ".git", "b" * 40))

    def test_histories_batches_exact_trees_in_descriptor_order(self):
        records = json.loads(Path(__file__).with_name("completed-reuse.json").read_bytes())["gitHistory"]
        expected = [{"commit": row["commit"], "tree": row["tree"]} for row in records]
        headers = "".join(row["tree"] + " tree\n" for row in records).encode()
        request = "".join(row["commit"] + "^{tree}\n" for row in records).encode()
        with patch.object(consumer, "git", return_value=headers) as operation, \
                patch.object(consumer, "history") as fallback:
            self.assertEqual(expected, consumer.histories(Path("unused"), records))
        operation.assert_called_once_with(Path("unused"), "--no-lazy-fetch", "cat-file",
            "--batch-check=%(objectname) %(objecttype)", data=request)
        fallback.assert_not_called()
        with patch.object(consumer, "git") as operation:
            self.assertEqual([], consumer.histories(Path("unused"), []))
        operation.assert_not_called()
        for field, value in (("repository", "other"), ("commit", "branch"), ("tree", "wrong")):
            with self.subTest(field=field), patch.object(consumer, "git") as operation, \
                    self.assertRaises(ValueError):
                consumer.histories(Path("unused"), [records[0], {**records[1], field: value}])
            operation.assert_not_called()

    def test_histories_fetches_only_exact_missing_commit_through_existing_history(self):
        records = [{"repository": consumer.authority.REPOSITORY, "commit": c * 40, "tree": t * 40}
                   for c, t in (("a", "d"), ("b", "e"), ("c", "f"))]
        headers = (("d" * 40 + " tree\n") + ("b" * 40 + "^{tree} missing\n") +
                   ("f" * 40 + " tree\n")).encode()
        missing = subprocess.CalledProcessError(1, ["git"])
        with patch.object(consumer, "git", side_effect=[headers, missing, b"", ("e" * 40 + "\n").encode()]) as operation:
            self.assertEqual([{"commit": row["commit"], "tree": row["tree"]} for row in records],
                             consumer.histories(Path("unused"), records))
        self.assertEqual(4, operation.call_count)
        self.assertEqual((Path("unused"), "rev-parse", "b" * 40 + "^{tree}"), operation.call_args_list[1].args)
        self.assertEqual((Path("unused"), "fetch", "--no-tags", consumer.REPOSITORY_URL + ".git", "b" * 40),
                         operation.call_args_list[2].args)
        self.assertEqual(operation.call_args_list[1], operation.call_args_list[3])
        with patch.object(consumer, "git", return_value=headers), \
                patch.object(consumer, "history", side_effect=missing) as fallback, \
                self.assertRaises(subprocess.CalledProcessError) as failure:
            consumer.histories(Path("unused"), records)
        self.assertIs(missing, failure.exception)
        fallback.assert_called_once_with(Path("unused"), records[1])

    def test_histories_rejects_corrupt_batch_and_propagates_local_failures(self):
        records = [{"repository": consumer.authority.REPOSITORY, "commit": c * 40, "tree": t * 40}
                   for c, t in (("a", "d"), ("b", "e"))]
        first, second = ("d" * 40 + " tree\n").encode(), ("e" * 40 + " tree\n").encode()
        responses = (first, first + second + first, second + first,
                     first.replace(b"tree", b"blob") + second,
                     first.replace(b"d", b"f") + second,
                     ("b" * 40 + "^{tree} missing\n").encode() + second,
                     first + second + b"\n", first + b"malformed\n")
        for response in responses:
            with self.subTest(response=response), patch.object(consumer, "git", return_value=response), \
                    patch.object(consumer, "history") as fallback, self.assertRaises(ValueError):
                consumer.histories(Path("unused"), records)
            fallback.assert_not_called()
        for failure in (subprocess.CalledProcessError(128, ["git"]), subprocess.TimeoutExpired(["git"], 120)):
            with self.subTest(error=type(failure)), patch.object(consumer, "git", side_effect=failure), \
                    patch.object(consumer, "history") as fallback, self.assertRaises(type(failure)) as result:
                consumer.histories(Path("unused"), records)
            self.assertIs(failure, result.exception)
            fallback.assert_not_called()

    def test_fetch_retries_recognized_transport_once_without_exposing_stderr(self):
        command = ("fetch", "--no-tags", consumer.REPOSITORY_URL + ".git", "b" * 40)
        for raw in (b"fatal: requested URL returned error: 502", b"fatal: requested URL returned error: 429",
                    b"Recv failure: Connection was reset", b"Connection reset by peer", b"Operation timed out",
                    b"Failed to connect to github.com port 443: Couldn't connect to server",
                    b"error: RPC failed; curl 56 GnuTLS recv error\nfatal: early EOF",
                    b"fatal: the remote end hung up unexpectedly", b"Operation too slow"):
            secret = raw + b"\nAuthorization: secret-value\n::error::untrusted"
            failure = subprocess.CalledProcessError(128, ["git"], stderr=secret)
            with self.subTest(raw=raw), patch.object(consumer.subprocess, "run", side_effect=[
                    failure, subprocess.CompletedProcess([], 0, stdout=b"fetched")]) as run, \
                    patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log:
                self.assertEqual(b"fetched", consumer.git(Path("unused"), *command))
            self.assertEqual(2, run.call_count)
            self.assertEqual(run.call_args_list[0], run.call_args_list[1])
            self.assertEqual(list(command), run.call_args.args[0][-4:])
            sleep.assert_called_once_with(5)
            diagnostic = json.loads(log.getvalue())
            self.assertNotEqual("unknown", diagnostic["gitFetchFailure"])
            self.assertTrue(diagnostic["retry"])
            self.assertEqual("sha256:" + consumer.hashlib.sha256(secret).hexdigest(), diagnostic["stderrSha256"])
            self.assertNotIn("secret-value", log.getvalue())
            self.assertNotIn("::error::", log.getvalue())

    def test_fetch_retry_exhaustion_and_timeout_remain_fatal(self):
        for failure in (subprocess.CalledProcessError(128, ["git"], stderr=b"Connection reset by peer"),
                        subprocess.TimeoutExpired(["git"], 120)):
            with self.subTest(error=type(failure)), patch.object(consumer.subprocess, "run", side_effect=failure) as run, \
                    patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log, \
                    self.assertRaises(type(failure)) as result:
                consumer.git(Path("unused"), "fetch", "--no-tags", consumer.REPOSITORY_URL + ".git", "b" * 40)
            self.assertIs(failure, result.exception)
            self.assertEqual(4, run.call_count)
            self.assertEqual([5, 30, 90], [call.args[0] for call in sleep.call_args_list])
            self.assertEqual([True, True, True, False], [json.loads(line)["retry"] for line in log.getvalue().splitlines()])
            self.assertEqual([1, 2, 3, 4], [json.loads(line)["attempt"] for line in log.getvalue().splitlines()])

    def test_fetch_permanent_failures_do_not_retry(self):
        for raw, kind in ((b"Authentication failed\nConnection reset by peer secret-value", "authentication"),
                          (b"SSL certificate problem\nrequested URL returned error: 503", "certificate"),
                          (b"fatal: not our ref bbbbbbbbb\nOperation timed out", "object-unavailable"),
                          (b"requested URL returned error: 403", "http-permanent"),
                          (b"requested URL returned error: 404", "http-permanent"),
                          (b"requested URL returned error: 503\nrequested URL returned error: 401", "http-permanent")):
            failure = subprocess.CalledProcessError(128, ["git"], stderr=raw)
            with self.subTest(raw=raw), patch.object(consumer.subprocess, "run", side_effect=failure) as run, \
                    patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log, \
                    self.assertRaises(subprocess.CalledProcessError):
                consumer.git(Path("unused"), "fetch", "--no-tags", consumer.REPOSITORY_URL + ".git", "b" * 40)
            run.assert_called_once()
            sleep.assert_not_called()
            self.assertEqual(kind, json.loads(log.getvalue())["gitFetchFailure"])
            self.assertFalse(json.loads(log.getvalue())["retry"])
            self.assertNotIn("secret-value", log.getvalue())

    def test_s93_fetch_outlasts_a_minutes_long_outage_and_names_only_fixed_signals(self):
        # S93 (run 49285326456): a 120 s timeout, then exit 128 with an unrecognized message, then nothing more.
        command = ("fetch", "--no-tags", consumer.REPOSITORY_URL + ".git", "e" * 40)
        secret = b"fatal: unclassified answer Authorization: secret-value ::error::untrusted\nfatal: early EOF"
        outcomes = [subprocess.TimeoutExpired(["git"], 120),
                    subprocess.CalledProcessError(128, ["git"], stderr=b"fatal: unclassified answer secret-value"),
                    subprocess.CalledProcessError(128, ["git"], stderr=secret),
                    subprocess.CompletedProcess([], 0, stdout=b"fetched")]
        with patch.object(consumer.subprocess, "run", side_effect=outcomes) as run, \
                patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(b"fetched", consumer.git(Path("unused"), *command))
        self.assertEqual(4, run.call_count)
        self.assertEqual([5, 30, 90], [call.args[0] for call in sleep.call_args_list])
        rows = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(["transport-timeout", "unknown", "transport-interrupted"], [row["gitFetchFailure"] for row in rows])
        self.assertEqual([[], [], ["early eof"]], [row["signals"] for row in rows])
        self.assertEqual([True, True, True], [row["retry"] for row in rows])
        self.assertNotIn("secret-value", log.getvalue())
        self.assertNotIn("::error::", log.getvalue())
        self.assertNotIn("unclassified", log.getvalue())
        # An unknown answer that never clears still fails after the bounded backoff.
        unknown = subprocess.CalledProcessError(128, ["git"], stderr=b"unclassified")
        with patch.object(consumer.subprocess, "run", side_effect=unknown) as run, \
                patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log, \
                self.assertRaises(subprocess.CalledProcessError):
            consumer.git(Path("unused"), *command)
        self.assertEqual(4, run.call_count)
        self.assertEqual([True, True, True, False], [json.loads(line)["retry"] for line in log.getvalue().splitlines()])
        # The signal list is fixed in code; nothing from stderr can enter it.
        self.assertTrue(all(type(signal) is bytes and signal == signal.lower() for signal in consumer.FETCH_SIGNALS))
        self.assertEqual((5, 30, 90), consumer.FETCH_BACKOFF_SECONDS)

    def test_local_git_failure_never_retries_or_emits_transport_diagnostics(self):
        for failure in (subprocess.CalledProcessError(128, ["git"], stderr=b"Connection reset by peer"),
                        subprocess.TimeoutExpired(["git"], 120)):
            with self.subTest(error=type(failure)), patch.object(consumer.subprocess, "run", side_effect=failure) as run, \
                    patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()) as log, \
                    self.assertRaises(type(failure)):
                consumer.git(Path("unused"), "rev-parse", "b" * 40 + "^{tree}")
            run.assert_called_once()
            sleep.assert_not_called()
            self.assertEqual("", log.getvalue())

    def test_history_rejects_wrong_tree_after_successful_fetch_retry(self):
        producer = {"repository": consumer.authority.REPOSITORY, "commit": "b" * 40, "tree": "c" * 40}
        missing = subprocess.CalledProcessError(128, ["git"], stderr=b"unknown revision")
        reset = subprocess.CalledProcessError(128, ["git"], stderr=b"Connection reset by peer")
        with patch.object(consumer.subprocess, "run", side_effect=[missing, reset,
                subprocess.CompletedProcess([], 0, stdout=b""), subprocess.CompletedProcess([], 0, stdout=b"wrong\n")]) as run, \
                patch.object(consumer.time, "sleep") as sleep, contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaisesRegex(ValueError, "Historical Git tree differs"):
            consumer.history(Path("unused"), producer)
        self.assertEqual(4, run.call_count)
        self.assertEqual(run.call_args_list[1], run.call_args_list[2])
        self.assertEqual("b" * 40 + "^{tree}", run.call_args.args[0][-1])
        sleep.assert_called_once_with(5)

    def test_snapshot_rejects_unapproved_code_and_preserves_product_head(self):
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix="approved-source-test-") as temporary:
            root, work = Path(temporary).resolve() / "product", Path(temporary).resolve() / "private"
            subprocess.run(["git", "clone", "--shared", "--quiet", str(source), str(root)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "checkout", "--quiet", APPROVAL["activeVerifier"]], check=True, capture_output=True)
            work.mkdir()
            policy = root / "ci/product_reuse.py"
            old = policy.read_bytes(); policy.write_bytes(old + b"\n# genuine policy change\n")
            with self.assertRaisesRegex(ValueError, "verifier/policy differs"):
                consumer.snapshot(root, APPROVAL, work)
            policy.write_bytes(old)
            extra = root / ".github/unreviewed.py"; extra.write_text("# extra source")
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                consumer.snapshot(root, APPROVAL, work)
            extra.unlink()
            overlay = root / next(iter(consumer.OVERLAY))
            old = overlay.read_bytes(); overlay.unlink(); overlay.symlink_to(policy)
            with self.assertRaisesRegex(ValueError, "symlink"):
                consumer.snapshot(root, APPROVAL, work)
            overlay.unlink(); overlay.write_bytes(old)
            before = consumer.git(root, "rev-parse", "HEAD")
            for name in consumer.OVERLAY:
                file = root / name; file.write_bytes(file.read_bytes() + b"\n# acquisition-only caller change\n")
            result = consumer.snapshot(root, APPROVAL, work)
            self.assertEqual(result["productPhasesOwned"], 0)
            self.assertEqual(len(result["overlaidControlFiles"]), 7)
            self.assertEqual(consumer.git(root, "rev-parse", "HEAD"), before)
            self.assertEqual(consumer.git(root, "diff", "--name-only"), b"")
            self.assertTrue(all((work / "compiled-plumbing" / name).is_file() for name in consumer.OVERLAY))


if __name__ == "__main__": unittest.main()
