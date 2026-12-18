"""Offline SDK recovery data flow, from the X4 frontier through parity.

Evaluate the expressions used by this route, including nested local actions.
Leaf commands and services have explicit output contracts. A missing output
is empty, just as on Actions. Never execute workflow code in this test.
"""
import json
from pathlib import Path
import re
import subprocess
import unittest

from sdk_phase import SDK_FAMILY_INSTANCES, SDK_FAMILY_ROUTES
from sdk_workflow import _matrix_from_plans

ROOT = Path(__file__).resolve().parents[2]
TOP = "product-validation"


def documents():
    workflows = ROOT / ".github/workflows"
    paths = [workflows / (name + ".yml") for name in (
        TOP, "android-runtime-evidence", "reuse-qualification", "sdk-binding-parity")]
    paths += list(workflows.glob("sdk-core-*.yml")) + list(workflows.glob("sdk-android-*.yml"))
    actions = ROOT / ".github/actions"
    paths += list(actions.rglob("action.yml"))
    try:
        import yaml
    except ImportError:
        # macOS ships Psych. Use the safe loader with anchor support.
        raw = subprocess.check_output(["ruby", "-ryaml", "-rjson", "-e",
            "puts JSON.generate(ARGV.map { |f| YAML.safe_load(File.read(f), aliases: true) })", *paths])
        values = json.loads(raw)
    else:
        values = [yaml.safe_load(p.read_text()) for p in paths]
    docs = {}
    for path, value in zip(paths, values, strict=True):
        if path.parent == workflows:
            value["call"] = next(value[k]["workflow_call"] for k in ("on", True, "true") if k in value)
            docs[path.stem] = value
        else:
            docs[path.parent.relative_to(actions).as_posix()] = value
    return docs


def scalar(value):
    return str(value).lower() if isinstance(value, bool) else str(value)


# Deliberately small grammar. Unknown syntax/functions must fail the test.
TOKEN = re.compile(r"'(?:''|[^'])*'|[\w-]+|&&|\|\||==|!=|[!.,()*]|\S")
EXPRESSION = re.compile(r"\$\{\{\s*((?:'(?:''|[^'])*'|[^'])+?)\s*\}\}", re.S)


def evaluate(source, context):
    tokens = TOKEN.findall(source)[::-1]

    def take(token):
        if tokens and tokens[-1] == token:
            tokens.pop()
            return True
        return False

    def atom():
        if take("!"):
            return not atom()
        name = tokens.pop()
        if name == "(":
            value = expression()
            if not take(")"):
                raise ValueError(source)
        elif name.startswith("'"):
            value = name[1:-1].replace("''", "'")
        elif name in ("true", "false"):
            value = name == "true"
        elif take("("):
            args = []
            if not take(")"):
                args.append(expression())
                while take(","):
                    args.append(expression())
                if not take(")"):
                    raise ValueError(source)
            functions = {
                "fromjson": json.loads, "tojson": json.dumps, "format": lambda s, *a: s.format(*a),
                "contains": lambda values, item: item in values, "hashfiles": lambda *_: "fixture-hash",
                "always": lambda: True, "success": lambda: True, "cancelled": lambda: False, "failure": lambda: False,
            }
            value = functions[name.lower()](*args)
        else:
            value = context[name]
        while take("."):
            key = tokens.pop()
            if key == "*":
                value = list(value.values()) if isinstance(value, dict) else value
            elif isinstance(value, list):
                value = [v[key] for v in value]
            else:
                value = value.get(key, "")
        return value

    def expression(level=0):
        if level == 3:
            return atom()
        a = expression(level + 1)
        while tokens and tokens[-1] in (("||",), ("&&",), ("==", "!="))[level]:
            op = tokens.pop()
            b = expression(level + 1)
            if op == "||":
                a = a or b
            elif op == "&&":
                a = a and b
            else:
                a = (a == b) == (op == "==")
        return a

    value = expression()
    assert not tokens, (source, tokens)
    return value


