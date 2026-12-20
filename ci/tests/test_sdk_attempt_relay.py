"""Partial reruns keep the true issuer and collector even under projected job IDs."""
from copy import deepcopy
import json
import os
import unittest
from unittest.mock import patch

import reuse_qualification as native
from ci import sdk_native_continuation as route
from ci.tests import test_sdk_checkpoint_entry, test_sdk_checkpoint_consumer, test_product_routing


class RelayTest(unittest.TestCase):
    def fixture(self, kind):
        f = kind()
        f.setUp()
        self.addCleanup(f.doCleanups)
        return f

    def test_new_issuer_keeps_the_old_collector(self):
        entry = self.fixture(test_sdk_checkpoint_entry.SdkCheckpointEntryTest)
        attempt = int(entry.env['GITHUB_RUN_ATTEMPT']) + 1
        work = entry.issue(environment=dict(entry.env, GITHUB_RUN_ATTEMPT=str(attempt)))
        result = native.sdk_checkpoint_job_output(work, '321', 'a'*64, str(entry.output))
        self.assertEqual(attempt, entry.core.call_args.kwargs['issuer_attempt'])
        self.assertEqual(attempt, result['native']['runAttempt'])
        self.assertEqual(attempt - 1, result['source']['producer']['runAttempt'])

    def test_select_retained_sdk_hints_only(self):
        f = self.fixture(test_product_routing.ProductRoutingTest)
        value = route.bind(f.decisions, f.locator, f.expected)
        live = dict(f.expected, runAttempt=2)
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT='2', GITHUB_RUN_ID='7',
                        GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/31/merge',
                        GITHUB_SHA=f.producer['commit'], GITHUB_REPOSITORY=native.REPOSITORY):
            self.assertTrue(route.select(value, f.locator, live, family='javascript')['sdk_workers_required'])
            with self.assertRaises(ValueError):
                route.select(value, f.locator, live, family='runtime')
            for changed in (dict(runId=9), dict(workflowSha='a'*40), dict(commit='b'*40)):
                with self.assertRaises(ValueError):
                    route.select(value, f.locator, {**live, **changed}, family='javascript')

    def test_runtime_continuation_can_only_forward_a_complete_sdk_recovery_hint(self):
        f = self.fixture(test_product_routing.ProductRoutingTest)
        f.decisions['runtime'] = dict(aggregate_state='completed', aggregate_required='false',
            aggregate_payload_complete='true', sdk_handoff_required='true',
            sdk_input_selection=json.dumps({'source': 'current-runtime'}))
        value = route.bind(f.decisions, f.locator, f.expected)
        live = dict(f.expected, runAttempt=2)
        with patch.dict(os.environ, GITHUB_RUN_ATTEMPT='2', GITHUB_RUN_ID='7', GITHUB_JOB='runtime-continuation',
                        GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/31/merge',
                        GITHUB_SHA=f.producer['commit'], GITHUB_REPOSITORY=native.REPOSITORY):
            self.assertEqual(f.decisions['runtime'], route.select(value, f.locator, live, family='runtime'))
            for field, member in (('aggregate_state', 'ready'), ('aggregate_required', 'true'),
                                  ('aggregate_payload_complete', 'false'), ('sdk_handoff_required', 'false'),
                                  ('sdk_input_selection', '{"source":"released-default"}')):
                modified = deepcopy(value)
                modified['decisions']['runtime'][field] = member
                with self.subTest(field=field), self.assertRaises(ValueError):
                    route.select(modified, f.locator, live, family='runtime')
            with self.assertRaises(ValueError):
                route.bind(f.decisions, f.locator, live)

    def test_projected_issuer_in_current_attempt(self):
        self.check_relay()

    def test_projected_issuer_cannot_change_success_or_times(self):
        for change in (dict(conclusion='failure'), dict(started_at='2026-10-24T10:21:00Z')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check_relay(change)

    def test_intervening_failed_issuer_vetoes_old_success(self):
        self.check_relay(intermediate='success')
        with self.assertRaises(ValueError):
            self.check_relay(intermediate='failure')

    def check_relay(self, change=None, *, reissue=False, signed=True, intermediate=None):
        t = self.fixture(test_sdk_checkpoint_consumer.SdkCheckpointConsumerTest)
        f = t.f
        p = dict(f.producer, runAttempt=f.producer['runAttempt']+(2 if intermediate else 1))
        k = p['runAttempt']
        consumer = dict(kind='ci', producer=p)
        f.jobs.remove(t.current)
        for job in f.jobs:
            job['run_attempt'] = f.producer['runAttempt']
        f.run.update(status='completed', conclusion='failure', run_started_at='2026-10-24T09:00:00Z')
        live = dict(f.run, run_attempt=k, status='in_progress', conclusion=None,
                    run_started_at='2026-10-24T10:40:30Z')
        projected = [dict(row, id=100000+row['id'], run_attempt=k) for row in f.jobs]
        projected[1].update(change or {})
        projected.append(dict(t.current, run_attempt=k))
        if reissue:
            f.jobs.pop(1)
            live['run_started_at'] = '2026-10-24T10:30:30Z'
            f.selector['runAttempt'] = k
            if signed:
                import completed_sdk_reuse as completed
                f.envelope["sourceCheckpoint"]["issuerAttempt"] = k
                f.upload()
                t.output["subjectSha256"] = completed.sha256_bytes(f.subject)
            f.artifacts[990]['name'] = f.identity['artifactName'].replace(
                f"-{p['runId']}-{k-1}-state-", f"-{p['runId']}-{k}-state-")
        prior = f.api
        def api(url, token):
            if intermediate and url.endswith(f'/attempts/{k-1}'):
                return json.dumps(dict(f.run,run_attempt=k-1,run_started_at='2026-10-24T10:40:05Z')).encode()
            if intermediate and f'/attempts/{k-1}/jobs?' in url:
                rows = [dict(j,id=j['id']+500,run_attempt=k-1) for j in f.jobs]
                rows[1]['conclusion'] = intermediate
                return json.dumps({'jobs':rows}).encode()
            if url.endswith(f'/attempts/{k}'):
                return json.dumps(live).encode()
            if f'/attempts/{k}/jobs?' in url:
                return json.dumps({'jobs': projected}).encode()
            return prior(url, token)
        f.api = api
        with patch.dict(os.environ, GITHUB_RUN_ID=str(p['runId']), GITHUB_RUN_ATTEMPT=str(k),
                        GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/31/merge',
                        GITHUB_SHA=p['commit'], GITHUB_REPOSITORY=native.REPOSITORY), t.open(consumer=consumer) as witness:
            witness.check(consumer=consumer)
            t.validate(witness)

    def test_separate_issuer_and_collector_observations(self):
        self.check_relay(reissue=True)

    def test_historical_issuer_after_retained_collector(self):
        import completed_sdk_reuse as completed
        import reuse
        t = self.fixture(test_sdk_checkpoint_consumer.HistoricalCheckpointIssuerTest)
        h = t.h
        k = h.producer['runAttempt'] + 1
        current = dict(h.current_job, run_attempt=k)
        copy = dict(t.collector, id=2002, run_attempt=k)
        def api(url, token):
            if url.endswith(f'/attempts/{k}'):
                return json.dumps(dict(h.current_run, run_attempt=k,
                                       run_started_at='2026-10-24T10:59:00Z')).encode()
            if f'/attempts/{k}/jobs?' in url:
                return json.dumps({'jobs': [current, copy]}).encode()
            return t.api(url, token)
        with h.fixture.boundaries(), patch.object(reuse,'api_request',side_effect=api), \
                completed._historical_checkpoint_issuer(h.history,h.selection,h.f.root/'relay',
                root=h.f.root,current_policy=h.policy,source=t.source,token='synthetic',
                issuer=dict(h.producer, runAttempt=k)) as witness:
            h.validate(witness)

    def test_new_checkpoint_cannot_resurrect_superseded_same_run_original(self):
        import product_reuse as products
        import completed_sdk_reuse as completed
        from ci.tests import test_sdk_checkpoint_issuer
        t = self.fixture(test_sdk_checkpoint_issuer.SdkCheckpointIssuerTest)
        f = t.fixture
        k = t.producer["runAttempt"]
        source = dict(f.source, producer=dict(t.producer, runAttempt=k+1))
        t.run.update(run_started_at="2026-10-24T09:50:00Z", status="completed")
        t.job.update(run_attempt=k)
        run = dict(t.run, run_attempt=k+1, status="in_progress", run_started_at="2026-10-24T10:30:00Z")
        for conclusion in ("failure", "success"):
            job = dict(t.job, id=333, run_attempt=k+1, conclusion=conclusion)
            with self.subTest(conclusion=conclusion), patch.object(products,"api_json",side_effect=t.api), \
                    patch.object(products,"paginated_items",side_effect=t.listing):
                current = products._FreshCIObservation(source["producer"],"synthetic",
                    dict(run=run, testedCommit=t.commit, jobs=[job]), products._FRESH_CI_OBSERVATION)
                def collect():
                    return completed._checkpoint_originals(f.controls, f.previous, f.base, source, current, "synthetic")
                if conclusion == "failure":
                    with self.assertRaises(ValueError):
                        collect()
                else:
                    self.assertIn(t.job["id"], [item["jobId"] for item in collect()])

    def test_issuer_rejects_unrelated_projection(self):
        from ci.tests import test_sdk_checkpoint_issuer
        t = self.fixture(test_sdk_checkpoint_issuer.SdkCheckpointIssuerTest)
        with self.assertRaises(ValueError):
            t.issue(issuer_attempt=t.producer['runAttempt']+1)


    def test_issuer_cannot_relabel_original_subject(self):
        with self.assertRaises(ValueError):
            self.check_relay(reissue=True, signed=False)

    def test_issuer_signs_retained_collector_and_own_attempt(self):
        from ci.tests import test_sdk_checkpoint_issuer
        t = self.fixture(test_sdk_checkpoint_issuer.SdkCheckpointIssuerTest)
        k = t.producer["runAttempt"]
        source = t.fixture.source
        collector = dict(t.job, name=source["jobName"], id=source["jobId"], run_attempt=k,
                         started_at="2026-10-24T10:11:00Z", completed_at="2026-10-24T10:20:00Z")
        t.run.update(run_started_at="2026-10-24T09:50:00Z",status="completed")
        old_api,old_listing = t.api,t.listing
        def api(url,token):
            if url.endswith(f"/attempts/{k+1}"):
                return dict(t.run,run_attempt=k+1,status="in_progress",run_started_at="2026-10-24T10:21:00Z")
            return old_api(url,token)
        def listing(url,key,token):
            if key=="jobs":
                if f"/attempts/{k+1}/jobs" in url:
                    return [dict(collector,run_attempt=k+1,id=5001)]
                return [t.job,collector]
            return old_listing(url,key,token)
        t.api,t.listing = api,listing
        report,work = t.issue(issuer_attempt=k+1)
        envelope = json.loads((work/"completion.json").read_bytes())
        self.assertEqual(k+1,envelope["sourceCheckpoint"]["issuerAttempt"])
        self.assertEqual(k,envelope["sourceCheckpoint"]["source"]["producer"]["runAttempt"])
        self.assertIn(f"-{k+1}-state-",report["checkpointArtifactName"])
