"""Executed action guards and fixed argv only; no hosted or content acceptance."""

from copy import deepcopy
from contextlib import ExitStack
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CI_ROOT = ROOT / 'ci'
if str(CI_ROOT) not in sys.path:
    sys.path.insert(0, str(CI_ROOT))

import native_wrappers
from ci import sdk_native_validation_workflow as worker
from ci.products.inventory import canonical_json_bytes, sha256_bytes
from ci.tests.upload_retry_shape import collapse


class SdkNativeValidationWorkerActionTest(unittest.TestCase):
    def setUp(self):
        self.action = collapse((ROOT / '.github/actions/sdk-native-validation-worker/action.yml').read_text())
        self.temporary = tempfile.TemporaryDirectory(prefix='native-validation-action-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.policy_path = self.root / 'caller-policy.json'
        self.policy = {'evidence': str(self.root / 'evidence'), 'publicKey': str(self.root / 'public.pub'),
            'javaExecutable': str(self.root / 'java'), 'requiredTrustDomain': 'release',
            'keyring': str(self.root / 'keyring.json'), 'keysDirectory': str(self.root / 'keys')}
        self.policy_path.write_bytes(canonical_json_bytes(self.policy))
        self.output = self.root / 'github-output'
        self.plan = self.root / 'plan.json'
        self.plan.write_bytes(canonical_json_bytes({'validationTree': 'b' * 40, 'validationCommit': 'c' * 40,
            'remoteBuildAuthorized': True, 'event': 'pull_request'}))
        self.environment = {'SDK_VALIDATION_TOOLING': str(self.policy_path), 'GITHUB_OUTPUT': str(self.output),
            'POLICY_SHA256': sha256_bytes(self.policy_path.read_bytes()), 'GITHUB_WORKSPACE': str(self.root),
            'PLAN': str(self.plan), 'COMPONENT': 'python', 'TARGET': 'linux-x64', 'BUILD_KEY': 'sha256:' + 'a' * 64,
            'PREPARATION_COMPONENT': 'rust', 'PREPARATION_BUILD_KEY': 'sha256:' + 'd' * 64, 'TREE': 'b' * 40,
            'PREPARATION_PHASE': 'package', 'PREPARATION_TARGET': 'desktop',
            'DISCOVERY': str(self.root / 'current/discovery'), 'STATE': str(self.root / 'current/state'),
            'PREPARATION_STATE': str(self.root / 'original-preparation/state'),
            'PREPARED_ARTIFACT_ID': '91', 'PREPARED_ARTIFACT_SHA256': 'sha256:' + 'e' * 64,
            'SDK_INPUTS_ID': '92', 'SDK_INPUTS_SHA256': 'sha256:' + 'f' * 64,
            'RUNTIME_AUTHORIZATION': str(self.root / 'runtime-authorization'),
            'TRUSTED_WORKFLOW_SHA': '1' * 40, 'POLICY_REVISION': 'c' * 40,
            'DOTNET_EXECUTABLE': '', 'DART_EXECUTABLE': '', 'DART_PACKAGE_CONFIG': '',
            'DART_PUB_CACHE': '', 'GITHUB_TOKEN': 'caller-token',
            'ARTIFACT_ID': '78', 'ARTIFACT_SHA256': 'sha256:' + '8' * 64, 'STATE_WAVE': '0',
            'SDK_STATE_WAVE': '', 'PREPARATION_ARTIFACT_ID': '71',
            'PREPARATION_ARTIFACT_SHA256': 'sha256:' + '7' * 64,
            'PREPARATION_STATE_WAVE': '0', 'PREPARATION_SDK_STATE_WAVE': ''}
        self.current = {'product': 'sdk', 'component': 'python', 'phase': 'validation', 'target': 'linux-x64',
            'buildKey': self.environment['BUILD_KEY'], 'runnerOs': 'Linux', 'runnerArch': 'X64'}
        self.preparation = {'product': 'sdk', 'component': 'rust', 'phase': 'package', 'target': 'desktop',
            'buildKey': self.environment['PREPARATION_BUILD_KEY'], 'runnerOs': 'Linux', 'runnerArch': 'X64'}
        self.matrices()

    def matrices(self, current=None, preparation=None):
        self.environment['MATRIX'] = json.dumps({'include': current if current is not None else [self.current]})
        self.environment['PREPARATION_MATRIX'] = json.dumps({'include': preparation if preparation is not None else [self.preparation]})

    def block(self, step):
        return self.action.split('    - id: ' + step + '\n', 1)[1].split('\n    - ', 1)[0]

    def test_cpp_hosts_use_the_reviewed_cmake_before_execution(self):
        marker = "    - if: inputs.component == 'cpp'\n      name: Select the reviewed CMake for C++ validation\n"
        self.assertEqual(1, self.action.count(marker))
        self.assertLess(self.action.index('name: Select the reviewed MSVC toolset'), self.action.index(marker))
        self.assertLess(self.action.index(marker), self.action.index('    - id: execute\n'))
        step = self.action.split(marker, 1)[1].split('\n    - ', 1)[0]
        script = textwrap.dedent(step.split('      run: |\n', 1)[1])
        self.assertNotIn('GITHUB_ENV', script)  # the Windows policy rejects an injected generator
        for system, observed, accepted in (('Linux', '4.4.5', True), ('Linux', '4.5.0', False)):
            with self.subTest(system=system, observed=observed):
                root = self.root / observed; tools = root / 'tools'; tools.mkdir(parents=True)
                fake = tools / 'python3'
                fake.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > "$RUNNER_TEMP/argv"\nwhile [ "$1" != --target ]; do shift; done\n'
                    'mkdir -p "$2/cmake/data/bin"\nfor t in cmake ctest; do printf \'#!/bin/bash\\necho "\'$t\' version '
                    + observed + '"\\necho more\\n\' > "$2/cmake/data/bin/$t"; chmod +x "$2/cmake/data/bin/$t"; done\n')
                fake.chmod(0o755)
                result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env={
                    'PATH': str(tools) + os.pathsep + os.environ['PATH'], 'RUNNER_TEMP': str(root), 'RUNNER_OS': system,
                    'GITHUB_PATH': str(root / 'path'), 'GITHUB_ENV': str(root / 'env')})
                self.assertEqual(accepted, result.returncode == 0, result.stderr)
                self.assertEqual(accepted, (root / 'path').exists())
                argv = (root / 'argv').read_text().split()
                self.assertLessEqual({'--require-hashes', '--only-binary', '--no-deps'}, set(argv))
                requirement = (root / 'codex-agent-cmake-requirements.txt').read_text()
                self.assertTrue(requirement.startswith('cmake==4.4.5 \\\n'), requirement)
                self.assertEqual(4, len(set(re.findall(r'--hash=sha256:([0-9a-f]{64})', requirement))))

    def test_windows_cpp_selects_exactly_the_reviewed_compiler(self):
        from ci import sdk_cpp_windows_policy
        shared = "    - if: inputs.component != 'cpp' || runner.os != 'Windows'\n      uses: ./.github/actions/setup-msvc\n"
        self.assertEqual(1, self.action.count("uses: ./.github/actions/setup-msvc\n"))
        self.assertIn(shared, self.action)
        own = self.action.split("    - if: inputs.component == 'cpp' && runner.os == 'Windows'\n", 1)[1].split("\n    - ", 1)[0]
        version = re.search(r'\$version = "([0-9.]+)"', own)[1]
        self.assertIn('{"' + version + '"}', Path(sdk_cpp_windows_policy.__file__).read_text())
        self.assertIn("Microsoft.VisualStudio.Component.VC." + version.rsplit(".", 1)[0] + ".x86.x64", own)
        self.assertIn("-vcvars_ver=$version", own)
        self.assertLess(self.action.index(own), self.action.index("    - id: execute\n"))

    def execute(self, step):
        code = self.block(step).split("python3 -B - <<'PY'\n", 1)[1].rsplit('PY', 1)[0]
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.environment, clear=True))
            if step == 'identity':
                stack.enter_context(patch('product_reuse._validate_plan', side_effect=lambda *args: json.loads(self.plan.read_text())))
                stack.enter_context(patch('product_reuse._consumer', return_value={'producer': {}}))
                stack.enter_context(patch('product_reuse._runtime_worker_checkout'))
            if step == 'execute':
                # Exercise the actual action callback, mocking only authenticated
                # capture and the native CLI's product boundary. No extra process.
                capability = object()
                def capture(argv, *, _continuation):
                    self.assertEqual(['capture', '--scope-inputs'], argv[:2])
                    flags = dict(zip(argv[2::2], argv[3::2]))
                    self.assertEqual('native-validation', flags['--family'])
                    self.assertEqual('71', flags['--preparation-artifact-id'])
                    self.assertEqual('78', flags['--artifact-id'])
                    self.assertEqual(self.environment.get('SDK_APPLE_VALIDATION_POLICY') or None,
                        flags.get('--sdk-apple-validation-policy'))
                    _continuation({'plan_path': self.plan, 'discovery_root': self.environment['DISCOVERY'],
                        'state_root': self.environment['STATE'], 'matrix': {'include': [
                            dict(self.current, component=self.environment['COMPONENT'])]}},
                        {'state_root': self.environment['PREPARATION_STATE'],
                         'matrix': json.loads(self.environment['PREPARATION_MATRIX'])},
                        {'completed_frozen': capability})
                def native(argv, *, _completed_frozen):
                    self.assertIs(capability, _completed_frozen)
                    self.assertNotIn('--completed-frozen-policy', argv)
                    # Existing argv assertions observe the CLI boundary, not a
                    # process launch in the shipped action.
                    subprocess.run([sys.executable, '-B', '-m', 'ci.sdk_workflow', 'native-validation', *argv],
                        cwd=os.environ['GITHUB_WORKSPACE'], env=os.environ, check=True)
                stack.enter_context(patch('ci.sdk_workflow._workflow_main', side_effect=capture))
                stack.enter_context(patch.object(worker, 'main', side_effect=native))
                stack.enter_context(patch.object(worker, 'host_classifier', return_value=self.environment['TARGET']))
            exec(compile(textwrap.dedent(code), '<action-' + step + '>', 'exec'), {})

    def elections(self):
        worker.validate_worker_elections({'plan_path': self.plan, 'matrix': json.loads(self.environment['MATRIX'])},
            {'matrix': json.loads(self.environment['PREPARATION_MATRIX'])}, self.environment)

    @staticmethod
    def worker_environment(root, producer, destination, environ):
        # Shared checkout/process environment is an explicit mock seam.
        return dict(environ, PYTHONPYCACHEPREFIX=str(destination / 'python-bytecode'),
                    PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PYTHONSAFEPATH='1',
                    PYTHONPATH=str(root))

    def test_policy_is_exact_caller_input_and_rejects_missing_required_values_before_output(self):
        self.execute('policy')
        self.assertEqual('sha256=' + self.environment['POLICY_SHA256'] + '\n', self.output.read_text())
        for field in ('evidence', 'publicKey', 'javaExecutable'):
            for value in (None, 'relative/path'):
                with self.subTest(field=field, value=value):
                    policy = dict(self.policy, **{field: value})
                    self.policy_path.write_bytes(canonical_json_bytes(policy))
                    self.output.unlink(missing_ok=True)
                    with self.assertRaises(ValueError):
                        self.execute('policy')
                    self.assertFalse(self.output.exists())
        for policy in (dict(self.policy, extra='unknown'), dict(self.policy, keysDirectory=None),
                       dict(self.policy, requiredTrustDomain='development')):
            self.policy_path.write_bytes(canonical_json_bytes(policy))
            with self.assertRaises(ValueError):
                self.execute('policy')
            self.assertFalse(self.output.exists())

    def test_execution_accepts_original_pretty_plan_but_rejects_unsafe_json(self):
        # impact-plan.json is authenticated as original bytes, not canonicalized.
        plan = json.loads(self.plan.read_bytes())
        original = (json.dumps(plan, indent=2) + '\n').encode()
        self.plan.write_bytes(original)
        with patch('subprocess.run') as run:
            self.execute('execute')
        run.assert_called_once()
        self.assertEqual(original, self.plan.read_bytes())
        for raw in (b'{"validationTree":"a","validationTree":"b"}',
                    b'{"validationTree":1.5}'):
            with self.subTest(raw=raw):
                self.plan.write_bytes(raw)
                with patch('subprocess.run') as run, self.assertRaises(ValueError):
                    self.execute('execute')
                run.assert_not_called()
        original_path = self.root / 'original-plan.json'
        original_path.write_bytes(original)
        self.plan.unlink()
        self.plan.symlink_to(original_path)
        with patch('subprocess.run') as run, self.assertRaises((OSError, ValueError)):
            self.execute('execute')
        run.assert_not_called()

    def test_rust_provisions_only_locked_consumer_dependencies_before_offline_execution(self):
        block = self.block('rust-dependencies')
        self.assertIn("if: inputs.component == 'rust'", block)
        command = block.split('      run: ', 1)[1].strip()
        self.assertEqual('cargo fetch --manifest-path "$GITHUB_WORKSPACE/codex-agent-bindings/rust/consumer/Cargo.toml" --locked', command)
        self.assertLess(self.action.index('uses: dtolnay/rust-toolchain@'), self.action.index('- id: rust-dependencies'))
        self.assertLess(self.action.index('- id: rust-dependencies'), self.action.index('- id: execute'))
        # The online setup only fills Cargo's checksum-verified cache; the
        # imported package consumer still resolves and executes offline.
        self.assertIn('"--locked", "--offline"', (ROOT / 'ci/native_wrappers.py').read_text())

    def test_rust_consumer_uses_the_existing_sdk_dependency_pins(self):
        root = ROOT / 'codex-agent-bindings/rust'
        sdk = tomllib.loads((root / 'Cargo.lock').read_text())['package']
        consumer = tomllib.loads((root / 'consumer/Cargo.lock').read_text())['package']
        self.assertEqual(sdk, [row for row in consumer if row['name'] != 'codex-agent-rust-consumer'])

    def test_elections_match_actual_host_for_all_five_hosts_before_output(self):
        for host, values in native_wrappers.HOSTS.items():
            with self.subTest(host=host), patch.object(native_wrappers, 'host_classifier', return_value=host):
                self.environment['TARGET'] = host
                self.current.update(target=host, runnerOs=values[2], runnerArch=values[3])
                self.matrices()
                self.output.unlink(missing_ok=True)
                with patch.object(worker, 'host_classifier', return_value=host):
                    self.elections()
                self.execute('identity')
                self.assertEqual('key_hex=' + 'a' * 64 + '\npolicy_revision=' + 'c' * 40 + '\n', self.output.read_text())

    def test_wrong_election_duplicate_preparation_host_and_policy_swap_fail_without_output(self):
        cases = [('current-key', lambda: self.current.update(buildKey='sha256:' + '0' * 64)),
                 ('preparation-target', lambda: self.preparation.update(target='linux-x64')),
                 ('current-host', lambda: self.current.update(runnerArch='ARM64')),
                 ('actual-host', lambda: self.environment.update(TARGET='macos-arm64')),
                 ('tree', lambda: self.environment.update(TREE='0' * 40)),
                 ('policy', lambda: self.policy_path.write_bytes(canonical_json_bytes(dict(self.policy, evidence='/changed'))))]
        for label, mutate in cases:
            with self.subTest(label=label):
                current, preparation, environment = deepcopy(self.current), deepcopy(self.preparation), dict(self.environment)
                mutate()
                self.matrices()
                with patch.object(native_wrappers, 'host_classifier', return_value='linux-x64'), \
                        patch.object(worker, 'host_classifier', return_value='linux-x64'), self.assertRaises(ValueError):
                    self.elections()
                    self.execute('identity')
                self.assertFalse(self.output.exists())
                self.current, self.preparation, self.environment = current, preparation, environment
                self.policy_path.write_bytes(canonical_json_bytes(self.policy))
        self.matrices(preparation=[self.preparation, self.preparation])
        with patch.object(worker, 'host_classifier', return_value='linux-x64'), self.assertRaises(ValueError):
            self.elections()

    def test_tool_setup_preflight_rejects_unauthorized_or_dispatch_plan(self):
        original = json.loads(self.plan.read_text())
        for change in ({'remoteBuildAuthorized': False}, {'event': 'workflow_dispatch'}):
            with self.subTest(change=change), patch.object(native_wrappers, 'host_classifier', return_value='linux-x64'):
                self.plan.write_bytes(canonical_json_bytes({**original, **change}))
                with self.assertRaisesRegex(ValueError, 'authorized PR or merge-group'):
                    self.execute('identity')
                self.assertFalse(self.output.exists())
        self.assertFalse(self.output.exists())

    def test_fixed_controller_forwards_original_inputs_and_exact_caller_policy(self):
        self.environment.update(DOTNET_EXECUTABLE='/caller/dotnet', DART_EXECUTABLE='/caller/dart', DART_PACKAGE_CONFIG='/caller/package.json')
        with patch('subprocess.run') as run:
            self.execute('execute')
        command = run.call_args.args[0]
        self.assertEqual([sys.executable, '-B', '-m', 'ci.sdk_workflow', 'native-validation'], command[:5])
        arguments = dict(zip(command[5::2], command[6::2]))
        for flag, variable in (('state-root', 'STATE'), ('preparation-state-root', 'PREPARATION_STATE'),
                ('prepared-artifact-id', 'PREPARED_ARTIFACT_ID'), ('sdk-inputs-artifact-sha256', 'SDK_INPUTS_SHA256'),
                ('expected-build-key', 'BUILD_KEY'), ('target', 'TARGET'), ('policy-revision', 'POLICY_REVISION')):
            self.assertEqual(self.environment[variable], arguments['--' + flag])
        self.assertEqual(self.environment['RUNTIME_AUTHORIZATION'], arguments['--runtime-authorization'])
        for flag, field in (('tooling-evidence', 'evidence'), ('tooling-public-key', 'publicKey'),
                ('java-executable', 'javaExecutable'), ('tooling-keyring', 'keyring'), ('tooling-keys-directory', 'keysDirectory')):
            self.assertEqual(self.policy[field], arguments['--' + flag])
        self.assertEqual('/caller/package.json', arguments['--dart-package-config'])
        self.assertEqual(str(self.root / 'build/sdk-worker'), arguments['--destination'])
        self.assertEqual(str(self.root), run.call_args.kwargs['cwd'])
        self.assertTrue(run.call_args.kwargs['check'])
        self.assertNotIn('shell', run.call_args.kwargs)
        self.policy_path.write_bytes(canonical_json_bytes(dict(self.policy, evidence='/changed')))
        with patch('subprocess.run') as run, self.assertRaises(ValueError):
            self.execute('execute')
        run.assert_not_called()

    def test_host_authorization_uses_independent_policy_before_platform_setup(self):
        policy = {"unitFixture": "independent caller, not transported state"}
        self.environment.update(AUTHORIZATION_POLICY=json.dumps(policy), RUNNER_TEMP=str(self.root))
        path = self.root / 'sdk-runtime-authorization'
        with patch('ci.sdk_native_validation_workflow.capture_runtime_authorization', return_value=path) as capture:
            self.execute('runtime-authorization')
        capture.assert_called_once_with(policy, 'linux-x64', path, token='caller-token')
        self.assertEqual('path=' + str(path) + '\n', self.output.read_text())
        self.assertLess(self.action.index('- id: identity'), self.action.index('- id: runtime-authorization'))
        self.assertLess(self.action.index('- id: runtime-authorization'), self.action.index('uses: ./.github/actions/setup-kmp'))

    def test_paired_capture_shell_preserves_optional_wave_and_policy(self):
        action = collapse((ROOT / '.github/actions/capture-runtime-state/action.yml').read_text())
        script = textwrap.dedent(action.split('        script: |\n', 1)[1])
        binary = self.root / 'bin'
        binary.mkdir()
        stub = binary / 'python3'
        stub.write_text('#!/bin/sh\nprintf \'%s\\0\' "$@" >> "$RECORDED_ARGS"\n')
        stub.chmod(0o700)
        recorded = self.root / 'argv'
        for wave, apple_policy in ((wave, policy) for wave in ('', '4')
                                   for policy in ('', '/caller policies/apple validation.json')):
            environment = dict(self.environment, PATH=str(binary), ARTIFACT_ID='78', ARTIFACT_SHA256='sha256:' + '8' * 64,
                STATE_WAVE='0', SDK_STATE_WAVE=wave, SDK_APPLE_VALIDATION_POLICY=apple_policy,
                PLAN_DIRECTORY=str(self.root), STATE_PRODUCT='sdk', SDK_FAMILY='native-validation',
                PREFLIGHT_WAVE='', CONTINUATION='', COMPONENT='', PHASE='', TARGET='', BUILD_KEY='',
                PREPARATION_ARTIFACT_ID='71', PREPARATION_ARTIFACT_SHA256='sha256:' + '7' * 64,
                PREPARATION_PHASE='package', PREPARATION_STATE_WAVE='0', PREPARATION_SDK_STATE_WAVE=wave,
                CODEX_AGENT_COMPLETED_REUSE_POLICY='/caller policies/completed.json',
                RECORDED_ARGS=str(recorded))
            recorded.unlink(missing_ok=True)
            completed = subprocess.run([shutil.which('bash'), '-c', script], env=environment, capture_output=True, text=True)
            self.assertEqual(0, completed.returncode, completed.stderr)
            arguments = recorded.read_bytes().decode().split('\0')[:-1]
            self.assertEqual(['-B', '-m', 'ci.sdk_workflow', 'capture'], arguments[:4])
            self.assertEqual(1, arguments.count('ci.sdk_workflow'))
            self.assertEqual(1, arguments.count('--scope-inputs'))
            arguments.remove('--scope-inputs')
            flags = dict(zip(arguments[4::2], arguments[5::2]))
            self.assertEqual('native-validation', flags['--family'])
            self.assertEqual('78', flags['--artifact-id'])
            self.assertEqual('71', flags['--preparation-artifact-id'])
            self.assertEqual('sha256:' + '7' * 64, flags['--preparation-artifact-sha256'])
            self.assertEqual('package', flags['--preparation-phase'])
            self.assertEqual(str(self.policy_path), flags['--sdk-validation-tooling'])
            self.assertEqual(wave or None, flags.get('--sdk-state-wave'))
            self.assertEqual(wave or None, flags.get('--preparation-sdk-state-wave'))
            self.assertEqual(apple_policy or None, flags.get('--sdk-apple-validation-policy'))
            self.assertEqual('/caller policies/completed.json', flags['--completed-frozen-policy'])
            self.assertEqual(str(self.root / 'build/native-preparation-input'), flags['--preparation-destination'])
        for invalid in ({'SDK_FAMILY': 'native-package'}, {'PREPARATION_ARTIFACT_ID': ''}, {'PREFLIGHT_WAVE': '4'}):
            recorded.unlink(missing_ok=True)
            completed = subprocess.run([shutil.which('bash'), '-c', script], env={**environment, **invalid}, capture_output=True)
            self.assertNotEqual(0, completed.returncode)
            self.assertFalse(recorded.exists())

    def test_dart_preflight_requires_external_existing_config_or_populated_cache(self):
        with tempfile.TemporaryDirectory(prefix='caller-dart-') as temporary:
            external = Path(temporary).resolve()
            cache = external / 'pub-cache'
            cache.mkdir()
            (cache / 'cached-package').mkdir()
            config = external / 'package_config.json'
            config.write_text('{"configVersion":2,"packages":[]}\n')
            self.environment.update(DART_PUB_CACHE=str(cache))
            self.execute('dart-inputs')
            self.environment.update(DART_PACKAGE_CONFIG=str(config), DART_PUB_CACHE='')
            self.execute('dart-inputs')
            linked = external / 'linked-cache'
            linked.symlink_to(cache, target_is_directory=True)
            empty = external / 'empty-cache'
            empty.mkdir()
            for config_value, cache_value in (('', ''), ('', 'relative/cache'), ('', str(empty)),
                    ('', str(linked)), ('', str(self.root)), (str(self.plan), ''),
                    (str(external / 'missing.json'), '')):
                with self.subTest(config=config_value, cache=cache_value), patch('subprocess.run') as run:
                    self.environment.update(DART_PACKAGE_CONFIG=config_value, DART_PUB_CACHE=cache_value)
                    with self.assertRaises((ValueError, OSError)):
                        self.execute('dart-inputs')
                    run.assert_not_called()
            self.assertFalse(self.output.exists())

    def test_dart_uses_fixed_offline_provisioner_once_before_controller_without_checkout_writes(self):
        with tempfile.TemporaryDirectory(prefix='caller-dart-') as temporary:
            external = Path(temporary).resolve()
            dart = external / 'dart'
            dart.write_bytes(b'caller installed tool')
            cache = external / 'pub-cache'
            cache.mkdir()
            (cache / 'cached-package').mkdir()
            self.environment.update(COMPONENT='dart', DART_PUB_CACHE=str(cache), RUNNER_TEMP=str(external))
            self.execute('dart-inputs')
            events = []
            def process(command, **kwargs):
                events.append(command)
                self.assertEqual(str(cache), kwargs['env']['PUB_CACHE'])
                if command[2].endswith('provision_dependencies.py'):
                    flags = dict(zip(command[3::2], command[4::2]))
                    self.assertEqual(str(dart), flags['--dart-executable'])
                    self.assertEqual(str(cache), flags['--pub-cache'])
                    output = Path(flags['--output'])
                    self.assertTrue(output.is_relative_to(external))
                    self.assertFalse(output.exists())
                    self.assertEqual('dart_diagnostics=' + str(output) + '\n', self.output.read_text())
                    self.assertEqual(str(output.parent / 'python-bytecode'), kwargs['env']['PYTHONPYCACHEPREFIX'])
                    self.assertFalse(Path(kwargs['env']['PYTHONPYCACHEPREFIX']).exists())
                    self.assertEqual('1', kwargs['env']['PYTHONDONTWRITEBYTECODE'])
                    self.assertEqual('1', kwargs['env']['PYTHONNOUSERSITE'])
                    self.assertEqual('1', kwargs['env']['PYTHONSAFEPATH'])
                    output.mkdir()
                    (output / 'package_config.json').write_text('mocked provisioner output\n')
                return subprocess.CompletedProcess(command, 0)
            with patch('shutil.which', return_value=str(dart)), \
                    patch('ci.product_reuse._worker_process_environment', side_effect=self.worker_environment) as environment_guard, \
                    patch('ci.product_reuse._runtime_worker_checkout', side_effect=lambda *args: events.append('checkout')) as checkout, \
                    patch('subprocess.run', side_effect=process) as run:
                self.execute('execute')
            self.assertEqual(2, run.call_count)
            environment_guard.assert_called_once()
            self.assertEqual((self.root, {'commit': 'c' * 40, 'tree': 'b' * 40}), environment_guard.call_args.args[:2])
            self.assertEqual('checkout', events[0])
            self.assertEqual('checkout', events[2])
            checkout.assert_called_with(self.root, {'commit': 'c' * 40, 'tree': 'b' * 40})
            self.assertEqual([sys.executable, '-B', str(self.root / 'codex-agent-bindings/dart/tool/provision_dependencies.py')], events[1][:3])
            arguments = dict(zip(events[3][5::2], events[3][6::2]))
            self.assertEqual(str(dart), arguments['--dart-executable'])
            self.assertEqual('mocked provisioner output\n', Path(arguments['--dart-package-config']).read_text())
            self.assertFalse((self.root / '.dart_tool').exists())
            self.assertFalse((self.root / 'codex-agent-bindings').exists())

    def test_dart_explicit_config_skips_provisioning_and_failed_provision_or_checkout_never_launches_controller(self):
        with tempfile.TemporaryDirectory(prefix='caller-dart-') as temporary:
            external = Path(temporary).resolve()
            dart = external / 'dart'
            dart.write_bytes(b'caller installed tool')
            config = external / 'config.json'
            config.write_bytes(b'caller original config\n')
            cache = external / 'cache'
            cache.mkdir()
            (cache / 'cached-package').mkdir()
            self.environment.update(COMPONENT='dart', DART_EXECUTABLE=str(dart),
                DART_PACKAGE_CONFIG=str(config), RUNNER_TEMP=str(external), DART_PUB_CACHE=str(cache))
            with patch('subprocess.run', side_effect=lambda *args, **kwargs:
                       self.assertEqual(str(cache), kwargs['env']['PUB_CACHE'])) as run:
                self.execute('execute')
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual('native-validation', command[4])
            self.assertEqual(str(config), command[command.index('--dart-package-config') + 1])
            self.assertEqual(b'caller original config\n', config.read_bytes())
            self.assertFalse(self.output.exists())
            self.environment['DART_EXECUTABLE'] = ''
            with patch('shutil.which', return_value=None), patch('subprocess.run') as run, self.assertRaisesRegex(ValueError, 'installed pinned Dart'):
                self.execute('execute')
            run.assert_not_called()
            self.environment['DART_EXECUTABLE'] = str(dart)
            self.environment['DART_PACKAGE_CONFIG'] = ''
            for failure in ('provision', 'checkout', 'bytecode'):
                self.output.unlink(missing_ok=True)
                def process(command, **kwargs):
                    if failure == 'provision':
                        raise subprocess.CalledProcessError(1, command)
                    if failure == 'bytecode':
                        Path(kwargs['env']['PYTHONPYCACHEPREFIX']).mkdir()
                with self.subTest(failure=failure), \
                        patch('ci.product_reuse._worker_process_environment', side_effect=self.worker_environment), \
                        patch('ci.product_reuse._runtime_worker_checkout', side_effect=([None, ValueError('source changed')] if failure == 'checkout' else None)), \
                        patch('subprocess.run', side_effect=process) as run, \
                        self.assertRaises((ValueError, subprocess.CalledProcessError)) as rejected:
                    self.execute('execute')
                if failure == 'bytecode':
                    self.assertIn('private Python bytecode namespace was modified', str(rejected.exception))
                run.assert_called_once()
                self.assertTrue(run.call_args.args[0][2].endswith('provision_dependencies.py'))
                command = run.call_args.args[0]
                chosen_output = command[command.index('--output') + 1]
                self.assertEqual('dart_diagnostics=' + chosen_output + '\n', self.output.read_text())

    def test_dart_diagnostics_upload_is_separate_exact_and_attempt_qualified_on_failure(self):
        block = self.action.split('    - name: Retain exact external Dart provisioning diagnostics, including failures\n', 1)[1].split('\n    - ', 1)[0]
        self.assertIn("if: always() && steps.identity.outcome == 'success' && steps.execute.outputs.dart_diagnostics != ''", block)
        self.assertIn('uses: actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a', block)
        self.assertIn('name: codex-agent-sdk-dart-dependencies-validation-${{ inputs.target }}-${{ steps.identity.outputs.key_hex }}-${{ inputs.tree }}-attempt-${{ github.run_attempt }}', block)
        self.assertIn('path: ${{ steps.execute.outputs.dart_diagnostics }}\n', block)
        self.assertIn('include-hidden-files: true', block)
        self.assertIn('overwrite: false', block)
        self.assertNotIn('build/sdk-worker', block)
        self.assertNotIn('RUNNER_TEMP', block)

    def test_authorized_setup_then_one_capture_execution_scope_and_consumed_upload(self):
        action = self.action
        self.assertLess(action.index('- id: policy'), action.index('- id: identity'))
        self.assertLess(action.index('- id: dart-inputs'), action.index('- id: identity'))
        self.assertIn("if: inputs.component == 'dart'", self.block('dart-inputs'))
        self.assertNotIn('- id: captured', action)
        self.assertNotIn('- id: preparation', action)
        execute = self.block('execute')
        self.assertIn('uses: ./.github/actions/hydrated-evidence-cache', execute)
        self.assertIn('mode: execute', execute)
        self.assertIn("_continuation=validate", execute)
        self.assertIn("_completed_frozen=semantic.get('completed_frozen')", execute)
        self.assertNotIn("'completed-frozen-policy']", execute)
        self.assertLess(execute.index('validate_worker_elections(current, prepared, os.environ)'),
                        execute.index('subprocess.run('))
        self.assertLess(execute.index('validate_worker_elections(current, prepared, os.environ)'),
                        execute.index('native_main(['))
        self.assertLess(action.index('- id: identity'), action.index('./.github/actions/setup-kmp'))
        self.assertLess(action.index('./.github/actions/setup-kmp'), action.index('- id: execute'))
        self.assertIn("_validate_plan(Path(os.environ['PLAN']), root)", self.block('identity'))
        self.assertIn("plan['remoteBuildAuthorized'] is not True", self.block('identity'))
        self.assertIn("_runtime_worker_checkout(root, _consumer(plan, os.environ)['producer'])", self.block('identity'))
        self.assertIn("product-worker: 'true'", action)
        self.assertIn("cache-read-only: 'true'", action)
        self.assertIn('path: |\n          build/sdk-worker\n', action)
        for name in ('inputs', 'runtime-stages', 'package-inputs', 'prepared-upload/original',
                     'prepared-upload/transport.zip'):
            self.assertIn("${{ steps.execute.outcome == 'success' && '!build/sdk-worker/" + name + "' || '' }}", action)
        for kept in ('shard', 'sdk-validation-evidence', 'prepared-upload/capture-transport.json', 'worker', 'failed-validation'):
            self.assertNotIn('!build/sdk-worker/' + kept, action)
        self.assertIn('name: codex-agent-sdk-worker-${{ inputs.component }}-validation-${{ inputs.target }}-${{ steps.identity.outputs.key_hex }}-${{ inputs.tree }}-attempt-${{ github.run_attempt }}', action)
        self.assertIn("if: always() && steps.identity.outcome == 'success'", action)
        self.assertIn('overwrite: false', action)
        # Only the small original plan uses download-artifact; product state is
        # captured by the authenticated/scoped shared reader, never bulk-forwarded.
        self.assertEqual(1, action.count('uses: actions/download-artifact@'))
        for forbidden in ('dotnet restore', 'dart pub get', 'native-prepare --', 'run: ./gradlew'):
            self.assertNotIn(forbidden, action)

    def test_optional_apple_policy_is_forwarded_only_when_supplied(self):
        self.assertIn("  sdk-apple-validation-policy:\n    default: ''", self.action)
        self.assertIn('SDK_APPLE_VALIDATION_POLICY: ${{ inputs.sdk-apple-validation-policy }}', self.block('execute'))
        for policy in ('', '/caller policies/apple validation.json'):
            with self.subTest(policy=policy), patch('subprocess.run') as run:
                self.environment['SDK_APPLE_VALIDATION_POLICY'] = policy
                self.execute('execute')
            command = run.call_args.args[0]
            fields = dict(zip(command[5::2], command[6::2]))
            self.assertEqual(policy or None, fields.get('--sdk-apple-validation-policy'))
            self.assertEqual(self.environment['PREPARATION_STATE'], fields['--preparation-state-root'])


if __name__ == '__main__':
    unittest.main()
