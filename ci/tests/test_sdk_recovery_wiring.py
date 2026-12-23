"""Offline SDK recovery data flow, from the X4 frontier through parity.

Evaluate the expressions used by this route, including nested local actions.
Leaf commands and services have explicit output contracts. A missing output
is empty, just as on Actions. Route evaluates expressions only. Dedicated tests also exercise isolated argument and selector logic.
"""
import itertools
import json
from pathlib import Path
import re
import subprocess
import unittest

from sdk_phase import SDK_FAMILY_INSTANCES, SDK_FAMILY_ROUTES
from sdk_workflow import _matrix_from_plans
from ci.tests.shared_check import expand

ROOT = Path(__file__).resolve().parents[2]
TOP = "product-validation"


def load_documents(paths):
    try:
        import yaml
    except ImportError:
        # macOS ships Psych. Use the safe loader with anchor support.
        raw = subprocess.check_output(["ruby", "-ryaml", "-rjson", "-e",
            "puts JSON.generate(ARGV.map { |f| YAML.safe_load(File.read(f), aliases: true) })", *paths])
        values = json.loads(raw)
    else:
        values = [yaml.safe_load(p.read_text()) for p in paths]
    for value in values:
        for job in (value.get("jobs") or {}).values():
            if isinstance(job.get("if"), str):  # These simulators supply the three terms, not plan's result.
                job["if"] = expand(job["if"])
    return values


def documents():
    workflows = ROOT / ".github/workflows"
    paths = [workflows / (name + ".yml") for name in (
        TOP, "android-runtime-evidence", "reuse-qualification", "sdk-binding-parity")]
    paths += list(workflows.glob("sdk-core-*.yml")) + list(workflows.glob("sdk-android-*.yml"))
    actions = ROOT / ".github/actions"
    paths += list(actions.rglob("action.yml"))
    values = load_documents(paths)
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
                "startswith": lambda value, prefix: value.lower().startswith(prefix.lower()),  # GitHub ignores case.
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
    ("firebase-arm64-runtime", "claim"): "matrix-id",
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
        if owner == "sdk-core-metadata-result":
            selector = json.loads(env["RESULTS"])["sdk-checkpoint-14"]
            if scalar(env.get("IGNORE_RETAINED_C14")) == "true":
                assert selector["result"] == "success"
                outs["checkpoint"] = ""
            else:
                assert (selector["result"] == "success") == (scalar(env["SDK_CHECKPOINTS"]) == "true")
                outs["checkpoint"] = selector["outputs"].get("checkpoint", "")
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


class Interrupted(Exception):
    """Stop the first pass before the failing job can publish any outputs."""


