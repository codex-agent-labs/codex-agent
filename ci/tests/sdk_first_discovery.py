"""Plan-time discovery of a first SDK extension. Git, API and native proof intake are fixtures."""
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import completed_sdk_reuse as c
import product_reuse as p
import reuse_qualification as native
from products.inventory import canonical_json_bytes as canon, sha256_bytes as digest


def check_discovery(spec, owner, producer, *, runtime_pin, root, proof):
    """Run the --sdk-historical-checkpoint auto entry and preserve the original pin on a miss."""
    pin = owner["bootstrap"]
    if spec["parent"] != owner["parent"] or spec["parentProofSha256"] != owner["parentProofSha256"]:
        raise ValueError("First extension parent changed")
    if proof is not None and (digest(canon(proof)) != owner["bootstrapProofSha256"]
                              or proof["specSha256"] != digest(canon(spec))):
        raise ValueError("First extension subject or specification changed")
    history = {"schemaVersion": 1, "kind": "sdk-checkpoint-history", "consumerCommit": producer["commit"],
               "currentOwner": owner, "historicalPolicies": []}
    policy = dict(runtime_pin, schemaVersion=1, kind="completed-frozen-reuse",
                  consumerCommit=producer["commit"], verifierPolicySha256=digest(b"current verifier"),
                  sdkCompletion=pin)
    plan = {key: producer[key] for key in ("repository", "event", "pullRequest")}
    plan.update(validationCommit=producer["commit"], validationTree=producer["tree"], remoteBuildAuthorized=True)
    env = dict(GITHUB_REPOSITORY=native.REPOSITORY, GITHUB_EVENT_NAME="pull_request",
               GITHUB_REF=f"refs/pull/{producer['pullRequest']}/merge", GITHUB_SHA=producer["commit"],
               GITHUB_RUN_ID=str(producer["runId"]), GITHUB_RUN_ATTEMPT=str(producer["runAttempt"]),
               GITHUB_JOB="plan", GITHUB_TOKEN="synthetic")
    candidates = [{"expired": False, "name": f"sdk-completed-checkpoint-14-{producer['runId']-1}-1-state-77"}]
    baseline = c.checkpoint_bootstrap_phases
    retained = {}

    def record(*args):
        retained.update(baseline(*args))
        return retained

    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder).resolve()
        source = Path(root or tmp).resolve(strict=True)
        (tmp/"history").write_bytes(canon(history))
        (tmp/"plan").write_bytes(canon(plan))
        current = dict(policy, sdkCheckpointHistory=dict(path=str(tmp/"history"), sha256=digest(canon(history))))
        (tmp/"policy").write_bytes(canon(current))
        with patch.dict(os.environ, env, clear=True), \
                patch.object(p, "_validate_plan", return_value=plan), \
                patch.object(native, "_ensure_native_issuer_commit"), \
                patch.object(native, "_sdk_completed_spec_path", return_value="first.json"), \
                patch("products.inventory.git_regular_blob_bytes", return_value=canon(spec)) as read, \
                patch.object(c, "_inventory_revision", return_value=spec["source"]["inventoryCommit"]), \
                patch("products.inventory.tree_entries", return_value=()), \
                patch.object(c, "checkpoint_bootstrap_phases", side_effect=record) as lookup, \
                patch.object(native, "fetch_completed_frozen") as gate, \
                patch.object(c, "historical_checkpoint_consumer", side_effect=AssertionError("unexpected witness")):
            cap = gate.return_value
            gate.return_value = (cap, {})
            with native.completed_frozen_options(dict(plan=tmp/"plan", repository_root=source,
                    completed_frozen_policy=tmp/"policy", sdk_historical_checkpoint="auto"),
                    _artifact_listing=lambda url, token: candidates) as opts:
                if opts["completed_frozen"] is not cap:
                    raise AssertionError("Native bootstrap was not selected")
            lookup.assert_called_once_with(pin, source, producer["commit"], "synthetic")
            read.assert_called_once_with(source, pin["signerCommit"], "first.json", max_bytes=c.LIMIT)
            gate.assert_called_once()
            args = gate.call_args.kwargs
            if args["sdk_completion"] != pin or "_checkpoint" in args:
                raise AssertionError("Discovery substituted a historical checkpoint")
            cap.check_consumer.assert_called_once_with(dict(kind="ci", producer=producer))
    expected = {c._identity(row): {k: row[k] for k in c.IDENTITY + c.OBJECT} for row in spec["completedPhases"]}
    if not expected or retained != expected:
        raise AssertionError("Discovery did not preserve the extension tuples")
    selector = dict(kind="existing-sdk-completion", native=pin, subjectSha256=owner["bootstrapProofSha256"])
    if c.checkpoint_selection(owner, selector) is not None:
        raise AssertionError("Existing completion became a fresh checkpoint")
    return history, policy, retained, selector