def matrix(family):
    rows = [dict(product=i.product, component=i.component, phase=i.phase, target=i.target,
                 buildKey="sha256:" + f"{n:064x}") for n, i in enumerate(sorted(SDK_FAMILY_INSTANCES[family]), 1)]
    return json.dumps(_matrix_from_plans(rows, family=family))


def fields(names):
    return dict.fromkeys(names.split(), "fixture")


def upstream(docs):
    # Successful parents of the first fresh Core wave. These values are
    # non-secret fixture values, with the plan booleans from the PR 40 route.
    plan = dict(event_authorized="true", remote_build_authorized="true", android_evidence_required="true",
                validation_reused="false", native_resume_full_reuse="false", native_wrappers="true",
                lane_ios_swift_tests_test="false", lane_node_js="false", tooling_required="true",
                retained_android="false", retained_apple="false", retained_apple_reviewed="false",
                retained_consumers="false", retained_node_js="false", plan_artifact="plan", plan_id="1",
                plan_control_id="2", publisher_sha="a"*40, validation_commit="b"*40, validation_tree="c"*40)
    tooling = fields("tooling_artifact_id tooling_artifact_sha256 tooling_transport_producer")
    state = dict(artifact_id="10", artifact_digest="sha256:"+"1"*64, routing="bound",
                 state_wave="0", sdk_state_wave="10")
    initialized = {"plan": plan, "sdk-plan": tooling, "contract-validation": tooling,
                   "sdk-inputs": fields("artifact_id artifact_digest"), "sdk-ios-metadata-result": state,
                   "sdk-checkpoint-10": {"checkpoint": "10"}, "product-resume": {}}
    jobs = docs[TOP]["jobs"]
    for name, outputs in initialized.items():
        if "uses" not in jobs[name]:
            assert outputs.keys() <= jobs[name].get("outputs", {}).keys(), name
    return {name: dict(result="success" if name in initialized else "skipped",
                       outputs=initialized.get(name, {})) for name in jobs}


def target(uses):
    if "/.github/" in uses:
        return uses.split("/.github/")[1].split("@")[0].split("/", 1)[1].removesuffix(".yml")
    return uses.split("@")[0]


def arguments(schema, supplied):
    assert supplied.keys() <= schema.keys(), supplied.keys() - schema.keys()
    values = {k: v.get("default", False if v.get("type") == "boolean" else "") for k, v in schema.items()}
    values.update(supplied)
    for k, v in schema.items():
        if v.get("required"):
            assert k in supplied, k
    return values


