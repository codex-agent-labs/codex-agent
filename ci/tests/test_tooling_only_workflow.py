"""Narrow routing checks only; no product or signature authentication claims."""
import ast
import json
import os
from pathlib import Path
import re
import textwrap
import unittest
from ci.tests.upload_retry_shape import collapse

ROOT = Path(os.environ.get('TOOLING_ONLY_CANDIDATE_ROOT', Path(__file__).resolve().parents[2]))

def jobs(source):
    return dict(re.findall(r'(?ms)^  ([a-z][a-z0-9-]*):\n(.*?)(?=^  [a-z][a-z0-9-]*:|\Z)', source))

def condition(job):
    m = re.search(r'(?m)^    if: (.*)$', job)
    if not m: return 'success()'
    value=m[1]
    if value == '>-':
        value = re.match(r'((?:\n      .*?)+)(?=\n    \S)', job[m.end():])[1].replace('\n',' ')
    if value.startswith("'"):
        assert value.endswith("'");value=value[1:-1].replace("''", "'")
    if value.startswith('${{'): value=value[3:-2].strip()
    return value

def evaluate(expression, *, tooling=True, authorized=True, event='pull_request'):
    """Evaluate saved Boolean routing with all normal plan/predecessor jobs skipped."""
    def value(match):
        key=match[0]
        if key=='inputs.toolingOnly': return repr(tooling)
        if key=='inputs.sdkRecoveryOnly': return 'True'
        if key.startswith('inputs.'): return 'False'
        if key=='github.event_name': return repr(event)
        if key=='github.event.pull_request.labels.*.name': return repr(['ci:tooling-only','ci:remote-final','merge-ready'])
        if key.startswith('github.'): return "''"
        if key=='needs.*.result': return repr(['skipped'])
        if key.startswith('needs.tooling-plan.'):
            return repr('success' if key.endswith('.result') else ('true' if authorized and key.endswith(('.event_authorized','.remote_build_authorized')) else ''))
        if key.startswith('needs.'):
            return repr('skipped' if key.endswith('.result') else '')
        raise AssertionError(key)
    expression=re.sub(r'(?:inputs\.[\w-]+|github\.[\w.*-]+|needs\.[\w.*-]+)',value,expression)
    expression=re.sub(r'!(?!=)', ' not ', expression).replace('&&',' and ').replace('||',' or ')
    expression=re.sub(r'\btrue\b','True',expression);expression=re.sub(r'\bfalse\b','False',expression)
    expression=expression.strip()
    return bool(eval(expression, {'__builtins__':{}}, {'always':lambda:True,'cancelled':lambda:False,
        'success':lambda:False, 'contains':lambda seq,item:item in seq,'fromJSON':json.loads,
        'toJSON':json.dumps,'format':lambda fmt,*a:fmt.format(*a)}))

class ToolingOnlyWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=collapse((ROOT/'.github/workflows/product-validation.yml').read_text())
        cls.jobs=jobs(cls.source)

    def test_tooling_mode_schedules_no_normal_product_or_merge_jobs(self):
        selected={name for name,job in self.jobs.items() if evaluate(condition(job))}
        self.assertEqual({'tooling-plan','contract-validation','tooling-only-status'},selected)

    def test_unauthorized_and_dispatch_context_do_not_grant_signing(self):
        self.assertFalse(evaluate(condition(self.jobs['contract-validation']),authorized=False))
        self.assertFalse(evaluate(condition(self.jobs['tooling-only-status']),authorized=False))
        self.assertFalse(evaluate(condition(self.jobs['tooling-plan']),event='workflow_dispatch'))
        self.assertFalse(evaluate(condition(self.jobs['tooling-plan']),tooling=False))

    def test_normal_and_tooling_plans_use_identical_authority_and_impact_gates(self):
        normal=self.jobs['plan'];tooling=self.jobs['tooling-plan']
        shared=lambda job:job[job.index('    steps:\n')+len('    steps:\n'):job.index('      - id: impact\n')]
        self.assertEqual(shared(normal),shared(tooling))
        def impact(job):
            start=job.index('      - id: impact\n')
            following=re.compile(r'^      (?:- |# )', re.M).search(job, start + 1)
            return job[start:following.start()]
        self.assertEqual(impact(normal),impact(tooling))
        # The only step between the shared impact gate and validation reuse is the merge-group
        # retained-reuse gh install; it exists only in the normal plan and only for merge_group.
        native='      - id: retained-native-gh\n'
        self.assertNotIn(native,tooling)
        between=normal[normal.index('      - id: impact\n'):normal.index('      - id: validation-reuse\n')]
        self.assertEqual(between.count('      - id: '),2)
        step=normal[normal.index(native):normal.index('      - id: validation-reuse\n')]
        self.assertEqual(step,native+"        if: steps.event-authorization.outputs.authorized == 'true' && steps.impact.outputs.remote_build_authorized == 'true' && github.event_name == 'merge_group'\n"
                         "        continue-on-error: true\n        run: bash .github/actions/restore-reuse-qualification/install-gh.sh\n")
        self.assertTrue(evaluate(condition(normal),tooling=False))

    def test_discovery_is_existing_full_authenticated_gate_before_missing_lane(self):
        job=self.jobs['tooling-plan']
        self.assertIn('candidate_run_ids=run_ids',job)
        self.assertIn("'merge-base', '--is-ancestor', introduction, revision",job)
        self.assertIn("compiler_inputs = _RUNTIME_PACKAGE_COMPILER_INPUTS if purpose == 'runtime-package' else _COMPILER_INPUTS",job)
        self.assertIn('git_inventory(repository, introduction, compiler_inputs) != git_inventory(repository, revision, compiler_inputs)',job)
        self.assertIn("created='>=' + since",job)
        self.assertIn('40171845008',job)
        self.assertIn('40333301688',job)
        self.assertIn("introduction = os.environ['REVIEWED_SOURCE_SHA']",job)
        self.assertIn("search_floor = ('97b25e71fc1f17666f823b2b1fbd59d27c414c71' if purpose == 'runtime-package'",job)
        self.assertIn("else '405608e77a44650bb7e724e0d1bff78b122429b1')",job)
        self.assertNotIn('/actions/artifacts',job)
        self.assertIn('result = discover_tooling_ci(',job)
        self.assertNotIn('product_reuse.py discover',job)
        self.assertNotIn('restore-reuse-qualification',job)
        body=re.search(r"(?ms)          python3 -B - <<'PYTHON'\n(.*?)^          PYTHON",job)[1]
        tree=ast.parse(textwrap.dedent(body))
        node=next(n for n in ast.walk(tree) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='values' for t in n.targets))
        for selected, recovery in ((None, None), (None, {'artifactId': 2}), ({'artifactId': 1}, None)):
            missing_build = selected is None and recovery is None
            local={'selected':selected,'recovery':recovery,'missing_build':missing_build,'canonical_json_bytes':lambda value:(json.dumps(value,separators=(',',':'))+'\n').encode(),'dict':dict,'str':str}
            exec(compile(ast.Module(body=[node],type_ignores=[]),'<saved selector>','exec'),{},local)
            self.assertEqual(local['values']['tooling_miss'],str(selected is None).lower())
            rows=json.loads(local['values']['contract_matrix'])['include']
            self.assertEqual(rows, [{'lane':'contracts','build':False,'test':False,'metadata':False}] if missing_build else [])
            self.assertEqual(local['values']['tooling_unsigned_recovery'], '' if recovery is None else local['canonical_json_bytes'](recovery).decode().strip())
        self.assertIn('from tooling_release import RETAINED_UNSIGNED_TOOLING', job)

    def test_unsigned_recovery_requires_exact_compiler_inspector_and_original_resource_inputs(self):
        body=re.search(r"(?ms)          python3 -B - <<'PYTHON'\n(.*?)^          PYTHON",self.jobs['tooling-plan'])[1]
        tree=ast.parse(textwrap.dedent(body))
        block=next(n.body for n in tree.body if isinstance(n,ast.With))
        start=next(i for i,n in enumerate(block) if isinstance(n,ast.Assign) and any(isinstance(x,ast.Name) and x.id=='retained_resources' for x in n.targets))
        stop=next(i for i,n in enumerate(block) if isinstance(n,ast.Assign) and any(isinstance(x,ast.Name) and x.id=='values' for x in n.targets))
        code=compile(ast.Module(body=block[start:stop],type_ignores=[]),'<saved recovery selection>','exec')
        locator={'producer':{'commit':'original'},'artifactId':7}
        for changed in (None,'compiler','inspector','ci/products/sdk_inputs.py'):
            with self.subTest(changed=changed):
                calls=[]
                def inventory(repository,revision,paths):
                    calls.append((revision,paths))
                    return tuple((p,'changed' if revision=='current' and p==changed else 'original') for p in paths)
                values={'selected':None,'purpose':'full','repository':object(),'revision':'current',
                        '_COMPILER_INPUTS':('compiler',),'_INSPECTOR_INPUTS':('inspector',),
                        'RETAINED_UNSIGNED_TOOLING':locator,'git_inventory':inventory,
                        '_ensure_original_source':lambda repository,producer:calls.append(('ensure',producer))}
                exec(code,{},values)
                self.assertEqual(43,len(values['retained_resources']))
                self.assertEqual(43,len(set(values['retained_resources'])))
                self.assertEqual(values['recovery'],locator if changed is None else None)
                self.assertEqual(values['missing_build'],changed is not None)
                self.assertEqual(calls[0], ('ensure', locator['producer']))
                self.assertEqual(len(calls),3)
        values['selected']={'artifactId':1};calls.clear();exec(code,{},values)
        self.assertEqual(calls,[])
        self.assertIsNone(values['recovery']);self.assertFalse(values['missing_build'])
        values.update(selected=None,purpose='runtime-package');calls.clear();exec(code,{},values)
        self.assertEqual(calls,[])
        self.assertIsNone(values['recovery']);self.assertTrue(values['missing_build'])

    def test_retired_pr31_unsigned_tooling_falls_through_to_fresh_build(self):
        from ci import tooling_release
        from ci.products.inventory import canonical_json_bytes
        body = re.search(r"(?ms)          python3 -B - <<'PYTHON'\n(.*?)^          PYTHON",
                         self.jobs['tooling-plan'])[1]
        block = next(n.body for n in ast.parse(textwrap.dedent(body)).body if isinstance(n, ast.With))
        def assignment(name):
            return next(i for i, n in enumerate(block) if isinstance(n, ast.Assign)
                        and any(isinstance(x, ast.Name) and x.id == name for x in n.targets))
        code = compile(ast.Module(body=block[assignment('selected'):assignment('values')+1],
                                  type_ignores=[]), '<tooling election>', 'exec')
        for selected in (None, {'artifactId': 7}):
            values = dict(result={'selected':selected}, purpose='full', repository=ROOT,
                          _COMPILER_INPUTS=(), _INSPECTOR_INPUTS=(),
                          RETAINED_UNSIGNED_TOOLING=tooling_release.RETAINED_UNSIGNED_TOOLING,
                          _ensure_original_source=lambda *_: self.fail('unexpected historical fetch'),
                          canonical_json_bytes=canonical_json_bytes)
            exec(code, {}, values)
            output = values['values']
            self.assertEqual('', output['tooling_unsigned_recovery'])
            self.assertEqual(str(selected is None).lower(), output['tooling_miss'])
            self.assertEqual([dict(lane='contracts', build=False, test=False, metadata=False)]
                             if selected is None else [], json.loads(output['contract_matrix'])['include'])

    def test_missing_unsigned_source_is_imported_before_inventory_comparison(self):
        import subprocess
        import sys
        from unittest import mock
        sys.path.insert(0, str(Path.cwd() / 'ci'))
        import tooling_capture
        body=re.search(r"(?ms)          python3 -B - <<'PYTHON'\n(.*?)^          PYTHON",self.jobs['tooling-plan'])[1]
        block=next(n.body for n in ast.parse(textwrap.dedent(body)).body if isinstance(n,ast.With))
        node=next(n for n in block if isinstance(n,ast.If) and ast.unparse(n.test).startswith("selected is None and purpose == 'full'"))
        producer = dict(commit='a'*40, tree='b'*40, event='pull_request', pullRequest=31, runId=7,
                        repository='codex-agent-labs/codex-agent', runAttempt=1, workflowPath='.github/workflows/ci.yml')
        head='c'*40;calls=[]
        def inventory(repository, revision, paths):
            # The full existing commit/tree/unchanged-HEAD join must finish first.
            self.assertEqual(6,git.call_count)
            calls.append(revision)
            return 'old' if revision==producer['commit'] else 'new'
        values={'selected':None,'recovery':None,'purpose':'full','repository':Path('/fixture'),
                'revision':'current','recovery_inputs':('compiler',),
                'RETAINED_UNSIGNED_TOOLING':{'producer':producer},
                '_ensure_original_source':tooling_capture._ensure_original_source,
                'git_inventory':inventory}
        with mock.patch.object(tooling_capture,'run_git',side_effect=(
                head,subprocess.CalledProcessError(128,['git','cat-file']),
                '',producer['commit'],producer['tree'],head)) as git:
            exec(compile(ast.Module(body=[node],type_ignores=[]),'<saved missing-source recovery>','exec'),{},values)
        self.assertEqual(git.call_args_list[2],mock.call(Path('/fixture'),'fetch','--no-tags',
            '--no-write-fetch-head','--no-recurse-submodules','--no-auto-maintenance',
            'https://github.com/codex-agent-labs/codex-agent.git',producer['commit']))
        self.assertEqual(calls,[producer['commit'],'current'])
        self.assertIsNone(values['recovery'])

    def test_no_product_completion_or_new_signing_semantics(self):
        job=self.jobs['tooling-plan']
        self.assertIn("      contract_reconciliation_required: 'false'",job)
        self.assertIn("      native_contract_complete: 'false'",job)
        self.assertIn('      contract_next_phase: none',job)
        caller=self.jobs['contract-validation']
        self.assertIn('uses: ./.github/workflows/contract-validation.yml',caller)
        self.assertIn('needs.tooling-plan.outputs.publisher_sha',caller)
        self.assertIn('needs.tooling-plan.outputs.source_sha',caller)
        self.assertNotIn('CI / merge-gate',self.jobs['tooling-only-status'])
        ci=collapse((ROOT/'.github/workflows/ci.yml').read_text())
        self.assertIn("toolingOnly: ${{ github.event_name == 'pull_request' && contains(github.event.pull_request.labels.*.name, 'ci:tooling-only') }}",ci)
        # Existing event-authority logic remains byte-identical above; the selector
        # label neither replaces ci:remote-final nor grants release authority.
        self.assertIn("github.event.label.name == 'ci:remote-final'",job)

if __name__=='__main__':unittest.main()