class Route:
    def __init__(self, docs, *, partial=False, retry=False, pinned10=False, no14=False,
                 enabled14=True, stop=None, carried=None, head_ref="ordinary"):
        self.head_ref = head_ref
        self.no14 = no14 or not enabled14
        self.enabled14, self.unavailable = enabled14, no14
        self.stop, self.carried, self.finished = stop, carried or {}, {}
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
            if name != "reuse-qualification" and (name, j) in self.carried:
                results[j] = self.carried[name, j]
                continue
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
                       github=dict(event_name="pull_request", head_ref=self.head_ref, repository="codex-agent-labs/codex-agent",
                                   event=event, workspace="/repo", token="token", run_id="105", run_attempt="2" if self.retry or self.carried else "1"),
                       job=dict(name=j, workflow_file_path=f".github/workflows/{name}.yml",
                                workflow_sha="a"*40, workflow_repository="codex-agent-labs/codex-agent"),
                       runner=dict(temp="/scratch", os="Linux", arch="X64"),
                       secrets=fields("authority_read_token PRODUCT_READ_APP_PRIVATE_KEY REUSE_AUTHORITY_READ_TOKEN"),
                       vars=fields("PRODUCT_READ_APP_ID PRODUCT_READ_INSTALLATION_ID GOOGLE_SERVICE_ACCOUNT "
                                   "GOOGLE_CLOUD_PROJECT GOOGLE_WORKLOAD_IDENTITY_PROVIDER "
                                   "FIREBASE_PROOFS FIREBASE_SUBMISSION_ENABLED FIREBASE_CANARY_PROOF "
                                   "CODEX_AGENT_SDK_RUNTIME_VALIDATION_AUTHORIZATION"))
            if self.enabled14:
                ctx["vars"]["SDK_CHECKPOINT_14_ENABLED"] = "true"
            if self.unavailable:
                ctx["vars"]["SDK_CHECKPOINT_14_UNAVAILABLE"] = "true"
            if not self.enabled(job, ctx):
                results[j] = dict(result="skipped", outputs={})
                continue
            self.active.append(j)
            outputs = {}
            if "uses" in job:
                if self.stop == j:
                    raise Interrupted(j)
                passed = self.mapping(job.get("with", {}), ctx, "with")
                outputs = self.workflow(target(job["uses"]), passed)
            else:
                rows = self.value(job.get("strategy", {}).get("matrix", {"include": [{}]}), ctx, "matrix")
                assert rows["include"], j
                for row in rows["include"]:
                    ctx["matrix"] = row
                    self.where = (j, name, "job")
                    if j in ("sdk-android-binary", "sdk-android-package"):
                        display = self.value(job["name"], ctx, "name")
                        assert display == j + "-android", (j, display)
                    ctx["env"] = self.mapping(workflow.get("env", {}), ctx, "env")
                    ctx["env"].update(self.mapping(job.get("env", {}), ctx, "env"))
                    ctx["env"].update(PROOF_WORK="/proof")
                    state = self.run_steps(j, job, ctx)
                    self.where = (j, name, "outputs")
                    outputs = self.mapping(job.get("outputs", {}), state, "outputs")
            if self.stop == j:
                raise Interrupted(j)
            results[j] = dict(result="success", outputs=outputs)
            self.finished[name, j] = results[j]
            if self.retry and j in ("sdk-core-binary", "sdk-core-validation", "sdk-core-binary-retry-1",
                                    "sdk-core-validation-retry-1"):
                results[j] = dict(result="cancelled", outputs={})
        self.where = (name, name, "exports")
        return self.mapping({k: v["value"] for k, v in call.get("outputs", {}).items()}, dict(jobs=results), "outputs")

    def run(self):
        self.workflow(TOP, dict(sdkRecoveryOnly=True, sdkCheckpoints=True, discoverCompletedParity=True))