# Outputs written by invoked controllers, protected services and worker CLIs.
# Keep the conditional protocols (especially deferred capture) separate.
LOCATOR = "artifact_digest artifact_id state_wave sdk_state_wave"
BINARY = "binary-artifact-id binary-artifact-sha256 binary-contract-evidence binary-original-context"
CAPTURE = "sdk_matrix sdk_workers_required state_root discovery_root plan_path input_root"
LEAVES = {
    ("firebase-arm64-runtime", "authority"): "policy",
    ("resolve-product-publication", "resolve"): "publication-sha256 publisher-sha source-sha",
    ("prepare-sdk-apple-policy", "policy"): "policy_path",
    ("collect-runtime-wave", "controls"): "artifact_name source",
    ("collect-runtime-wave", "routing"): "routing",
    ("completed-sdk-checkpoint", "result"): "checkpoint",
    ("sdk-completion", "parent"): LOCATOR + " checkpoint",
    ("sdk-completion", "recovery"): "recovered",
    ("sdk-partial-catalog", "parent"): LOCATOR,
    ("sdk-catalog", "catalog"): "indexSha256 objectBytes publicKeySha256 phaseCount",
    ("sdk-partial-catalog", "catalog"): "phaseCount",
    ("sdk-parity", "parity-output"): "artifact_id artifact_digest artifact_run_id",
    ("sdk-android-validation-worker/prepare", "policy"): CAPTURE +
        " plan-path binaryContractEvidence binaryReceipt binaryStage compatibilityRequest packageReceipt packageStage",
    ("sdk-android-package", "policy"): BINARY,
    ("sdk-android-maven-worker", "core14"): CAPTURE,
    ("sdk-android-maven-worker", "before"): CAPTURE,
    ("sdk-android-maven-worker", "selected"): CAPTURE,
    ("sdk-android-maven-worker", "core14_admitted"): "sdk_matrix sdk_workers_required",
    ("sdk-android-metadata", "authority"): "trustedAndroidWorkflowSha trustedSourceCommit trustedSourceTree",
    ("sdk-android-validation", "authority"): "trustedAndroidWorkflowSha trustedSourceCommit trustedSourceTree",
    ("sdk-android-metadata", "policy"): "binaryContractEvidence compatibilityRequest",
    ("sdk-android-metadata", "validation-handoff"): "validation-artifact-id validation-artifact-sha256 "
        "validation-original-mode validation-receipt-sha256 validation-run-attempt validation-run-id",
    ("sdk-android-metadata-worker", "captured"): "sdk_matrix sdk_workers_required",
    ("sdk-core-maven-worker", "prepared"): CAPTURE + " " + BINARY + " policy_sha256",
    ("setup-kmp", "cache-keys"): "gradle-main-key konan-main-key konan-pr-key product-key",
}


def leaf(owner, step, uses, env, inputs, script):
    if uses == "actions/upload-artifact":
        return fields("artifact-id artifact-digest artifact-url")
    if uses == "actions/attest":
        return fields("bundle-path")
    if uses in ("actions/cache", "actions/cache/restore"):
        return {"cache-hit": "false"}
    if step == "capture" and owner == "capture-runtime-state":
        if env["DEFER_TRANSPORT"] == "true":
            assert "transport_deferred=true" in script and "exit 0" in script
            return {"transport_deferred": "true"}
        return fields("state_root discovery_root input_root plan_path" if env["PREFLIGHT_WAVE"] else CAPTURE)
    if step == "capture" and owner == "capture-sdk-tooling":
        assert "if os.environ.get('PLAN_ID')" in script
        return fields("tooling_policy plan_directory" if env["PLAN_ID"] else "tooling_policy")
    if step == "route" and owner == "capture-runtime-state/route":
        return dict(sdk_workers_required="true", sdk_matrix=matrix(env["FAMILY"]))
    if step == "lost":
        return {"sdk_matrix": matrix(owner.split("-lost")[0].removeprefix("sdk-"))}
    if step == "collect" and owner == "collect-runtime-wave":
        return dict(wave_failed="false", routing_decisions="fixture")
    if step == "issue":
        return dict(issue="true", artifact_name="proof")
    if step == "completion":
        return dict(complete="true", phaseCount="62", fullReuse="true")
    if step == "result" and owner.endswith("-result"):
        assert "select_native_state" in script
        outs = fields(LOCATOR + " routing" +
                      (" checkpoint" if "select_checkpoint_output" in script else "") +
                      (" binary_artifact_id binary_artifact_sha256 binary_original_context"
                       if owner == "sdk-core-binary-result" else ""))
        stage = owner.removeprefix("sdk-").removesuffix("-result")
        wave = next(row.wave for row in SDK_FAMILY_ROUTES if row.family == stage)
        return dict(outs, state_wave="0", sdk_state_wave=str(wave))
    if step == "retained-device":
        return {}  # no retained Android authority in X4
    if step in ("retained", "discover-parity"):
        return dict(reused="false")
    if step == "native-archive" and env["TARGET"] in ("jvm", "node-js", "node-wasm", "android"):
        return {}
    if step == "cache-policy":
        return dict(write="false")
    outputs = fields(LEAVES.get((owner, step), ""))
    if "GITHUB_OUTPUT" in script:
        outputs.update(dict.fromkeys(re.findall(r"""(?:['"]|^|\\n)([\w-]+)=""", script, re.M), "fixture"))
    return outputs


