"""Two actual local issuances; HTTP, native crypto, Git and Contract seams explicit."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import completed_sdk_reuse as completed
import product_reuse as products
import reuse
import reuse_qualification as native
from products.inventory import canonical_json_bytes, sha256_bytes
from products.receipt import compute_build_key, write_output_manifest
from products.restore import PHASE_PLAN_KEYS, finalize_phase_object
from sdk_campaign_original_locator import fresh_sdk_worker_route
from ci.tests.test_sdk_checkpoint_consumer import SdkCheckpointConsumerTest


class SdkCheckpointChainTest(unittest.TestCase):
    def setUp(self):
        self.fixture = SdkCheckpointConsumerTest(); self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        c = self.fixture; f = c.f
        self.f = f
        f.policy['collectors'] = sorted([f.source['jobName'], 'product-validation / sdk-collect-10'])
        f.envelope['ownerPolicySha256'] = sha256_bytes(canonical_json_bytes(f.policy))
        f.upload(); c.output['subjectSha256'] = sha256_bytes(f.subject)
        self.source = {**deepcopy(f.source), 'jobName': 'product-validation / sdk-collect-10',
            'jobId': 995, 'artifactId': 996, 'artifactSha256': sha256_bytes(b'state ten')}
        self.collector = {**f.collector, 'id': 995, 'name': self.source['jobName'],
            'started_at': '2026-10-24T10:45:00Z', 'completed_at': '2026-10-24T10:55:00Z'}
        self.current = {**c.current, 'id': 997,
            'name': 'product-validation / sdk-checkpoint-10 / completed-sdk-checkpoint',
            'started_at': '2026-10-24T10:56:00Z'}
        f.jobs = [f.collector, f.issuer, self.collector, self.current, deepcopy(c.issued.job)]
        f.artifacts[996] = f.artifact(996,
            f'codex-agent-sdk-wave-10-state-{f.producer["tree"]}-attempt-{f.producer["runAttempt"]}',
            self.source['artifactSha256'], self.source['artifactBytes'], '10:50:00')
        if b'\n  sdk-checkpoint-10:\n' not in c.workflow:
            c.workflow += (b'\n  sdk-checkpoint-10:\n    needs: [sdk-checkpoint-9, sdk-collect-10]\n'
                b'    uses: codex-agent-labs/codex-agent/.github/workflows/reuse-qualification.yml@reuse-authority\n')
        self.controls = deepcopy(c.issued.fixture.controls)
        self.references = deepcopy(c.issued.fixture.references)
        self.reads = []; self.number = 0; self.tamper = False

    def add_new(self):
        f = self.f
        receipt = deepcopy(self.fixture.issued.receipt)
        receipt.update(component='cpp')
        receipt['buildKey'] = compute_build_key(**{key: receipt[key] for key in (*completed.IDENTITY, 'inputs')})
        stage = f.root / 'third-stage'; (stage / 'outputs').mkdir(parents=True)
        (stage / 'outputs/value').write_bytes(b'one additional fully verified synthetic SDK object')
        write_output_manifest(stage, 'sdk', 'cpp', 'package', 'desktop', '0.2.0', {'evidence': 'outputs'})
        obj = finalize_phase_object(stage_root=stage, phase_plan={key: receipt[key] for key in PHASE_PLAN_KEYS},
            producer=f.producer, product_version='0.2.0', trust_domain='development', destination=f.root/'third')
        self.object = obj; self.body = (f.root / 'third' / obj['objectPath']).read_bytes()
        row = {**{key: obj['receipt'][key] for key in completed.IDENTITY},
            **{key: obj[key] for key in completed.OBJECT}, 'objectPath': obj['objectPath']}
        request = self.controls['runtime-state/reuse-wave-request.json']
        request['availableObjects'].append(row)
        request['phaseAuthorities'].append({**{key: row[key] for key in completed.IDENTITY},
            **{key: receipt['inputs'][key] for key in ('flagsDigest', 'toolchainProfileDigest', 'outputSchemaVersion')}})
        self.controls['runtime-state/reuse-wave-result.json']['phases'].append({**row, 'state': 'retained'})
        self.controls['runtime-state/original/cpp/phase-receipt.json'] = obj['receipt']
        name, artifact = fresh_sdk_worker_route(completed._identity(receipt), obj['receipt'])
        f.jobs.append({**self.fixture.issued.job, 'id': 447, 'name': name,
            'started_at': '2026-10-24T10:41:00Z', 'completed_at': '2026-10-24T10:44:00Z'})
        f.artifacts[446] = f.artifact(446, artifact, sha256_bytes(b'third upload'), len(self.body)+1000, '10:43:00')
        self.bind()

    def bind(self):
        # Preserve the original object declaration; replace only small control pins.
        inventory = [row for row in self.references['inventory'] if row['relativePath'] not in self.controls]
        for path, value in self.controls.items():
            if path.startswith('held-python/'):
                continue
            raw = value.encode() if path == completed.SOURCE_PLAN else canonical_json_bytes(value)
            inventory.append({'relativePath': path, 'bytes': len(raw), 'sha256': sha256_bytes(raw)})
        self.references['inventory'] = sorted(inventory, key=lambda row: row['relativePath'])
        first = self.references['inventory'][0]
        self.references['references'] = [{**first, 'sourcePath': first['relativePath']}]
        self.source['referenceControlSha256'] = sha256_bytes(canonical_json_bytes(self.references))

    @contextmanager
    def boundaries(self):
        c, f = self.fixture, self.f
        with c.boundaries(), ExitStack() as stack:
            api = f.api
            def listing(url, token):
                if url.endswith('/artifacts?per_page=100&page=1'):
                    f.urls.append(url)
                    return json.dumps({'artifacts': list(f.artifacts.values())}).encode()
                return api(url, token)
            stack.enter_context(patch.object(reuse, 'api_request', side_effect=listing))
            stack.enter_context(patch('sdk_handoff._ensure_observed_sdk_commit'))
            stack.enter_context(patch.object(products, '_validate_plan', return_value={}))
            stack.enter_context(patch.object(completed, '_inventory_revision', return_value=f.producer['commit']))
            stack.enter_context(patch.object(completed, 'validate_current'))
            stack.enter_context(patch.object(completed, '_base', return_value=c.issued.fixture.base))
            stack.enter_context(patch.object(native, '_sdk_parent_frozen_spec', return_value=c.issued.fixture.base))
            parent_sdk = deepcopy(c.issued.fixture.parent_sdk)
            parent_sdk['proof'] = deepcopy(f.envelope['completion']['parentProof'])
            stack.enter_context(patch.object(native, '_validate_completed_sdk', return_value=parent_sdk))
            self.bootstrap = stack.enter_context(patch.object(native, '_fetch_completed_sdk', side_effect=AssertionError('recursive bootstrap fetch')))
            collected = {'controls': self.controls, 'references': self.references, 'controlArchive': {'bytes': 4096},
                'stateLocator': products._runtime_original_locator(f.artifacts[996], self.source['workflowSha'],
                    completed.PhaseInstanceId('sdk', 'javascript', 'metadata', 'node'), self.collector)}
            stack.enter_context(patch.object(completed, 'fetch_collector_controls', return_value=collected))
            stack.enter_context(patch.object(completed, '_contract_files'))
            actual_original, actual_source = completed.observe_original, completed.observe_source
            def original(pin, receipt, token, **kwargs):
                if receipt['component'] == 'csharp':
                    self.assertEqual(c.issued.old_locator, kwargs['native_locator'])
                    return {}, [], c.issued.old_locator
                self.assertIn('_fresh_observation', kwargs)
                self.assertNotIn('native_locator', kwargs)
                return actual_original(pin, receipt, token, **kwargs)
            self.originals = stack.enter_context(patch.object(completed, 'observe_original', side_effect=original))
            def source(pin, token, **kwargs):
                if kwargs.get('contract'):
                    return {'name': 'contract'}, [{'run': {}}], f.envelope['completion']['contractSource']
                return actual_source(pin, token, **kwargs)
            stack.enter_context(patch.object(completed, 'observe_source', side_effect=source))
            def download(*args, destination, **kwargs):
                with zipfile.ZipFile(destination, 'w') as archive:
                    for row in f.spec['contractFiles']:
                        archive.writestr(row['relativePath'], b'{}')
            stack.enter_context(patch.object(products, '_download_contract_ci_upload', side_effect=download))
            @contextmanager
            def member(artifact, token, **kwargs):
                self.assertEqual(446, artifact['id'], 'old bodies must never open')
                self.reads.append(446)
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, 'w') as archive:
                    archive.writestr('shard/'+self.object['objectPath'], self.body+(b'tamper' if self.tamper else b''))
                with zipfile.ZipFile(io.BytesIO(stream.getvalue())) as archive:
                    yield archive, SimpleNamespace(transferred=len(stream.getvalue()))
            stack.enter_context(patch('runtime_reference_archive.open_reference_archive', side_effect=member))
            yield

    def issue(self):
        self.number += 1; work = self.f.root / ('chain-'+str(self.number))
        with self.boundaries():
            report = completed.issue_checkpoint(self.f.policy, self.source, {'artifactId': 998,
                'artifactSha256': sha256_bytes(b'control ten')}, work, root=self.f.root,
                revision=self.f.policy['issuerCommit'], frozen=self.fixture.issued.fixture.base,
                token='synthetic', previous=self.fixture.output)
        return report, work

    def test_second_issuance_authenticates_one_flat_predecessor_and_only_new_body(self):
        self.add_new(); before = canonical_json_bytes(self.f.envelope)
        report, work = self.issue()
        self.assertEqual([446], self.reads)
        self.assertEqual([990], self.f.downloads)
        self.assertEqual(1, len(self.f.verified)); self.bootstrap.assert_not_called()
        self.assertEqual(len(self.body), report['verifiedObjectBytes'])
        self.assertEqual(37+len(self.fixture.issued.body), report['reusedObjectBytes'])
        self.assertEqual(1, sum('/actions/artifacts/445' in url for url in self.f.urls))
        envelope = json.loads((work/'completion.json').read_bytes())
        self.assertNotIn('reuseCompletion', envelope['recipe'])
        self.assertNotIn('reuseCompletionProofSha256', envelope['recipe'])
        self.assertEqual({'native': self.fixture.output['native'], 'subjectSha256': self.fixture.output['subjectSha256']},
            envelope['precedingCheckpoint'])
        self.assertNotEqual(sha256_bytes(canonical_json_bytes(self.f.envelope['completion'])),
            envelope['precedingCheckpoint']['subjectSha256'])
        self.assertEqual(before, canonical_json_bytes(self.f.envelope))
        self.assertEqual(3, len(envelope['completion']['members']))
        earlier = {completed._identity(row): i for i, row in enumerate(self.f.spec['completedPhases'])}
        for i, row in enumerate(envelope['recipe']['completedPhases']):
            if completed._identity(row) in earlier:
                old = earlier[completed._identity(row)]
                for field in ('members', 'originals'):
                    self.assertEqual(self.f.envelope['completion'][field][old], envelope['completion'][field][i])

    def test_noop_forwards_exact_authenticated_outer_selector_without_new_subject(self):
        report, work = self.issue()
        self.assertEqual(self.fixture.output, report['reusedCheckpointOutput'])
        self.assertEqual([], self.reads); self.assertEqual([990], self.f.downloads)
        self.assertEqual(0, report['verifiedObjectBytes'])
        self.assertFalse((work/'completion.json').exists()); self.bootstrap.assert_not_called()

    def test_wrong_actual_edge_source_subject_and_old_tuple_fail_without_body(self):
        saved = deepcopy((self.fixture.workflow, self.current, self.fixture.output, self.controls))
        for case in ('edge', 'role', 'subject', 'old-tuple'):
            with self.subTest(case=case):
                self.fixture.workflow, current, self.fixture.output, self.controls = deepcopy(saved)
                self.current.clear(); self.current.update(current)
                if case == 'edge':
                    self.fixture.workflow = self.fixture.workflow.replace(
                        b'[sdk-checkpoint-9, sdk-collect-10]', b'[sdk-collect-10]').replace(
                        b'[plan, sdk-collect-10, sdk-checkpoint-9]', b'[plan, sdk-collect-10]')
                    self.assertNotEqual(saved[0], self.fixture.workflow)
                elif case == 'role': self.current['name'] = 'unrelated job'
                elif case == 'subject': self.fixture.output['subjectSha256'] = sha256_bytes(b'wrong outer')
                else:
                    self.controls['runtime-state/reuse-wave-request.json']['availableObjects'][-1]['objectSha256'] = sha256_bytes(b'wrong old tuple')
                    self.bind()
                with self.assertRaises(ValueError): self.issue()
                self.assertEqual([], self.reads)

    def test_new_body_tampering_still_prevents_second_completion(self):
        self.add_new(); self.tamper = True
        with self.assertRaises(ValueError): self.issue()
        self.assertEqual([446], self.reads)
        self.assertFalse((self.f.root/'chain-1/completion.json').exists())

    def test_inheritance_requires_semantic_join_exact_inner_proof_and_active_next_job(self):
        f=self.f
        spec={**deepcopy(f.spec),'source':self.source}
        spec.pop('reuseCompletion');spec.pop('reuseCompletionProofSha256')
        with self.boundaries(),completed.checkpoint_consumer(f.policy,self.fixture.output,f.root/'private',
                root=f.root,consumer=self.fixture.consumer,job='sdk-checkpoint-10',token='synthetic',
                _next_source=self.source) as witness:
            unvalidated={**deepcopy(self.fixture.issued.fixture.parent_sdk),
                'extension':{'spec':f.spec,'proof':f.envelope['completion']}}
            with self.assertRaisesRegex(ValueError,'authenticated inner'):witness.inherit(spec,unvalidated)
            prior=witness.validate(root=f.root,revision=None,frozen=self.fixture.issued.fixture.base,
                consumer_revision=f.producer['commit'],token='synthetic')
            witness.inherit(spec,prior)
            self.assertEqual(f.policy['bootstrap'],witness.bootstrap())
            with self.assertRaisesRegex(ValueError,'another observation token'):witness.check(token='wrong')
            for key in ('members','originals','controls'):
                changed=deepcopy(prior);changed['extension']['proof'][key]=[]
                with self.subTest(key=key),self.assertRaisesRegex(ValueError,'authenticated inner'):
                    witness.inherit(spec,changed)
            changed=deepcopy(spec);changed['source']['artifactId']+=1
            with self.assertRaisesRegex(ValueError,'authenticated inner'):witness.inherit(changed,prior)
        with self.assertRaisesRegex(ValueError,'closed'):witness.inherit(spec,prior)

    def test_actual_second_issuer_workflow_has_both_required_edges(self):
        workflow=Path(__file__).resolve().parents[2]/'.github/workflows/product-validation.yml'
        raw=workflow.read_bytes()
        check=lambda value:completed._checkpoint_workflow_edges(value,'sdk-collect-9','sdk-checkpoint-9',
            'sdk-checkpoint-10',next_collector='sdk-collect-10')
        self.assertEqual(sha256_bytes(raw),check(raw))
        for before,after in [(b'[plan, sdk-collect-10, sdk-checkpoint-9]',b'[plan, sdk-collect-10]'),
                             (b'[plan, sdk-collect-10, sdk-checkpoint-9]',b'[plan, sdk-checkpoint-9]')]:
            with self.assertRaises(ValueError):check(raw.replace(before,after))

    def test_latest_flat_wrapper_custody_requires_no_previous_archive(self):
        self.add_new(); _,work=self.issue();f=self.f
        envelope=json.loads((work/'completion.json').read_bytes())
        f.envelope=envelope;f.spec=envelope['recipe'];f.source=f.spec['source'];f.collector=self.collector
        f.issuer=self.current;f.issuer.update(status='completed',conclusion='success',completed_at='2026-10-24T11:00:00Z')
        f.identity=completed.checkpoint_archive_identity(f.policy,f.source,signer_commit=f.policy['issuerCommit'],
            source_commit=f.producer['commit'],run_id=f.producer['runId'],run_attempt=f.producer['runAttempt'])
        selector={**f.selector,'artifactId':1990}
        f.artifacts[998]=f.artifact(998,completed.collector_control_artifact_name(f.source),
            envelope['sourceCheckpoint']['controlArtifact']['artifactSha256'],1000,'10:52:00')
        def upload():
            f.subject=canonical_json_bytes(f.envelope);stream=io.BytesIO()
            with zipfile.ZipFile(stream,'w',compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr('completion.json',f.subject);archive.writestr('bundle.jsonl',b'explicit native crypto fixture')
            f.raw=stream.getvalue();selector['artifactSha256']=sha256_bytes(f.raw)
            f.artifacts[1990]=f.artifact(1990,f.identity['artifactName'],selector['artifactSha256'],len(f.raw),'10:58:00')
        def download(artifact,token):
            self.assertEqual(1990,artifact['id']);f.downloads.append(artifact['id']);return f.raw
        def fetch(number):
            upload()
            with self.fixture.boundaries(),patch.object(products,'download_artifact',side_effect=download):
                return completed.fetch_checkpoint_envelope(f.policy,f.source,selector,f.root/('flat-'+str(number)),token='synthetic')
        f.downloads.clear();f.verified.clear()
        custody=fetch(0)
        self.assertFalse(custody['semanticAuthority'])
        self.assertEqual(envelope,custody['envelope'])
        self.assertEqual([1990],f.downloads);self.assertEqual(1,len(f.verified))
        for number,case in enumerate(('attempt-type','campaign','self-pointer','legacy-inner-hash'),1):
            f.envelope=deepcopy(envelope)
            if case=='attempt-type':f.envelope['precedingCheckpoint']['native']['runAttempt']=True
            elif case=='campaign':f.envelope['precedingCheckpoint']['native']['runId']+=1
            elif case=='self-pointer':f.envelope['precedingCheckpoint']['native']['artifactId']=1990
            else:
                f.envelope['recipe']['reuseCompletion']=f.envelope['precedingCheckpoint']['native']
                f.envelope['recipe']['reuseCompletionProofSha256']=f.envelope['precedingCheckpoint']['subjectSha256']
                f.envelope['completion']['specSha256']=sha256_bytes(canonical_json_bytes(f.envelope['recipe']))
            with self.subTest(case=case),self.assertRaises(ValueError):fetch(number)


if __name__ == '__main__': unittest.main()

class CompletedCheckpointFlatIssuerTest(unittest.TestCase):
    """Existing tiny native/HTTP fixtures; the new role never reads an SDK body."""

    collector_name = "product-validation / sdk-collect-10"

    def setUp(self):
        from ci.tests.test_sdk_checkpoint_consumer import HistoricalCheckpointConsumerTest
        self.h = HistoricalCheckpointConsumerTest(); self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        h, f = self.h, self.h.f
        self.f = f
        f.run.update(status='completed', conclusion='success')
        f.source['jobName'] = self.collector_name
        f.policy['collectors'] = sorted(set(f.policy['collectors']) | {f.source['jobName']})
        f.collector['name'] = f.source['jobName']
        f.identity = completed.checkpoint_archive_identity(f.policy, f.source,
            **{k: v for k, v in native._native_pin_arguments(f.selector).items()
               if k in ('signer_commit', 'source_commit', 'run_id', 'run_attempt')})
        f.issuer['name'] = f.identity['jobName']
        if not any(row['path'] == f.identity['collectorWorkflow'] for row in f.run['referenced_workflows']):
            f.run['referenced_workflows'].append(
                {'path': f.identity['collectorWorkflow'], 'sha': f.source['workflowSha']})
        f.artifacts[f.source['artifactId']]['name'] = (
            f"codex-agent-sdk-wave-{completed._COLLECTED_WAVES[self.collector_name]}-state-"
            f"{f.producer['tree']}-attempt-{f.producer['runAttempt']}")
        f.artifacts[992]['name'] = completed.collector_control_artifact_name(f.source)
        f.envelope['sourceCheckpoint']['source'] = deepcopy(f.source)
        f.envelope['ownerPolicySha256'] = sha256_bytes(canonical_json_bytes(f.policy))
        f.envelope['completion']['specSha256'] = sha256_bytes(canonical_json_bytes(f.spec))
        f.envelope['completion']['source'] = products._runtime_original_locator(
            f.artifacts[f.source['artifactId']], f.source['workflowSha'],
            completed.PhaseInstanceId('sdk', 'javascript', 'metadata', 'node'), f.collector)
        f.upload()
        h.history['historicalPolicies'] = [
            {'sha256': f.envelope['ownerPolicySha256'], 'policy': deepcopy(f.policy)}]
        self.selection = {'ownerPolicySha256': f.envelope['ownerPolicySha256'],
            'checkpoint': {'kind': 'sdk-checkpoint', 'source': deepcopy(f.source),
                'native': deepcopy(f.selector), 'subjectSha256': sha256_bytes(f.subject)}}
        self.spec = {k: deepcopy(v) for k, v in f.spec.items()
                     if k not in ('reuseCompletion', 'reuseCompletionProofSha256')}
        self.spec['reuseCheckpoint'] = deepcopy(self.selection)
        h.producer['workflowPath'] = '.github/workflows/portable-reuse-proof.yml'
        h.current_run['path'] = h.producer['workflowPath']
        h.current_run['referenced_workflows'] = [{
            'path': native.REPOSITORY + '/' + native.ISSUER_WORKFLOW + '@' + h.producer['commit'],
            'sha': h.producer['commit']}]
        h.current_job['name'] = 'completion / completed-sdk'
        self.env = {'QUALIFICATION_ISSUER_SHA': h.producer['commit'],
            'QUALIFICATION_ISSUER_REPOSITORY': native.REPOSITORY,
            'QUALIFICATION_ISSUER_PATH': native.ISSUER_WORKFLOW,
            'GITHUB_REPOSITORY': native.REPOSITORY, 'GITHUB_EVENT_NAME': 'pull_request',
            'GITHUB_REF': 'refs/pull/31/merge', 'GITHUB_SHA': h.producer['commit'],
            'GITHUB_RUN_ID': str(h.producer['runId']), 'GITHUB_RUN_ATTEMPT': str(h.producer['runAttempt']),
            'GITHUB_JOB': 'completed-sdk'}
        self.number = 0
        self.claims = completed._records(
            f.envelope['completion']['controls']['runtime-state/reuse-wave-request.json']['availableObjects'], 'fixture')
        self.witnesses = []
        original_api = f.api
        def api(url, token):
            for job in (h.fixture.issued.job, f.collector):
                if url == f'https://api.github.com/repos/{native.REPOSITORY}/actions/jobs/{job["id"]}':
                    f.urls.append(url)
                    return json.dumps({**deepcopy(job), 'run_attempt': f.producer['runAttempt']}).encode()
            raw = original_api(url, token)
            if '/attempts/' in url and '/jobs?' in url:
                # D10: native locators read the attempt listing; GitHub listings carry run_attempt.
                value = json.loads(raw)
                value['jobs'] = [{'run_attempt': f.producer['runAttempt'], **row} for row in value['jobs']]
                raw = json.dumps(value).encode()
            return raw
        f.api = api

    @contextmanager
    def boundaries(self, *, current_error=False, compatible=True):
        import os
        h, f, c = self.h, self.f, self.h.fixture
        with h.boundaries(), ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.env, clear=True))
            stack.enter_context(patch('products.inventory.run_git', side_effect=lambda root, *args: h.producer['commit'] if args[-1] == 'HEAD' else h.producer['tree']))
            stack.enter_context(patch.object(native, '_compatible_verifier', return_value=compatible))
            stack.enter_context(patch.object(completed, 'PHASE_INSTANCE_IDS', tuple(self.claims)))
            stack.enter_context(patch.object(completed, '_inventory_revision', return_value=f.producer['commit']))
            self.current_keys = stack.enter_context(patch.object(completed, 'validate_current',
                side_effect=ValueError('current owning inputs changed') if current_error else None))
            stack.enter_context(patch.object(completed, '_base', return_value=c.issued.fixture.base))
            stack.enter_context(patch.object(native, '_sdk_parent_frozen_spec', return_value=c.issued.fixture.base))
            parent = deepcopy(c.issued.fixture.parent_sdk)
            parent['proof'] = deepcopy(f.envelope['completion']['parentProof'])
            stack.enter_context(patch.object(native, '_validate_completed_sdk', return_value=parent))
            stack.enter_context(patch.object(native, '_fetch_completed_sdk', side_effect=AssertionError('old native refetch')))
            stack.enter_context(patch.object(completed, '_contract_files'))
            original = completed.observe_original
            def observe(pin, receipt, token, **kw):
                self.assertIn('native_locator', kw)
                self.assertNotIn('_fresh_observation', kw)
                if receipt['component'] == 'csharp':
                    return {}, [], c.issued.old_locator
                return original(pin, receipt, token, **kw)
            stack.enter_context(patch.object(completed, 'observe_original', side_effect=observe))
            original_source = completed.observe_source
            def source(pin, token, **kw):
                if not kw.get('contract'):
                    return original_source(pin, token, **kw)
                self.assertTrue(kw['contract'])
                return {'name': 'contract'}, [{'run': {}}], f.envelope['completion']['contractSource']
            stack.enter_context(patch.object(completed, 'observe_source', side_effect=source))
            def download(*args, destination, **kw):
                with zipfile.ZipFile(destination, 'w') as archive:
                    for row in f.spec['contractFiles']:
                        archive.writestr(row['relativePath'], b'{}')
            stack.enter_context(patch.object(products, '_download_contract_ci_upload', side_effect=download))
            self.objects = stack.enter_context(patch('runtime_reference_archive.open_reference_archive',
                side_effect=AssertionError('qualified object body opened')))
            self.object_verifier = stack.enter_context(patch('products.restore.verify_object',
                side_effect=AssertionError('qualified object rehashed')))
            if hasattr(completed, '_CompletedCheckpointIssuer'):
                initializer = completed._CompletedCheckpointIssuer.__init__
                def capture(witness, *args, **kwargs):
                    initializer(witness, *args, **kwargs); self.witnesses.append(witness)
                stack.enter_context(patch.object(completed._CompletedCheckpointIssuer, '__init__', capture))
            yield

    def issue(self, *, current_error=False):
        self.number += 1; work = self.f.root / ('flat-' + str(self.number)); work.mkdir()
        with self.boundaries(current_error=current_error):
            completed._spec(self.spec)
            report = completed.issue_completed_checkpoint(self.spec, work, root=self.f.root,
                revision=self.h.producer['commit'], frozen=self.h.fixture.issued.fixture.base,
                token='synthetic', history=self.h.history, current_policy=self.h.policy)
        return report, work

    def test_complete_checkpoint_emits_normal_proof_without_old_bodies(self):
        original = canonical_json_bytes(self.f.envelope)
        report, work = self.issue()
        proof = json.loads((work / 'completion.json').read_bytes())
        self.assertEqual('completed-sdk-reuse', proof['kind'])
        self.assertEqual(self.h.producer['commit'], proof['issuerCommit'])
        self.assertEqual(sha256_bytes(canonical_json_bytes(self.spec)), proof['specSha256'])
        self.assertEqual(self.f.envelope['completion']['members'], proof['members'])
        self.assertEqual(self.f.envelope['completion']['originals'], proof['originals'])
        self.assertEqual(0, report['verifiedObjectBytes'])
        self.assertEqual(0, report['originalMemberRangeBytes'])
        self.assertEqual(len(self.spec['completedPhases']), report['nativePinnedOriginalObservations'])
        self.objects.assert_not_called(); self.object_verifier.assert_not_called()
        self.assertEqual(original, canonical_json_bytes(self.f.envelope))
        self.assertEqual([990], self.f.downloads)
        self.assertEqual(1, len(self.f.verified))
        self.assertEqual(self.h.producer['commit'], self.current_keys.call_args_list[0].kwargs['revision'])
        with self.assertRaisesRegex(ValueError, 'closed'):
            self.witnesses[0].check()
        self.assertEqual('.github/workflows/ci.yml', self.f.producer['workflowPath'])
        self.assertEqual('.github/workflows/portable-reuse-proof.yml', self.h.producer['workflowPath'])
        # The ordinary signed-proof consumer needs no checkpoint witness or
        # archive. The fixture supplies its existing parent-native trust seam.
        old_downloads, old_signatures = list(self.f.downloads), len(self.f.verified)
        later_consumer = 'f' * 40
        with self.boundaries(), patch.object(native, '_fetch_qualification_archive',
                side_effect=AssertionError('ordinary receipt flow refetched a checkpoint')):
            admitted = completed.validate_extension(self.spec, proof,
                {'signer_commit': self.h.producer['commit']}, root=self.f.root,
                revision=None, consumer_revision=later_consumer,
                frozen=self.h.fixture.issued.fixture.base, token='synthetic')
            self.assertEqual({'spec': self.spec, 'proof': proof}, admitted['extension'])
            self.assertEqual(later_consumer, self.current_keys.call_args.kwargs['revision'])
            self.objects.assert_not_called(); self.object_verifier.assert_not_called()
        self.assertEqual(old_downloads, self.f.downloads)
        self.assertEqual(old_signatures, len(self.f.verified))
        with self.assertRaisesRegex(ValueError, 'closed'):
            self.witnesses[0].check()

    def test_wrong_current_role_owner_subject_or_signature_never_inherits(self):
        import os
        original = deepcopy((self.env, self.h.history, self.spec, self.h.current_job, self.h.current_run))
        for fault in ('env-role', 'official-role', 'workflow', 'owner', 'source', 'subject', 'signature', 'chronology'):
            with self.subTest(fault=fault):
                self.env, self.h.history, self.spec, self.h.current_job, self.h.current_run = deepcopy(original)
                if fault == 'env-role': self.env['GITHUB_JOB'] = 'completed-sdk-checkpoint'
                elif fault == 'official-role': self.h.current_job['name'] = 'product-validation / plan'
                elif fault == 'workflow': self.h.current_run['path'] = '.github/workflows/ci.yml'
                elif fault == 'owner': self.h.history['historicalPolicies'] = []
                elif fault == 'source': self.spec['reuseCheckpoint']['checkpoint']['source']['producer']['commit'] = 'a' * 40
                elif fault == 'subject': self.spec['reuseCheckpoint']['checkpoint']['subjectSha256'] = 'sha256:' + '1' * 64
                elif fault == 'chronology': self.h.current_job['started_at'] = '2026-10-24T10:00:00Z'
                verifier = patch.object(self.f, 'verify', side_effect=ValueError('native signature'))
                with verifier if fault == 'signature' else ExitStack():
                    with self.assertRaises(ValueError):
                        self.issue()
                self.assertFalse((self.f.root / ('flat-' + str(self.number)) / 'completion.json').exists())

    def test_changed_tuple_incomplete_or_current_inputs_fail_closed(self):
        old = deepcopy(self.spec)
        for fault in ('tuple', 'incomplete', 'current'):
            with self.subTest(fault=fault):
                self.spec = deepcopy(old)
                if fault == 'tuple': self.spec['completedPhases'][0]['objectSha256'] = 'sha256:' + '2' * 64
                elif fault == 'incomplete': self.claims[completed.PhaseInstanceId('sdk', 'sdk-ios', 'metadata', 'ios')] = {}
                with self.assertRaises(ValueError):
                    self.issue(current_error=fault == 'current')
                self.assertFalse((self.f.root / ('flat-' + str(self.number)) / 'completion.json').exists())
                self.claims.pop(completed.PhaseInstanceId('sdk', 'sdk-ios', 'metadata', 'ios'), None)
                for witness in self.witnesses:
                    with self.assertRaisesRegex(ValueError, 'closed'):
                        witness.check()

    def test_approved_current_source_mismatch_precedes_outer_acquisition(self):
        with self.boundaries(compatible=False), patch.object(completed, '_fetch_checkpoint_envelope') as fetch:
            with self.assertRaisesRegex(ValueError, 'approved consumer source'):
                completed.issue_completed_checkpoint(self.spec, self.f.root / 'incompatible', root=self.f.root,
                    revision=self.h.producer['commit'], frozen=self.h.fixture.issued.fixture.base,
                    token='synthetic', history=self.h.history, current_policy=self.h.policy)
            fetch.assert_not_called()


class AndroidCompletedCheckpointFlatIssuerTest(CompletedCheckpointFlatIssuerTest):
    """The same full-state, native-custody and lifetime gates under exact C18."""

    collector_name = "product-validation / sdk-android-metadata-result / sdk-collect-18"

    def test_other_registered_collectors_cannot_issue_flat_completion(self):
        for name in ("product-validation / sdk-collect-9",
                     "product-validation / sdk-core-metadata-wave / sdk-collect-14",
                     "product-validation / sdk-android-validation-result / sdk-collect-17"):
            with self.subTest(collector=name):
                spec = deepcopy(self.spec)
                spec['source']['jobName'] = name
                spec['reuseCheckpoint']['checkpoint']['source'] = deepcopy(spec['source'])
                with self.assertRaisesRegex(ValueError, 'distinct final collector'):
                    completed._spec(spec)

    def test_original_owner_must_explicitly_include_android_collector(self):
        policy = deepcopy(self.h.history['historicalPolicies'][0]['policy'])
        policy['collectors'].remove(self.collector_name)
        digest = sha256_bytes(canonical_json_bytes(policy))
        self.h.history['historicalPolicies'] = [{'sha256': digest, 'policy': policy}]
        self.spec['reuseCheckpoint']['ownerPolicySha256'] = digest
        with self.boundaries(), patch.object(completed, '_fetch_checkpoint_envelope') as fetch:
            with self.assertRaisesRegex(ValueError, 'approved issuer/collector'):
                completed.issue_completed_checkpoint(self.spec, self.f.root / 'unapproved-role',
                    root=self.f.root, revision=self.h.producer['commit'],
                    frozen=self.h.fixture.issued.fixture.base, token='synthetic',
                    history=self.h.history, current_policy=self.h.policy)
            fetch.assert_not_called()