def optional(job, owner, step, slot, expr, target, *, pinned10=False, no14=False):
    """Blanks with an explicit alternative on this particular route."""
    if job == "completed-sdk-checkpoint" and expr == "inputs.sdk-preceding-checkpoint":
        return True  # Explicit empty bootstrap at 14. Order and nonempty parents checked below.
    if no14 and expr == "vars.SDK_CHECKPOINT_14_UNAVAILABLE != 'true' && fromJSON(inputs.metadataWave).outputs.checkpoint || ''":
        return job in ("sdk-android-binary", "sdk-android-package", "sdk-collect-15",
                       "sdk-collect-16", "sdk-collect-17")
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
        deferred = wave in (11, 12, 18) or (15 <= wave <= 17 and not no14)
        return {
            "steps.captured.outputs.input-root": deferred,
            "steps.captured.outputs.transport-deferred": not deferred,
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
    if owner == "android-sdk-apk":
        return slot == "with.path" and expr.startswith("steps.upload.outcome != 'success'")
    return expr in ("inputs.cache-encryption-key", "inputs.reuseQualification")


# A product republished under a new pull request needs a new branch: GitHub links the runs of a
# branch to every open pull request on it, so the failed runs of the earlier one would count as its own.
PRODUCT_BRANCHES = ("phase95/6-products", "phase95/6-products-2")


class RecoveryWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = documents()

    def test_exact_product_export_before_maven(self):
        for branch, retry in itertools.product(PRODUCT_BRANCHES, (False, True)):
            route = Route(self.docs, enabled14=False, head_ref=branch, retry=retry,
                          stop="sdk-completion")
            with self.assertRaises(Interrupted):
                route.run()
            self.assertIn("sdk-collect-14", route.active)
            self.assertNotIn("sdk-checkpoint-14", route.active)
            self.assertFalse(any(job.startswith("sdk-android-") for job in route.active))
            env = next(env for (job, owner, step), env, _, _ in route.steps
                       if (job, owner, step) == ("sdk-collect-14", "collect-runtime-wave", "collect"))
            self.assertEqual("true", env["CHECKPOINT_CONTROLS"])
            _, env, _, script = next(row for row in route.steps if row[0][-1] == "export108")
            self.assertEqual("exported", env["CORE_ROUTE"])
            for state, rc in [("exported", 78), ("", 1), ("unknown", 1), ("retained", 1)]:
                run = subprocess.run(["bash", "-e", "-c", script], env={"CORE_ROUTE": state},
                                     capture_output=True, text=True)
                self.assertEqual(rc, run.returncode)
                self.assertEqual(rc == 78, "CORE_108_EXPORTED" in run.stdout)

    def test_product_rules_cover_every_product_branch_only(self):
        rules = [line for path in (ROOT / ".github").rglob("*.yml") for line in path.read_text().splitlines()
                 if "phase95/" in line]
        self.assertEqual(4, len(rules))
        for line in rules:
            self.assertEqual(1, line.count("startsWith(github.head_ref, 'phase95/6-products')"), line)
            self.assertEqual(1, line.count("phase95/"), line)
        for branch in PRODUCT_BRANCHES + ("phase95/18-control", "phase95/60-products", "main", ""):
            self.assertEqual(branch in PRODUCT_BRANCHES,
                             evaluate("startsWith(github.head_ref, 'phase95/6-products')",
                                      dict(github=dict(head_ref=branch))), branch)

    def test_android_needs_positive_retained_result_on_product_branch(self):
        job = self.docs["sdk-core-metadata-validation"]["jobs"]["sdk-core-metadata-result"]
        expr = EXPRESSION.fullmatch(job["outputs"]["android_route"].strip())[1]
        rows = {name: dict(result="skipped", outputs={}) for name in job["needs"]}
        plan = rows["sdk-core-metadata-plan"]
        plan.update(result="success", outputs=dict(sdk_workers_required="false"))
        self.assertEqual("retained", evaluate(expr, dict(needs=rows)))
        for row in rows.values():
            old = row["result"]
            for result in ("cancelled", "failure"):
                row["result"] = result
                self.assertNotEqual("retained", evaluate(expr, dict(needs=rows)))
            row["result"] = old
        for required in ("true", ""):
            plan["outputs"]["sdk_workers_required"] = required
            self.assertEqual("blocked", evaluate(expr, dict(needs=rows)))
        for branch, flag in itertools.product(PRODUCT_BRANCHES, (True, False)):
            route = Route(self.docs, enabled14=flag, head_ref=branch)
            prior = ("sdk-core-metadata-validation", "sdk-core-metadata-plan")
            route.carried[prior] = dict(result="success", outputs=dict(sdk_workers_required="false"))
            route.run()
            self.assertNotIn("sdk-collect-14", route.active)
            self.assertNotIn("sdk-checkpoint-14", route.active)
            self.assertIn("sdk-android-binary", route.active)
            self.assertIn("sdk-android-package", route.active)
            self.assertNotIn("export108", [row[0][-1] for row in route.steps])

    def test_recovery_consumers(self):
        for mode in ({}, {"retry": True}, {"pinned10": True}, {"partial": True}, {"no14": True}, {"retry": True, "no14": True}):
            with self.subTest(mode=mode):
                route = Route(self.docs, **mode)
                route.run()
                unexpected = {row for row in route.empty if not optional(*row, pinned10=route.pinned10, no14=route.no14)}
                self.assertFalse(unexpected, sorted(unexpected, key=str))
                if route.partial:
                    self.assertIn("sdk-partial-catalog", route.active)
                    self.assertNotIn("sdk-catalog", route.active)
                    self.assertNotIn("sdk-parity", route.active)
                    continue
                self.assertEqual(3 if route.no14 else 4, route.active.count("completed-sdk-checkpoint"))
                self.assertEqual(not route.no14, "sdk-checkpoint-14" in route.active)
                issuers = [env["SDK_PRECEDING_CHECKPOINT"] for (j, _, step), env, _, _ in route.steps
                           if j == "completed-sdk-checkpoint" and step == "issue"]
                self.assertEqual((["" if route.pinned10 else "10"] + ([] if route.no14 else [""])
                                 + ["auto", "fixture"]), issuers)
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
                    deferred = {12, 18} | (set() if route.pinned10 else {11}) | (set() if route.no14 else {15, 16, 17})
                    if wave == 14:
                        # Issuance may be unavailable after opting in. The independently
                        # verifiable collector controls must survive in that case.
                        self.assertEqual(scalar(route.enabled14), collect["CHECKPOINT_CONTROLS"])
                    if 15 <= wave <= 17:
                        self.assertEqual("" if route.no14 else "fixture", collect["CODEX_AGENT_SDK_CHECKPOINT"])
                    self.assertEqual(wave in deferred,
                                     collect["CAPTURE_DEFERRED"] == "true")
                    self.assertEqual(collect["PLAN_DIRECTORY"] + "/impact-plan.json", routing["PLAN_PATH"])
                    self.assertEqual(str(wave), routing["SDK_STATE_WAVE"])
                for worker, phase in (("sdk-android-binary", "binary"), ("sdk-android-package", "package")):
                    selected = [k for k in steps if k[0] == k[1] == worker]
                    self.assertEqual(route.no14, (worker, worker, "core14") in selected)
                    self.assertEqual(route.no14, (worker, worker, "native-archives") in selected)
                    self.assertEqual(route.no14, (worker, worker, phase) in selected)
                    self.assertEqual(not route.no14, (worker, worker, "qualified") in selected)
                    self.assertEqual("" if route.no14 else "fixture", steps[(worker, worker,
                        phase if route.no14 else "qualified")]["CODEX_AGENT_SDK_CHECKPOINT"])
                targets = [env["TARGET"] for (_, owner, step), env, _, _ in route.steps
                           if owner == "sdk-core-validation-worker" and step == "identity"]
                self.assertEqual(11, len(set(targets)))
                self.assertEqual(33 if route.retry else 11, len(targets))

    def test_core14_rerun_ignores_carried_selector_only_on_explicit_override(self):
        for fault in ("sdk-checkpoint-14", "sdk-core-metadata-result", "sdk-android-binary", "sdk-collect-16"):
            first = Route(self.docs, stop=fault)
            with self.assertRaisesRegex(Interrupted, fault):
                first.run()
            # Upstream actions never see the second variable value. In particular
            # metadataWave can still contain the successful attempt-one selector.
            self.assertIn(("sdk-core-metadata-validation", "sdk-collect-14"), first.finished)
            if fault in ("sdk-android-binary", "sdk-collect-16"):
                self.assertEqual("fixture", first.finished[TOP, "sdk-core-metadata-wave"]["outputs"]["checkpoint"])
            if fault == "sdk-collect-16":
                self.assertIn(("sdk-android-package-validation", "sdk-android-package"), first.finished)
            from copy import deepcopy
            frozen = deepcopy(first.finished)
            for override in (True, False):
                with self.subTest(fault=fault, override=override):
                    second = Route(self.docs, no14=override, carried=first.finished)
                    second.run()
                    self.assertEqual(frozen, first.finished)
                    self.assertNotIn("sdk-collect-14", second.active)
                    self.assertEqual(fault == "sdk-checkpoint-14" and not override, "sdk-checkpoint-14" in second.active)
                    steps = {where: env for where, env, _, _ in second.steps}
                    for role in ("sdk-android-binary", "sdk-android-package"):
                        if fault == "sdk-collect-16":
                            self.assertNotIn(role, second.active)
                            continue
                        self.assertEqual(override, (role, role, "core14") in steps)
                        self.assertEqual(not override, (role, role, "qualified") in steps)
                    for w in range(16 if fault == "sdk-collect-16" else 15, 18):
                        step = steps[f"sdk-collect-{w}", "collect-runtime-wave", "collect"]
                        self.assertEqual("" if override else "fixture", step["CODEX_AGENT_SDK_CHECKPOINT"])
                        self.assertEqual(not override, step["CAPTURE_DEFERRED"] == "true")
                        if override:
                            self.assertTrue(step["CORE_METADATA_REPLAY"])
                    for final in ("sdk-collect-18", "sdk-completion", "sdk-catalog", "sdk-parity"):
                        self.assertIn(final, second.active)

    def test_core14_missing_opt_in_runs_the_complete_reader(self):
        route = Route(self.docs, enabled14=False)
        route.run()
        self.assertNotIn("sdk-checkpoint-14", route.active)
        controls = [env["CHECKPOINT_CONTROLS"] for where, env, *_ in route.steps
                    if where == ("sdk-collect-14", "collect-runtime-wave", "collect")]
        self.assertEqual(["false"], controls)
        steps = {where for where, *_ in route.steps}
        for family in ("binary", "package"):
            worker = "sdk-android-" + family
            self.assertIn((worker, worker, "core14"), steps)
            self.assertNotIn((worker, worker, "qualified"), steps)

    def test_deferred_capture_exports_no_plan(self):
        from copy import deepcopy
        docs = deepcopy(self.docs)
        routing, = [s for s in docs["collect-runtime-wave"]["runs"]["steps"] if s.get("id") == "routing"]
        routing["env"]["PLAN_PATH"] = "$" + "{{ steps.captured.outputs.plan-path }}"
        route = Route(docs)
        route.run()
        self.assertEqual({"sdk-collect-11", "sdk-collect-12", "sdk-collect-15", "sdk-collect-16", "sdk-collect-17", "sdk-collect-18"},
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

    def test_exact_checkpoint_capture_and_collection_argv(self):
        # Exercise only these argument builders, in empty temporary directories.
        # Replace Python services with a recording shell function. Require the exact selector.
        import tempfile
        for disabled in (False, True):
            route = Route(self.docs, no14=disabled)
            route.run()
            expected = {"sdk-collect-15", "sdk-collect-16", "sdk-collect-17"}
            if not disabled:
                expected.update({"sdk-android-binary", "sdk-android-package"})
            checked = set()
            for (name, owner, step), env, inputs, _ in route.steps:
                if name not in expected or (owner, step) not in {
                        ("capture-runtime-state", "capture"), ("collect-runtime-wave", "collect")}:
                    continue
                with self.subTest(disabled=disabled, job=name, step=step), tempfile.TemporaryDirectory() as d:
                    script = 'python3() { printf "%s\\n" "$@"; }\n' + inputs["script"]
                    output = Path(d) / "output"
                    selector = '{"kind":"sdk-checkpoint","source":"literal ; $(false)"}'
                    values = {k: scalar(v) for k,v in env.items()}
                    values.update(GITHUB_JOB=name, GITHUB_OUTPUT=str(output), GITHUB_WORKSPACE=d,
                                  CODEX_AGENT_COMPLETED_REUSE_POLICY="/policy",
                                  CODEX_AGENT_CHECKPOINT_OWNER_POLICY="/owner")
                    self.assertEqual(not disabled, bool(values["CODEX_AGENT_SDK_CHECKPOINT"]))
                    if not disabled:
                        values["CODEX_AGENT_SDK_CHECKPOINT"] = selector

                    def invoke(**changed):
                        return subprocess.run(["bash", "-c", script], cwd=d, capture_output=True, text=True,
                                              env={**values, **changed})
                    r = invoke()
                    self.assertEqual(0, r.returncode, r.stderr)
                    checked.add((name,step))
                    argv = r.stdout.splitlines()
                    if disabled:
                        self.assertNotIn("--sdk-checkpoint", argv)
                        self.assertNotIn("--sdk-checkpoint-owner", argv)
                        if step == "collect":
                            self.assertIn("--core-metadata-replay", argv)
                            self.assertIn("--input-root", argv)
                        continue
                    self.assertNotEqual(0, invoke(GITHUB_JOB="other").returncode)
                    # No-work collectors forward their input locator unchanged.
                    # The last state may still be 14 when the binary or package is retained.
                    limit = {"sdk-android-binary": 15, "sdk-android-package": 16}.get(name)
                    if limit is None:
                        limit = int(name.rsplit("-", 1)[1])
                    for prior in range(13, limit + 1):
                        self.assertEqual(14 <= prior < limit,
                                         invoke(SDK_STATE_WAVE=str(prior),
                                                GITHUB_OUTPUT=str(Path(d) / "probe")).returncode == 0, (name, prior))
                    self.assertNotEqual(0, invoke(CODEX_AGENT_CHECKPOINT_OWNER_POLICY="").returncode)
                    if step == "capture" and name.startswith("sdk-collect-"):
                        self.assertEqual([], argv)
                        self.assertEqual("transport_deferred=true\n", output.read_text())
                    else:
                        self.assertEqual(1, argv.count("--sdk-checkpoint"))
                        self.assertEqual(selector, argv[argv.index("--sdk-checkpoint")+1])
                        self.assertEqual("/owner", argv[argv.index("--sdk-checkpoint-owner")+1])
                        self.assertNotIn("--core-metadata-replay", argv)
                        if step == "collect":
                            self.assertIn("--capture-plan", argv)
                            self.assertNotIn("--input-root", argv)
            self.assertEqual({(name, "capture") for name in expected} |
                             {(name,"collect") for name in expected if name.startswith("sdk-collect-")}, checked)

    def test_package_policy_and_executor_use_the_same_checkpoint(self):
        import tempfile
        route = Route(self.docs)
        route.run()
        seen = set()
        for (job, owner, step), env, inputs, command in route.steps:
            if job != "sdk-android-package" or owner != job or step not in ("policy", "qualified"):
                continue
            with self.subTest(step=step), tempfile.TemporaryDirectory() as d:
                selector = '{"kind":"sdk-checkpoint","source":"literal ; $(false)"}'
                self.assertEqual("fixture", env["CODEX_AGENT_SDK_CHECKPOINT"])
                values = {k: scalar(v) for k, v in env.items()}
                values.update(GITHUB_OUTPUT=d + "/out", GITHUB_WORKSPACE=d, RUNNER_TEMP=d,
                              CODEX_AGENT_COMPLETED_REUSE_POLICY="/policy", CODEX_AGENT_SDK_CHECKPOINT=selector,
                              CODEX_AGENT_CHECKPOINT_OWNER_POLICY="/owner")
                script = 'python3() { printf "%s\\n" "$@"; }\n' + inputs.get("script", command)
                run = subprocess.run(["bash", "-c", script], cwd=d, capture_output=True, text=True, env=values)
                self.assertEqual(0, run.returncode, run.stderr)
                argv = run.stdout.splitlines()
                self.assertIn("ci.sdk_android_package_policy" if step == "policy" else "maven-package", argv)
                for flag, value in (("--sdk-checkpoint-owner", "/owner"), ("--sdk-checkpoint", selector),
                                    ("--completed-frozen-policy", "/policy")):
                    self.assertEqual(1, argv.count(flag))
                    self.assertEqual(value, argv[argv.index(flag) + 1])
                seen.add(step)
        self.assertEqual(seen, {"policy", "qualified"})

    def test_exact_checkpoint14_selector_script(self):
        import os, tempfile, textwrap
        from unittest.mock import patch
        from ci.tests.test_sdk_native_continuation import needs_for, locator, job
        result = self.docs["sdk-core-metadata-validation"]["jobs"]["sdk-core-metadata-result"]
        body = next(step["run"] for step in result["steps"] if step.get("id") == "result")
        code = textwrap.dedent(body.split("<<'PY'\n", 1)[1].rsplit("\nPY",1)[0])
        for required, enabled, status, selector, ok, *override in (
            (True, True, "success", "signed14", True),
            (True, True, "success", "", False),
            (True, True, "failure", "signed14", False),
            (True, True, "cancelled", "", False),
            (True, True, "skipped", "", False),
            (False, True, "skipped", "", True),
            (True, False, "skipped", "", True),
            (True, False, "failure", "", False),
            (True, False, "success", "signed14", False),
            (True, False, "success", "signed14", True, True),
            (True, False, "success", "", True, True),
            (True, False, "failure", "", False, True),
            (True, False, "cancelled", "", False, True),
            (False, False, "success", "signed14", False, True),
        ):
            needs = needs_for("core-metadata", required=required, state=locator("13","0"))
            validation = needs.pop("sdk-core-validation-wave")
            needs["sdk-checkpoint-14"] = job(status, checkpoint=selector)
            with self.subTest(status=status, selector=selector, required=required, enabled=enabled), tempfile.TemporaryDirectory() as d:
                output = Path(d) / "output"
                with patch.dict(os.environ, {"RESULTS": json.dumps(needs), "VALIDATION_RESULT": json.dumps(validation),
                                             "IGNORE_RETAINED_C14": scalar(bool(override)),
                                             "SDK_CHECKPOINTS": scalar(enabled), "GITHUB_OUTPUT": str(output)}, clear=True):
                    if not ok:
                        with self.assertRaises(ValueError):
                            exec(compile(code, "sdk-core-metadata-result", "exec"), {})
                        self.assertFalse(output.exists())
                        continue
                    exec(compile(code, "sdk-core-metadata-result", "exec"), {})
                    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
                    self.assertEqual("" if override else selector, outputs.get("checkpoint",""))
                    self.assertEqual("14" if required else "13", outputs["sdk_state_wave"])