class Route:
    def __init__(self, docs, *, partial=False, retry=False, pinned10=False):
        self.docs = docs
        self.pinned10 = pinned10
        self.partial = partial
        self.retry = retry
        self.log = []
        self.active = []
        self.steps = []
        self.empty = []

    def value(self, value, ctx, slot):
        if not isinstance(value, str):
            return value

        def expand(m):
            expr = m[1]
            try:
                result = evaluate(expr, ctx)
            except Exception as exc:
                raise AssertionError((self.where, slot, expr)) from exc
            self.log.append((*self.where, slot, expr, scalar(result) != ""))
            if result == "" and slot != "if" and not slot.startswith("outputs."):
                self.empty.append((*self.where, slot, expr, ctx.get("matrix", {}).get("target")))
            return result

        match = EXPRESSION.match(value)
        if match and match.end() == len(value):
            return expand(match)
        result = EXPRESSION.sub(lambda m: scalar(expand(m)), value)
        assert "$" + "{{" not in result, value
        return result

    def mapping(self, obj, ctx, slot):
        return {k: self.value(v, ctx, slot+"."+k) for k, v in obj.items()}

    def enabled(self, obj, ctx):
        test = obj.get("if", "true")
        if test.startswith("$"):
            return self.value(test, ctx, "if")
        try:
            result = evaluate(test, ctx)
        except Exception as exc:
            raise AssertionError((self.where, test)) from exc
        self.log.append((*self.where, "if", test, True))
        return result

    def run_steps(self, owner, obj, ctx):
        ctx = dict(ctx, steps={})
        for n, step in enumerate(obj.get("steps", [])):
            name = step.get("id", "#" + str(n))
            self.where = (ctx["job"]["name"], owner, name)
            outputs = {}
            active = self.enabled(step, ctx)
            if active:
                env = {**ctx["env"], **self.mapping(step.get("env", {}), ctx, "env")}
                supplied = self.mapping(step.get("with", {}), ctx, "with")
                command = self.value(step.get("run", ""), ctx, "run")
                uses = target(step.get("uses", ""))
                self.steps.append((self.where, env, supplied, command))
                if uses in self.docs and uses != "hydrated-evidence-cache":
                    action = self.docs[uses]
                    inputs = arguments(action.get("inputs", {}), {k: scalar(v) for k, v in supplied.items()})
                    nested = self.run_steps(uses, action["runs"], dict(ctx, inputs=inputs, env=env))
                    self.where = (ctx["job"]["name"], uses, "outputs")
                    outputs = self.mapping({k: v["value"] for k, v in action.get("outputs", {}).items()},
                                           nested, "outputs")
                else:
                    outputs = leaf(owner, name, uses, env, ctx["inputs"], supplied.get("script", command))
            if (active and self.retry and step.get("continue-on-error") and
                    uses in ("actions/checkout", "actions/upload-artifact")):
                ctx["steps"][name] = dict(outputs={}, outcome="failure")
            else:
                ctx["steps"][name] = dict(outputs=outputs, outcome="success" if active else "skipped")
        return ctx

    def workflow(self, name, supplied):
        workflow = self.docs[name]
        call = workflow["call"]
        inputs = arguments(call.get("inputs", {}), supplied)
        jobs = workflow["jobs"]
        results = upstream(self.docs) if name == TOP else {}
        order = list(jobs)
        if name == TOP:
            if self.pinned10:
                results["sdk-checkpoint-10"] = dict(result="skipped", outputs={})
                results["sdk-ios-metadata-result"]["outputs"]["sdk_state_wave"] = ""
            order = order[order.index("sdk-core-binary-wave"):order.index("merge-gate")]
            order.insert(order.index("sdk-android-validation-result"), "android-runtime-evidence")
        if name == "reuse-qualification":
            order = ["completed-sdk-checkpoint"]
        repo = dict(full_name="codex-agent-labs/codex-agent", fork=False)
        labels = [dict(name=x) for x in ("merge-ready", "ci:remote-final", "ci:sdk-recovery")]
        event = dict(action="labeled", label=labels[1], pull_request=dict(number=40, labels=labels,
                     draft=False, base=dict(repo=repo), head=dict(repo=repo)))
        for j in order:
            job = jobs[j]
            self.where = (j, name, "job")
            if self.partial and name == TOP and j == "sdk-core-metadata-wave":
                # Lose the preceding reusable workflow after the collector succeeds.
                results["sdk-core-validation-wave"] = dict(result="failure", outputs={})
            if self.partial and name == TOP and j == "sdk-completion":
                results[j] = dict(result="failure", outputs={})
                continue
            names = job.get("needs", [])
            needs = {k: results[k] for k in ([names] if isinstance(names, str) else names)}
            ctx = dict(inputs=inputs, needs=needs,
                       github=dict(event_name="pull_request", repository="codex-agent-labs/codex-agent",
                                   event=event, workspace="/repo", token="token", run_id="105", run_attempt="1"),
                       job=dict(name=j, workflow_file_path=f".github/workflows/{name}.yml",
                                workflow_sha="a"*40, workflow_repository="codex-agent-labs/codex-agent"),
                       runner=dict(temp="/scratch", os="Linux", arch="X64"),
                       secrets=fields("authority_read_token PRODUCT_READ_APP_PRIVATE_KEY REUSE_AUTHORITY_READ_TOKEN"),
                       vars=fields("PRODUCT_READ_APP_ID PRODUCT_READ_INSTALLATION_ID GOOGLE_SERVICE_ACCOUNT "
                                   "GOOGLE_CLOUD_PROJECT GOOGLE_WORKLOAD_IDENTITY_PROVIDER "
                                   "CODEX_AGENT_SDK_RUNTIME_VALIDATION_AUTHORIZATION"))
            if not self.enabled(job, ctx):
                results[j] = dict(result="skipped", outputs={})
                continue
            self.active.append(j)
            outputs = {}
            if "uses" in job:
                passed = self.mapping(job.get("with", {}), ctx, "with")
                outputs = self.workflow(target(job["uses"]), passed)
            else:
                rows = self.value(job.get("strategy", {}).get("matrix", {"include": [{}]}), ctx, "matrix")
                assert rows["include"], j
                for row in rows["include"]:
                    ctx["matrix"] = row
                    self.where = (j, name, "job")
                    ctx["env"] = self.mapping(workflow.get("env", {}), ctx, "env")
                    ctx["env"].update(self.mapping(job.get("env", {}), ctx, "env"))
                    ctx["env"].update(PROOF_WORK="/proof")
                    state = self.run_steps(j, job, ctx)
                    self.where = (j, name, "outputs")
                    outputs = self.mapping(job.get("outputs", {}), state, "outputs")
            results[j] = dict(result="success", outputs=outputs)
            if self.retry and j in ("sdk-core-binary", "sdk-core-validation", "sdk-core-binary-retry-1",
                                    "sdk-core-validation-retry-1"):
                results[j] = dict(result="cancelled", outputs={})
        self.where = (name, name, "exports")
        return self.mapping({k: v["value"] for k, v in call.get("outputs", {}).items()}, dict(jobs=results), "outputs")

    def run(self):
        self.workflow(TOP, dict(sdkRecoveryOnly=True, sdkCheckpoints=True, discoverCompletedParity=True))



def optional(job, owner, step, slot, expr, target, *, pinned10=False):
    """Blanks with an explicit alternative on this particular route."""
    if pinned10:
        if expr in ("needs.sdk-checkpoint-10.outputs.checkpoint", "inputs.sdkCheckpoint",
                    "inputs.sdk-preceding-checkpoint") and job in (
                "sdk-core-binary-wave", "sdk-core-binary", "sdk-collect-11", "sdk-checkpoint-11",
                "completed-sdk-checkpoint", "sdk-core-binary-result"):
            return True
        if job in ("sdk-core-binary-plan", "sdk-core-binary", "sdk-collect-11"):
            if expr in ("fromJSON(inputs.iosMetadataResult).outputs.sdk_state_wave", "inputs.sdk-state-wave"):
                return True
            if expr == "steps.captured.outputs.transport-deferred":
                return True
    if expr in ("inputs.sdk-android-metadata-policy", "inputs.sdk-facade-metadata-policy"):
        return True  # The collector constructs these gates locally.
    if expr == "inputs.plan-directory" or expr == "steps.tooling.outputs.plan-directory":
        return job in ("sdk-collect-11", "sdk-collect-12", "sdk-catalog", "sdk-partial-catalog")
    if owner == "capture-sdk-tooling":
        return expr == "inputs.plan-id"  # the caller downloads its own plan
    if owner == "restore-reuse-qualification":
        return expr in {"inputs." + key for key in (
            "artifact-id", "artifact-sha256", "run-id", "run-attempt", "issuer-sha", "source-sha")}
    if owner == "capture-runtime-state":
        return expr in {"inputs." + key for key in (
            "continuation", "preflight-wave", "sdk-metadata-component", "preparation-artifact-id",
            "preparation-artifact-sha256", "preparation-phase", "preparation-sdk-state-wave",
            "component", "phase", "target", "build-key")} or (
            expr == "inputs.sdk-family" and job in ("sdk-catalog", "sdk-partial-catalog", "sdk-parity"))
    if owner == "collect-runtime-wave":
        wave = int(job.rsplit("-", 1)[1])
        return {
            "steps.captured.outputs.input-root": wave in (11, 12, 18),
            "steps.captured.outputs.transport-deferred": wave not in (11, 12, 18),
            "inputs.core-metadata-replay": wave < 15,
            "inputs.core-metadata-caller": wave != 14,
        }.get(expr, False)
    if slot in ("with.native-compiler-archive", "env.NATIVE_COMPILER_ARCHIVE"):
        return target in ("android", "jvm", "node-js", "node-wasm")
    if owner in ("sdk-core-maven-worker", "sdk-android-maven-worker"):
        if owner == "sdk-core-maven-worker" and expr == "inputs.android-runtime-archive":
            return True
        if job == "sdk-core-package" and step == "prepared":
            # Current binary context JSON is supplied, without historical file paths.
            return expr in ("inputs.binary-contract-evidence", "inputs.binary-original-context")
        if job.startswith("sdk-core-binary") or job == "sdk-android-binary":
            if slot in ("env.PREPARED_POLICY_SHA256", "env.SELECTED_STATE"):
                return True
            if slot.startswith(("env.BINARY_", "env.SDK_INPUTS_", "env.CORE14_")):
                return True  # Package inputs have no meaning for the binary worker.
    if owner in ("sdk-android-core14-caller", "sdk-android-maven-worker"):
        return expr.startswith(("inputs.reused-", "inputs.core14-reused-")) or (
            owner == "sdk-android-core14-caller" and expr == "inputs.android-runtime-archive")
    if owner in ("firebase-arm64-runtime", "attach-evidence"):
        return slot == "with.name" and expr.startswith(("!inputs.planArtifactId ", "!inputs.artifactId "))
    if owner == "android-sdk-apk":
        return slot == "with.path" and expr.startswith("steps.upload.outcome != 'success'")
    return expr in ("inputs.cache-encryption-key", "inputs.reuseQualification")


class RecoveryWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = documents()

    def test_recovery_consumers(self):
        for mode in ({}, {"retry": True}, {"pinned10": True}, {"partial": True}):
            with self.subTest(mode=mode):
                route = Route(self.docs, **mode)
                route.run()
                unexpected = {row for row in route.empty if not optional(*row, pinned10=route.pinned10)}
                self.assertFalse(unexpected, sorted(unexpected, key=str))
                if route.partial:
                    self.assertIn("sdk-partial-catalog", route.active)
                    self.assertNotIn("sdk-catalog", route.active)
                    self.assertNotIn("sdk-parity", route.active)
                    continue
                self.assertEqual(3, route.active.count("completed-sdk-checkpoint"))
                for name in ("sdk-core-binary", "sdk-core-package", "sdk-core-validation", "sdk-core-metadata",
                             "sdk-android-binary", "sdk-android-package", "android-sdk-apk", "firebase-arm64-runtime",
                             "attach-evidence", "sdk-android-validation", "sdk-android-metadata", "sdk-completion"):
                    self.assertIn(name, route.active)
                self.assertIn("sdk-catalog", route.active)
                self.assertEqual(2, route.active.count("sdk-parity"))
                for worker in ("sdk-core-binary", "sdk-core-validation"):
                    for n in (1, 2):
                        for role in ("lost", "retry"):
                            self.assertEqual(route.retry, f"{worker}-{role}-{n}" in route.active)
                steps = {where: env for where, env, _, _ in route.steps}
                for wave in range(11, 19):
                    where = (f"sdk-collect-{wave}", "collect-runtime-wave")
                    collect = steps[(*where, "collect")]
                    routing = steps[(*where, "routing")]
                    self.assertEqual("" if route.pinned10 and wave == 11 else str(wave - 1), collect["SDK_STATE_WAVE"])
                    self.assertEqual(wave in ((12, 18) if route.pinned10 else (11, 12, 18)),
                                     collect["CAPTURE_DEFERRED"] == "true")
                    self.assertEqual(collect["PLAN_DIRECTORY"] + "/impact-plan.json", routing["PLAN_PATH"])
                    self.assertEqual(str(wave), routing["SDK_STATE_WAVE"])
                targets = [env["TARGET"] for (_, owner, step), env, _, _ in route.steps
                           if owner == "sdk-core-validation-worker" and step == "identity"]
                self.assertEqual(11, len(set(targets)))
                self.assertEqual(33 if route.retry else 11, len(targets))

    def test_deferred_capture_exports_no_plan(self):
        from copy import deepcopy
        docs = deepcopy(self.docs)
        routing, = [s for s in docs["collect-runtime-wave"]["runs"]["steps"] if s.get("id") == "routing"]
        routing["env"]["PLAN_PATH"] = "$" + "{{ steps.captured.outputs.plan-path }}"
        route = Route(docs)
        route.run()
        self.assertEqual({"sdk-collect-11", "sdk-collect-12", "sdk-collect-18"},
                         {job for job, _, step, key, _, _ in route.empty
                          if step == "routing" and key == "env.PLAN_PATH"})


    def test_standalone_python_heredocs_bind_their_own_names(self):
        import builtins
        import symtable
        import textwrap

        def referenced(scope):
            names = {s.get_name() for s in scope.get_symbols() if s.is_referenced() and s.is_global()}
            for child in scope.get_children():
                names.update(referenced(child))
            return names

        count = 0
        for path in (ROOT / ".github").rglob("*.yml"):
            text = path.read_text()
            for block in re.finditer(r"""<<-?\s*['"]?(PY\w*)['"]?\s*\n(.*?)\n\s*\1(?=\s|$)""", text, re.S):
                count += 1
                with self.subTest(path=path.name, line=text.count("\n", 0, block.start()) + 1):
                    table = symtable.symtable(textwrap.dedent(block[2]), str(path), "exec")
                    defined = {s.get_name() for s in table.get_symbols()
                               if s.is_assigned() or s.is_imported() or s.is_namespace()}
                    self.assertFalse(referenced(table) - defined - set(dir(builtins)) - {"__file__", "__annotations__"})
        self.assertGreater(count, 0)
