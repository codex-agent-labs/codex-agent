"""Dependency-seed control checks, not genuine Gradle/product acceptance."""

from pathlib import Path, PureWindowsPath
import subprocess
import json
import os
import shutil
import tempfile
import sys
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from ci.products import gradle_bootstrap as bootstrap


class SdkDependencySeedTest(unittest.TestCase):
    def test_non_gradle_process_keeps_guards_without_provisioning_gradle(self):
        from ci import product_reuse as worker
        root = Path(__file__).resolve().parents[2]
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
        with tempfile.TemporaryDirectory() as temporary, patch.object(worker, '_runtime_worker_checkout') as checkout:
            private = Path(temporary).resolve()
            home = private / 'absent-gradle'
            environment = {'GRADLE_USER_HOME': str(home), 'PYTHONHOME': 'untrusted',
                'PYTHONPATH': 'untrusted'}
            safe = worker._worker_process_environment(root, {'commit': commit}, private, environment)
            checkout.assert_called_once_with(root, {'commit': commit})
            self.assertNotIn('PYTHONHOME', safe)
            self.assertEqual(os.pathsep.join((str(root), str(root / 'ci'))), safe['PYTHONPATH'])
            self.assertEqual('1', safe['PYTHONSAFEPATH'])
            self.assertFalse(home.exists())
            # The real Gradle caller still requires its pinned installed distribution.
            with self.assertRaisesRegex(ValueError, 'Preprovisioned Gradle wrapper cache'):
                worker._runtime_worker_environment(root, {'commit': commit}, private, environment)
            with self.assertRaisesRegex(ValueError, 'injected execution option'):
                worker._worker_process_environment(root, {'commit': commit}, private,
                    {**environment, 'JAVA_TOOL_OPTIONS': '-agentlib:untrusted'})
            home.mkdir()
            (home / 'init.gradle').write_bytes(b'untrusted initialization')
            with self.assertRaisesRegex(ValueError, 'external Gradle initialization'):
                worker._worker_process_environment(root, {'commit': commit}, private, environment)

    def test_safe_worker_python_supports_gradle_script_entrypoint_without_cwd_imports(self):
        from ci import product_reuse as worker
        root = Path(__file__).resolve().parents[2]
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary).resolve()
            (private / 'products.py').write_text('raise AssertionError("untrusted cwd was imported")\n')
            with patch.object(worker, '_runtime_worker_checkout'), \
                    patch('products.gradle_bootstrap.require_preprovisioned_gradle'):
                environment, _ = worker._runtime_worker_environment(root, {'commit': commit}, private / 'worker',
                    {**os.environ, 'GRADLE_USER_HOME': str(private / 'gradle'), 'PYTHONPATH': str(private)})
            self.assertEqual(os.pathsep.join((str(root), str(root / 'ci'))), environment['PYTHONPATH'])
            for key in ('PYTHONSAFEPATH', 'PYTHONNOUSERSITE', 'PYTHONDONTWRITEBYTECODE'):
                self.assertEqual('1', environment[key])
            command = [sys.executable, '-B', str(root / 'ci/native_wrappers.py'), '--help']
            before = subprocess.run(command, cwd=private, env={**environment, 'PYTHONPATH': str(root)},
                capture_output=True, text=True)
            self.assertNotEqual(0, before.returncode)
            self.assertIn("No module named 'products'", before.stderr)
            after = subprocess.run(command, cwd=private, env=environment, capture_output=True, text=True)
            self.assertEqual(0, after.returncode, after.stderr)
            self.assertIn('usage:', after.stdout)
            self.assertFalse((private / 'worker/python-bytecode').exists())

    def test_script_launch_seeds_without_repository_package_on_python_path(self):
        # Direct CI entry points put ci/, not the checkout root, on sys.path.
        script = r'''
import sys
from pathlib import Path
from unittest.mock import patch
import subprocess
sys.path.insert(0, sys.argv[1])
from products import gradle_bootstrap as bootstrap
root = Path.cwd()
wrapper = root / "gradlew"
wrapper.write_bytes(b"synthetic wrapper")
metadata = sys.argv[2].encode()
with patch.object(bootstrap, "git_regular_blob_bytes", side_effect=lambda *a, **k:
        metadata if a[2].endswith(".xml") else b"// exact Git fixture\n"), \
        patch.object(bootstrap.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
    bootstrap.seed_sdk_gradle_dependencies(root, "a" * 40, wrapper, {}, root / "seed")
    assert run.call_count == 1
    assert "--dependency-verification=strict" in run.call_args.args[0]
try:
    bootstrap.seed_sdk_maven_binary_dependencies(root, "a" * 40, wrapper, {}, root / "maven", {})
except KeyError as error:
    assert error.args == ("codexAgent.component",)
else:
    raise AssertionError("Missing Maven component accepted")
with patch.object(bootstrap, "git_regular_blob_bytes", side_effect=ValueError("Git boundary reached")):
    try:
        bootstrap.seed_sdk_ios_native_distribution(root, "a" * 40, wrapper, {}, root / "ios")
    except ValueError as error:
        assert str(error) == "Git boundary reached"
    else:
        raise AssertionError("Missing original Git bytes accepted")
assert "ci" not in sys.modules
'''
        with tempfile.TemporaryDirectory() as temporary:
            subprocess.run([sys.executable, "-I", "-B", "-c", script,
                str(Path(__file__).resolve().parents[1]), self.metadata("same").decode()],
                cwd=temporary, check=True, capture_output=True, text=True)

    def test_completed_seed_is_reused_only_in_process_with_unchanged_dependencies(self):
        from ci.products.restore import verification_session
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cache = root / 'gradle-cache'
            modules = cache / 'caches/modules-2'
            modules.mkdir(parents=True)
            dependency = modules / 'dependency'
            dependency.write_bytes(b'original')
            wrapper = root / 'gradlew'
            wrapper.write_bytes(b'wrapper fixture')
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=lambda *a, **k:
                    self.metadata('same') if a[2].endswith('.xml') else b'// Git input\n'), \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                def seed(index):
                    bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, wrapper,
                        {'GRADLE_USER_HOME': str(cache)}, root / f'seed-{index}')
                with verification_session():
                    seed(1)
                    seed(2)
                    self.assertEqual(1, run.call_count)
                    self.assertTrue(json.loads((root / 'seed-2/seed-timing.json').read_text())['reusedInProcess'])
                    dependency.write_bytes(b'changed')
                    seed(3)
                    self.assertEqual(2, run.call_count)
                with verification_session():
                    seed(4)
                self.assertEqual(3, run.call_count)

    def test_exact_git_fixture_merges_all_pins_and_only_resolves_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            namespace = {'v': 'https://schema.gradle.org/dependency-verification'}
            document = ET.fromstring(self.metadata('first'))
            for name in ('second', 'sdk'):
                document.find('v:components', namespace).extend(
                    ET.fromstring(self.metadata(name)).find('v:components', namespace))

            def blob(repository, revision, relative, **limits):
                self.assertEqual((root, 'a' * 40), (repository, revision))
                if relative.endswith('.xml'):
                    self.assertEqual('.github/actions/sdk-ios-binary-worker/verification-metadata.xml', relative)
                    return ET.tostring(document)
                return b'// exact Git build input\n'

            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=blob), \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                destination = root / 'seed'
                bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, root / 'gradlew', {}, destination)
            metadata = ET.parse(destination / 'gradle/build-logic/gradle/verification-metadata.xml')
            self.assertIn(b'<verification-metadata xmlns=',
                (destination / 'gradle/build-logic/gradle/verification-metadata.xml').read_bytes())
            namespace = {'v': 'https://schema.gradle.org/dependency-verification'}
            self.assertEqual(['first', 'sdk', 'second'], [item.get('name') for item in
                metadata.findall('v:components/v:component', namespace)])
            command = run.call_args.args[0]
            self.assertIn('--dependency-verification=strict', command)
            self.assertIn('resolveSdkBuildDependencies', command)
            self.assertNotIn('ciProductPhase', command)
            self.assertNotIn('compileKotlin', command)
            self.assertIn("'kotlinCompilerClasspath'", bootstrap._SDK_SEED_SCRIPT)
            self.assertNotIn("kotlinAbiValidationCompatClasspath", bootstrap._SDK_SEED_SCRIPT)
            self.assertNotIn("findAll", bootstrap._SDK_SEED_SCRIPT)

    def _seed_with_exits(self, exits):
        """Run the real seed against a fake Gradle that writes one line per attempt."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        calls = []

        def fake_run(command, *, stdout, **kwargs):
            calls.append(command)
            stdout.write(f'attempt {len(calls)}\n'.encode())
            return subprocess.CompletedProcess(command, exits[len(calls) - 1])

        destination = root / 'seed'
        with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=lambda *a, **k:
                self.metadata('same') if a[2].endswith('.xml') else b'// Git input\n'), \
                patch.object(bootstrap.subprocess, 'run', side_effect=fake_run), \
                patch.object(bootstrap.time, 'sleep') as sleep:
            try:
                bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, root / 'gradlew', {}, destination)
            except ValueError as error:
                return destination, calls, sleep, error
        return destination, calls, sleep, None

    def test_online_seed_retries_gradle_failures_then_succeeds(self):
        destination, calls, sleep, error = self._seed_with_exits([1, 1, 0])
        self.assertIsNone(error)
        self.assertEqual(3, len(calls))
        self.assertTrue(all(command == calls[0] for command in calls))
        self.assertIn('--stacktrace', calls[0])
        self.assertEqual([(10,), (30,)], [call.args for call in sleep.call_args_list])
        self.assertEqual(b'attempt 1\n', (destination / 'gradle-attempt-1.log').read_bytes())
        self.assertEqual(b'attempt 2\n', (destination / 'gradle-attempt-2.log').read_bytes())
        self.assertEqual(b'attempt 3\n', (destination / 'gradle.log').read_bytes())
        self.assertFalse(json.loads((destination / 'seed-timing.json').read_text())['reusedInProcess'])

    def test_online_seed_fails_after_three_gradle_failures_pointing_at_last_log(self):
        destination, calls, sleep, error = self._seed_with_exits([1, 1, 1])
        self.assertEqual(3, len(calls))
        self.assertEqual(2, sleep.call_count)
        self.assertRegex(str(error), r'^Pinned SDK dependency seeding failed after 3 attempts; see ')
        self.assertTrue(str(error).endswith(str(destination / 'gradle.log')))
        self.assertEqual(b'attempt 3\n', (destination / 'gradle.log').read_bytes())
        self.assertEqual(['gradle-attempt-1.log', 'gradle-attempt-2.log', 'gradle.log'],
                         sorted(path.name for path in destination.glob('gradle*.log')))
        self.assertFalse((destination / 'seed-timing.json').exists())

    def test_first_success_runs_once_without_waiting(self):
        destination, calls, sleep, error = self._seed_with_exits([0])
        self.assertIsNone(error)
        self.assertEqual(1, len(calls))
        sleep.assert_not_called()
        self.assertEqual(['gradle.log'], sorted(path.name for path in destination.glob('gradle*.log')))

    def test_non_gradle_errors_are_never_retried(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            # Our own validation error, before Gradle starts.
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=ValueError('Git boundary reached')), \
                    patch.object(bootstrap.subprocess, 'run') as run, patch.object(bootstrap.time, 'sleep') as sleep:
                with self.assertRaisesRegex(ValueError, 'Git boundary reached'):
                    bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, root / 'gradlew', {}, root / 'seed')
            run.assert_not_called()
            sleep.assert_not_called()
            # A launch failure (no Gradle exit status) propagates on the first attempt.
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=lambda *a, **k:
                    self.metadata('same') if a[2].endswith('.xml') else b'// Git input\n'), \
                    patch.object(bootstrap.subprocess, 'run', side_effect=FileNotFoundError('java')) as run, \
                    patch.object(bootstrap.time, 'sleep') as sleep:
                with self.assertRaises(FileNotFoundError):
                    bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, root / 'gradlew', {}, root / 'seed-2')
            self.assertEqual(1, run.call_count)
            sleep.assert_not_called()

    @staticmethod
    def metadata(name, digest='a' * 64):
        return (f'<verification-metadata xmlns="https://schema.gradle.org/dependency-verification">'
                f'<configuration><verify-metadata>true</verify-metadata></configuration><components>'
                f'<component group="example" name="{name}" version="1.0.0"><artifact name="{name}.jar">'
                f'<sha256 value="{digest}"/></artifact></component></components></verification-metadata>').encode()

    def test_conflicting_pins_fail_before_gradle_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            namespace = {'v': 'https://schema.gradle.org/dependency-verification'}
            document = ET.fromstring(self.metadata('same'))
            document.find('v:components', namespace).extend(
                ET.fromstring(self.metadata('same', 'b' * 64)).find('v:components', namespace))
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=lambda *a, **k:
                    ET.tostring(document) if a[2].endswith('.xml') else b'// Git input\n'), \
                    patch.object(bootstrap.subprocess, 'run') as run:
                with self.assertRaisesRegex(ValueError, 'conflicting checksums'):
                    bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40, root / 'gradlew', {}, root / 'seed')
                run.assert_not_called()

    def test_windows_seed_reuses_direct_java_launcher_without_a_command_shell(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=lambda *a, **k:
                    self.metadata('same') if a[2].endswith('.xml') else b'// Git input\n'), \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                bootstrap.seed_sdk_gradle_dependencies(root, 'a' * 40,
                    PureWindowsPath(r'C:\checkout\gradlew.bat'), {'JAVA_HOME': r'C:\Java17'}, root / 'seed',
                    platform_name='nt')
            command = run.call_args.args[0]
            self.assertEqual([r'C:\Java17\bin\java.exe', '-Xmx64m', '-Xms64m',
                '-Dorg.gradle.appname=gradlew', '-jar', r'C:\checkout\gradle\wrapper\gradle-wrapper.jar'], command[:6])
            self.assertNotIn('--offline', command)
            self.assertIn('--dependency-verification=strict', command)
            self.assertNotIn('shell', run.call_args.kwargs)

    def test_native_setup_seeds_exact_catalog_ios_dependencies_without_product_tasks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            catalog = (b'[versions]\nkotlin="2.3.10"\ncoroutines="1.10.2"\n'
                b'serialization="1.9.0"\nokio="3.16.2"\n[libraries]\n'
                b'kotlinx-coroutines-core={module="org.jetbrains.kotlinx:kotlinx-coroutines-core",version.ref="coroutines"}\n'
                b'kotlinx-serialization-json={module="org.jetbrains.kotlinx:kotlinx-serialization-json",version.ref="serialization"}\n'
                b'okio={module="com.squareup.okio:okio",version.ref="okio"}\n')
            def blob(*args, **limits):
                self.assertEqual((root, 'a' * 40), args[:2])
                if args[2].endswith('.json'):
                    return (json.dumps({'schemaVersion': 1, 'host': 'macos_arm64', 'kotlinVersion': '2.3.10',
                        'dependencies': [{'name': name, 'treeSha256': 'sha256:' + 'a' * 64} for name in
                            ('libffi-3.3-1-macos-arm64', 'llvm-19-aarch64-macos-essentials-79')]},
                        sort_keys=True, separators=(',', ':')) + '\n').encode()
                return catalog if args[2].endswith('.toml') else self.metadata('native')
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=blob), \
                    patch('ci.products.toolchain._tree_digest', return_value='sha256:' + 'a' * 64), \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                bootstrap.seed_sdk_ios_native_distribution(root, 'a' * 40, root / 'gradlew',
                    {'KONAN_DATA_DIR': str(root)}, root / 'native')
            command = run.call_args.args[0]
            self.assertIn('downloadKotlinNativeDistribution', command)
            self.assertIn('resolveSdkIosDependencies', command)
            self.assertIn('--dependency-verification=strict', command)
            self.assertIn('-Pkotlin.native.distribution.type=prebuilt', command)
            self.assertNotIn('ciProductPhase', command)
            self.assertNotIn('compileKotlinIosArm64', command)
            self.assertNotIn('--offline', command)
            self.assertEqual(catalog, (root / 'native/gradle/libs.versions.toml').read_bytes())
            self.assertEqual(self.metadata('native'),
                (root / 'native/gradle/verification-metadata.xml').read_bytes())
            script = (root / 'native/build.gradle.kts').read_text()
            for dependency in ('libs.kotlinx.coroutines.core', 'libs.kotlinx.serialization.json', 'libs.okio'):
                self.assertIn(f'implementation({dependency})', script)
            self.assertIn('listOf("iosArm64CompileKlibraries", "iosSimulatorArm64CompileKlibraries", "kotlinCompilerClasspath", "kotlinKlibCommonizerClasspath", "allSourceSetsCompileDependenciesMetadata", "iosArm64CompilationDependenciesMetadata", "iosSimulatorArm64CompilationDependenciesMetadata")', script)
            self.assertIn('configurations.getByName(name).files', script)
            self.assertNotIn('dependsOn', script)
            self.assertNotIn('findAll', script)

    def test_android_seed_requires_authenticated_contract_locked_dependencies_and_strict_tools(self):
        from ci.products import contract_attestation
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            catalog = b'[versions]\nkotlin="2.3.10"\nagp="9.2.1"\n'
            payload = b'authenticated aar'
            import hashlib
            digest = 'sha256:' + hashlib.sha256(payload).hexdigest()
            module = b'{"variants":[{"files":[{"name":"codex-agent-core.aar","url":"core-0.8.0.aar"}]}]}'
            manifest = {'mavenFiles': [
                {'path': 'maven/example/core/0.8.0/core-0.8.0.aar', 'sha256': digest},
                {'path': 'maven/example/core/0.8.0/core-0.8.0.module',
                 'sha256': 'sha256:' + hashlib.sha256(module).hexdigest()},
            ]}
            def blob(*args, **limits):
                if args[2].endswith('.toml'): return catalog
                if args[2].endswith('.xml'): return self.metadata('native')
                return b'# exact authenticated dependency lock\n'
            def materialize(*args, **kwargs):
                self.assertEqual('release', kwargs['required_trust_domain'])
                self.assertEqual(('android',), kwargs['required_components'])
                self.assertEqual(root / 'gradle/release/product-signing-keys.json', kwargs['keyring'])
                target = args[5] / 'maven/example/core/0.8.0'
                target.mkdir(parents=True)
                (target / 'core-0.8.0.aar').write_bytes(payload)
                (target / 'core-0.8.0.module').write_bytes(module)
                return manifest
            properties = {'codexAgent.component': 'sdk-android', 'codexAgent.contractVersion': '0.8.0', **{
                'codexAgent.' + name: str(root / name) for name in
                ('contractPayload', 'contractMetadataReceipt', 'contractAttestation',
                 'contractAttestationSignature', 'contractPublicKey')}}
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=blob), \
                    patch.object(contract_attestation, 'materialize_contract_payload', side_effect=materialize), \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                destination = root / 'android-seed'
                bootstrap.seed_sdk_maven_binary_dependencies(root, 'a' * 40, root / 'gradlew',
                    {'GITHUB_ACTIONS': 'true'}, destination, properties)
            command = run.call_args.args[0]
            self.assertIn('resolveSdkAndroidDependencies', command)
            self.assertIn('--dependency-verification=strict', command)
            self.assertNotIn('ciProductPhase', command)
            self.assertNotIn('--offline', command)
            script = (destination / 'build.gradle.kts').read_text()
            self.assertIn('androidLintTool', script)
            self.assertIn('dependencyLocking { lockAllConfigurations() }', script)
            self.assertIn('Aapt2FromMaven.create(project) { null }', script)
            settings = (destination / 'settings.gradle.kts').read_text()
            self.assertIn('exclusiveContent', settings)
            self.assertIn('contract/maven', settings)
            metadata = (destination / 'gradle/verification-metadata.xml').read_bytes()
            self.assertIn(b'name="codex-agent-core.aar"', metadata)
            self.assertIn(digest.removeprefix('sha256:').encode(), metadata)

    def test_core_seed_uses_full_signed_contract_lock_and_only_main_dependencies(self):
        from ci.products import contract_attestation
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            requested = []
            def blob(*args, **limits):
                requested.append(args[2])
                if args[2].endswith('.toml'):
                    return b'[versions]\nkotlin="2.3.10"\nagp="9.2.1"\n'
                if args[2].endswith('.xml'): return self.metadata('native')
                return b'# exact facade authenticated lock\n'
            fields = {'codexAgent.component': 'sdk-core', 'codexAgent.contractVersion': '0.8.0', **{
                'codexAgent.' + name: str(root / name) for name in
                ('contractPayload', 'contractMetadataReceipt', 'contractAttestation',
                 'contractAttestationSignature', 'contractPublicKey')}}
            with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=blob), \
                    patch.object(contract_attestation, 'materialize_contract_payload',
                        return_value={'mavenFiles': []}) as materialize, \
                    patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                destination = root / 'core-seed'
                bootstrap.seed_sdk_maven_binary_dependencies(root, 'a' * 40, root / 'gradlew',
                    {}, destination, fields)
            self.assertIn('codex-agent-sdk/gradle-authenticated-contract.lockfile', requested)
            self.assertEqual(12, len(materialize.call_args.kwargs['required_components']))
            self.assertIn('node-wasm', materialize.call_args.kwargs['required_components'])
            command = run.call_args.args[0]
            self.assertIn('resolveSdkCoreDependencies', command)
            self.assertIn('--dependency-verification=strict', command)
            self.assertIn('-Pkotlin.native.distribution.type=prebuilt', command)
            self.assertNotIn('ciProductPhase', command)
            script = (destination / 'build.gradle.kts').read_text()
            for name in ('jsNpmAggregated', 'wasmJsNpmAggregated', 'kotlinKlibCommonizerClasspath',
                         'kotlinNativeBundleConfiguration', 'mingwX64CompileKlibraries',
                         'linuxArm64CompilationDependenciesMetadata'):
                self.assertIn('"' + name + '"', script)
            self.assertNotIn('findAll', script)

    def test_consumer_probe_uses_exact_target_template_and_rejects_changed_native_bytes(self):
        import hashlib
        from ci.products import contract_attestation
        from ci.products.toolchain import RUNTIME_VERIFICATION_METADATA
        from ci.products.sdk_facade_validation import FACADE_CONSUMER_TASKS
        repository = Path(__file__).resolve().parents[2]
        template = (repository / 'gradle/release/sdk-facade-consumer-template/build.gradle.kts').read_bytes()
        archive_name = 'kotlin-native-prebuilt-2.3.10-macos-aarch64.tar.gz'
        body = b'original independently pinned archive'
        digest = hashlib.sha256(body).hexdigest()
        metadata = (f'<verification-metadata xmlns="https://schema.gradle.org/dependency-verification">'
            '<configuration><verify-metadata>true</verify-metadata></configuration><components>'
            '<component group="org.jetbrains.kotlin" name="kotlin-native-prebuilt" version="2.3.10">'
            f'<artifact name="{archive_name}"><sha256 value="{digest}"/></artifact>'
            '</component></components></verification-metadata>').encode()
        for target in ('jvm', 'macos-arm64'):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                archive = root / 'original.tar.gz'
                archive.write_bytes(body)
                def blob(*args, **limits):
                    path = args[2]
                    if path.endswith('.toml'): return b'[versions]\nkotlin="2.3.10"\nagp="9.2.1"\n'
                    if path == RUNTIME_VERIFICATION_METADATA: return metadata
                    if path.endswith('.xml'): return self.metadata('native')
                    if path.endswith('build.gradle.kts'): return template
                    return b'# immutable dependency lock\n'
                fields = {'codexAgent.component': 'sdk-core', 'codexAgent.contractVersion': '0.8.0', **{
                    'codexAgent.' + name: str(root / name) for name in
                    ('contractPayload', 'contractMetadataReceipt', 'contractAttestation',
                     'contractAttestationSignature', 'contractPublicKey')}}
                with patch.object(bootstrap, 'git_regular_blob_bytes', side_effect=blob), \
                        patch.object(contract_attestation, 'materialize_contract_payload',
                            return_value={'mavenFiles': []}), \
                        patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run:
                    destination = root / 'probe'
                    bootstrap.seed_sdk_maven_binary_dependencies(root, 'a' * 40, root / 'gradlew',
                        {}, destination, fields, consumer_target=target,
                        native_archive=archive if target == 'macos-arm64' else None)
                    command = run.call_args.args[0]
                    self.assertIn(FACADE_CONSUMER_TASKS[target], command)
                    self.assertIn('--dependency-verification=strict', command)
                    self.assertIn('-PcodexAgent.consumerTarget=' + target, command)
                    self.assertNotIn('mavenLocal', (destination / 'settings.gradle.kts').read_text())
                    self.assertEqual(template.decode().replace('codex-agent:$codexAgentSdkVersion',
                        'codex-agent-core:$codexAgentSdkVersion'), (destination / 'build.gradle.kts').read_text())
                    self.assertEqual(body, archive.read_bytes())
                    if target == 'macos-arm64':
                        cached = destination / 'local-maven/org/jetbrains/kotlin/kotlin-native-prebuilt/2.3.10' / archive_name
                        self.assertEqual(body, cached.read_bytes())
                        self.assertIn(digest.encode(), (destination / 'gradle/verification-metadata.xml').read_bytes())
                        archive.write_bytes(b'changed archive')
                        run.reset_mock()
                        with self.assertRaisesRegex(ValueError, 'differs from the Git pin'):
                            bootstrap.seed_sdk_maven_binary_dependencies(root, 'a' * 40, root / 'gradlew',
                                {}, root / 'changed', fields, consumer_target=target, native_archive=archive)
                        run.assert_not_called()

    def test_shared_environment_seeds_only_explicit_sdk_after_wrapper_admission(self):
        from ci import product_reuse as worker
        for directory in ('runtime', '.'):
            with self.subTest(directory=directory), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                (root / 'gradle/wrapper').mkdir(parents=True)
                (root / 'gradlew').write_bytes(b'// admitted fixture wrapper\n')
                (root / 'gradle/wrapper/gradle-wrapper.properties').write_bytes(b'// admitted properties\n')
                destination = root / 'build/worker'
                events = []
                with patch.object(worker, '_runtime_worker_checkout', side_effect=lambda *a: events.append('checkout')), \
                        patch.object(worker, 'git_regular_blob_bytes', side_effect=lambda *a, **k: (root / a[2]).read_bytes()), \
                        patch('products.gradle_bootstrap.require_preprovisioned_gradle', side_effect=lambda *a: events.append('wrapper')), \
                        patch('products.gradle_bootstrap.seed_sdk_gradle_dependencies', side_effect=lambda *a: events.append('seed')) as seed:
                    worker._runtime_worker_environment(root, {'commit': 'a' * 40}, destination,
                        {'GRADLE_USER_HOME': str(root / 'empty-home')}, build_directory=directory)
                self.assertFalse(destination.exists())
                if directory == '.':
                    self.assertEqual(['checkout', 'wrapper', 'seed', 'checkout'], events)
                    self.assertEqual(root / 'build/worker-dependency-seed', seed.call_args.args[-1])
                else:
                    self.assertEqual(['checkout', 'wrapper'], events)
                    seed.assert_not_called()

        with patch.object(worker, '_runtime_worker_checkout') as checkout:
            with self.assertRaisesRegex(ValueError, 'fixed Runtime or root SDK'):
                worker._runtime_worker_environment(None, None, None, {}, build_directory='other')
            with self.assertRaisesRegex(ValueError, 'remain offline'):
                worker._runtime_worker_environment(None, None, None,
                    {'CODEX_AGENT_VERIFIED_DEPENDENCY_FETCH': 'true'}, build_directory='.')
            checkout.assert_not_called()


CENTRAL_429 = ("FAILURE: Build failed with an exception.\n> Could not resolve all files for configuration ':x'.\n"
               "   > Could not GET 'https://repo.maven.apache.org/maven2/a/b/1/b-1.pom'. Received status code 429"
               " from server: Too Many Requests\n")
MIRROR_503 = CENTRAL_429.replace("repo.maven.apache.org", "maven-central.storage-download.googleapis.com").replace(
    "429", "503")
VERIFICATION = ("FAILURE: Build failed with an exception.\n> Could not resolve all files.\n"
                "   > Dependency verification failed for configuration ':x'\n")


class StrictOnlineSeedTest(unittest.TestCase):
    """The shared mirror-first runner every online dependency seed uses (9.5.8, S73)."""

    def run_seed(self, outputs, command=None, clock=None, route=None, *, environment=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        destination = Path(temporary.name).resolve() / 'seed'
        destination.mkdir()
        calls, scripts = [], []
        command = command or ['./gradlew', '-p', 'fixture', 'resolve', '--dependency-verification=strict']

        def fake_run(argv, *, stdout, **kwargs):
            calls.append(argv)
            if '-I' in argv:
                scripts.append(Path(argv[argv.index('-I') + 1]).read_text())
            stdout.write(outputs[len(calls) - 1].encode())
            return subprocess.CompletedProcess(argv, 0 if outputs[len(calls) - 1] == 'ok' else 1)

        class Route:
            served = 3
            def __init__(self, java_home): pass
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def arguments(self): return ['-Dhttps.proxyHost=127.0.0.1']

        stderr = __import__('io').StringIO()
        with patch.object(bootstrap.subprocess, 'run', side_effect=fake_run), \
                patch.object(bootstrap, '_CentralMirrorProxy', route or Route), \
                patch.object(bootstrap.time, 'sleep') as sleep, patch('sys.stderr', stderr), \
                patch.object(bootstrap.time, 'monotonic', side_effect=clock or (lambda: 0.0)):
            try:
                bootstrap.run_strict_online_seed(command, cwd=destination.parent, environment=environment or {},
                                                 destination=destination, failure='Seed failed')
                error = None
            except ValueError as raised:
                error = raised
        return calls, scripts, [call.args[0] for call in sleep.call_args_list], error, stderr.getvalue(), destination

    def test_seed_log_replacement_is_terminal_before_read_or_rotation(self):
        for offline in (False, True):
            with self.subTest(offline=offline), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve()
                other = folder / 'other'
                other.write_text('FAILURE: Build failed\nNo cached version of a:b:1 available for offline mode.')
                def swap(argv, *, stdout, **kwargs):
                    log = Path(stdout.name)
                    log.unlink()
                    log.symlink_to(other)
                    return subprocess.CompletedProcess(argv, 1)
                with patch.object(bootstrap.subprocess, 'run', side_effect=swap) as run, \
                        patch.object(bootstrap.time, 'sleep') as sleep, \
                        patch.object(bootstrap.os, 'link') as link, self.assertRaisesRegex(ValueError, 'seed log'):
                    bootstrap.run_strict_online_seed(['gradlew', 'resolveSdkBuildDependencies',
                        '--dependency-verification=strict'], cwd=folder, destination=folder,
                        environment={'CODEX_SDK_MODULE_CACHE_RESTORED': str(offline).lower()}, failure='seed')
                sleep.assert_not_called()
                link.assert_not_called()
                run.assert_called_once()

    def test_rotation_rechecks_the_log_after_retry_sleep(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            other = folder / 'other'
            other.write_bytes(b'untouched')

            def replace_during_sleep(delay):
                path = folder / 'gradle.log'
                path.unlink()
                path.symlink_to(other)

            with patch.object(bootstrap.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)) as run, \
                    patch.object(bootstrap.time, 'sleep', side_effect=replace_during_sleep) as sleep, \
                    self.assertRaisesRegex(ValueError, 'seed log'):
                bootstrap.run_strict_online_seed(['gradlew', '--dependency-verification=strict'],
                    cwd=folder, destination=folder, environment={}, failure='seed')
            run.assert_called_once()
            sleep.assert_called_once()
            self.assertEqual(b'untouched', other.read_bytes())
            self.assertFalse((folder / 'gradle-attempt-1.log').exists())

    def test_seed_reads_the_offline_products_repositories_never_a_mirror(self):
        calls, scripts, delays, error, _, _ = self.run_seed(['ok'])
        self.assertIsNone(error)
        self.assertEqual([], delays)
        self.assertEqual(['./gradlew', '-p', 'fixture', 'resolve', '--dependency-verification=strict'], calls[0])
        self.assertEqual([], scripts)
        self.assertNotIn('storage-download.googleapis.com', Path(bootstrap.__file__).read_text().split(
            'def run_strict_online_seed')[1].split('def _run_online_seed')[0])

    def test_restored_module_cache_still_runs_strict_seed_and_only_refills_on_miss(self):
        hint = {'CODEX_SDK_MODULE_CACHE_RESTORED': 'true'}
        command = ['./gradlew', 'resolveSdkBuildDependencies', '--dependency-verification=strict']
        offline = [*command, '--offline']
        miss = 'FAILURE: Build failed\n> No cached version of a:b:1 available for offline mode.\n'
        plugin = ("FAILURE: Build failed\nPlugin [id: 'a', version: '1'] was not found in any of the following sources:\n"
                  "(could not resolve plugin artifact 'a:a.gradle.plugin:1')")
        for outputs, expected in ((['ok'], [offline]), ([miss, 'ok'], [offline, command]),
                                  ([plugin, 'ok'], [offline, command])):
            calls, _, delays, error, _, folder = self.run_seed(outputs, command, environment=hint)
            self.assertIsNone(error)
            self.assertEqual(expected, calls)
            self.assertFalse(delays)
            if len(outputs) > 1:
                self.assertEqual(outputs[0], (folder / 'gradle-offline.log').read_text())
        for fatal in (VERIFICATION + miss, 'FAILURE: Build failed\nbroken metadata', 'No cached version',
                      miss + 'There were failing tests', miss + 'x' * bootstrap._SEED_LOG_SCAN_BYTES):
            calls, _, delays, error, _, _ = self.run_seed([fatal], command, environment=hint)
            self.assertIsInstance(error, ValueError)
            self.assertEqual([offline], calls)
            self.assertFalse(delays)
        self.assertEqual([command], self.run_seed(['ok'], command)[0])
        other = ['./gradlew', 'resolveSdkAndroidDependencies', '--dependency-verification=strict']
        self.assertEqual([other], self.run_seed(['ok'], other, environment=hint)[0])

    def test_only_a_read_only_worker_module_cache_hit_requests_the_offline_seed(self):
        action = (Path(__file__).resolve().parents[2] / '.github/actions/setup-kmp/action.yml').read_text()
        trigger = action.split("CODEX_SDK_MODULE_CACHE_RESTORED=true")[0].rsplit("    - ", 1)[1]
        self.assertIn("inputs.product-worker == 'true'", trigger)
        self.assertIn("inputs.cache-read-only == 'true'", trigger)
        self.assertIn("(steps.gradle-seed-read.outputs.cache-hit == 'true' || "
                      "steps.gradle-main-read.outputs.cache-hit == 'true')", trigger)
        self.assertIn('CODEX_SDK_MODULE_CACHE_RESTORED=true', action)

    def test_a_refused_seed_alternates_between_the_mirror_route_and_central(self):
        calls, _, delays, error, _, destination = self.run_seed([CENTRAL_429, MIRROR_503, 'ok'])
        self.assertIsNone(error)
        self.assertEqual([5, 120], delays)
        self.assertEqual([*calls[0], '-Dhttps.proxyHost=127.0.0.1'], calls[1])
        self.assertEqual(calls[0], calls[2])
        self.assertEqual(['gradle-attempt-1.log', 'gradle-attempt-2.log', 'gradle.log'],
                         sorted(path.name for path in destination.glob('gradle*.log')))

    def test_s108_central_head_refusal_during_artifact_download(self):
        # The Kotlin plugin jar lookup in 108 ended in a ResourceException.
        # Neither the summary nor a "Could not resolve" preamble is in the tail.
        refusal = ("Caused by: org.gradle.internal.resource.transport.http.HttpErrorStatusCodeException: "
                   "Could not HEAD 'https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/jvm/"
                   "org.jetbrains.kotlin.jvm.gradle.plugin/2.3.10/org.jetbrains.kotlin.jvm.gradle.plugin-2.3.10.jar'. "
                   "Received status code 429 from server: Too Many Requests\nBUILD FAILED in 8s\n")
        _, _, delays, error, _, _ = self.run_seed([CENTRAL_429, MIRROR_503] + [refusal] * 20)
        self.assertEqual([5, 120, 5, 300], delays[:4])
        self.assertIsInstance(error, bootstrap.FetchExhausted)
        for ambiguous in (refusal.replace("429", "404"), refusal.replace("Caused by: ", ""),
                          refusal.replace("BUILD FAILED", "BUILD SUCCESSFUL")):
            _, _, delays, error, _, _ = self.run_seed([ambiguous] * 3)
            self.assertEqual([10, 30], delays)
            self.assertIs(type(error), ValueError)
        for prefix in (VERIFICATION, 'There were failing tests\n'):
            calls, _, _, error, _, _ = self.run_seed([prefix + refusal, 'ok'])
            self.assertEqual(1, len(calls))
            self.assertIs(type(error), ValueError)

    def test_large_seed_retries_tail_refusal_but_cannot_authorize_relay(self):
        refusal = 'x' * (3 * 1024 * 1024 - len(CENTRAL_429)) + CENTRAL_429
        calls, _, delays, error, _, folder = self.run_seed([refusal, 'ok'])
        self.assertIsNone(error)
        self.assertEqual([5], delays)
        self.assertEqual([*calls[0], '-Dhttps.proxyHost=127.0.0.1'], calls[1])
        self.assertEqual(refusal, (folder / 'gradle-attempt-1.log').read_text())
        for first in (refusal, CENTRAL_429):
            with self.subTest(first_size=len(first)), patch.object(bootstrap, '_SEED_REFUSAL_DELAYS', (60,)):
                calls, _, _, error, _, _ = self.run_seed([first, MIRROR_503 if first == refusal else refusal])
                self.assertEqual(2, len(calls))
                self.assertIs(type(error), ValueError)

    def test_large_seed_stops_on_early_or_split_failed_check_despite_tail_refusal(self):
        for marker in ('Dependency verification failed', 'verification-metadata',
                       'There were failing tests', 'tests completed, 12 failed',
                       'tests completed, ' + '1' * 70000 + ' failed'):
            # Split each marker across a 64 KiB read boundary, well before the retained tail.
            text = 'x' * (64 * 1024 - 10) + marker + '\n' + 'padding\n' * (384 * 1024) + CENTRAL_429
            with self.subTest(marker=marker[:30]):
                calls, _, delays, error, _, _ = self.run_seed([text, 'ok'])
                self.assertIs(type(error), ValueError)
                self.assertEqual(1, len(calls))
                self.assertEqual([], delays)

    def test_large_offline_miss_can_refill_but_never_hide_a_failed_check_or_allow_relay(self):
        command = ['./gradlew', 'resolveSdkBuildDependencies', '--dependency-verification=strict']
        hint = {'CODEX_SDK_MODULE_CACHE_RESTORED': 'true'}
        miss = 'padding\n' * (384 * 1024) + 'FAILURE: Build failed\nNo cached version of a:b:1 available for offline mode.\n'
        with patch.object(bootstrap, '_SEED_REFUSAL_DELAYS', (60,)):
            calls, _, delays, error, _, _ = self.run_seed([miss, CENTRAL_429, MIRROR_503], command, environment=hint)
        self.assertEqual([[*command, '--offline'], command], calls[:2])
        self.assertEqual([5], delays)
        self.assertIs(type(error), ValueError)
        calls, _, _, error, _, _ = self.run_seed([VERIFICATION + miss, 'ok'], command, environment=hint)
        self.assertEqual([[*command, '--offline']], calls)
        self.assertIs(type(error), ValueError)

    def test_s92_s94_missing_at_central_refreshes_once_through_the_verified_route(self):
        missing = ("FAILURE: Build failed with an exception.\n"
                   "> Could not resolve all artifacts for configuration 'classpath'.\n"
                   "  > Could not find org.jetbrains.kotlin:kotlin-stdlib:2.4.0.\n"
                   "    Searched in the following locations:\n"
                   "      - https://plugins.gradle.org/m2/x\n"
                   "      - https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/2.4.0/x.pom\n")
        for result in ('ok', missing):
            calls, _, delays, error, _, _ = self.run_seed([missing, result, missing])
            self.assertEqual([*calls[0], '-Dhttps.proxyHost=127.0.0.1', '--refresh-dependencies'], calls[1])
            if result == 'ok':
                self.assertIsNone(error)
                self.assertEqual(2, len(calls))
            else:
                self.assertRegex(str(error), 'after 3 attempts')
                self.assertEqual(calls[0], calls[2])
                self.assertLessEqual(sum(delays), 40)
        calls, _, delays, error, _, _ = self.run_seed([VERIFICATION + missing, 'ok'])
        self.assertIsNotNone(error)
        self.assertEqual([calls[0]], calls)
        self.assertFalse(delays)
        for other in (missing.replace('apache.org/', 'apache.org.invalid/'),
                      missing.replace('Searched in the following locations:', 'Other output:')):
            calls, _, delays, _, _, _ = self.run_seed([other] * 3)
            self.assertEqual([calls[0]] * 3, calls)
            self.assertEqual([10, 30], delays)

    def test_refusals_stop_at_the_deadline_and_print_the_failed_log(self):
        ticks = iter(range(0, 10_000, 700))
        calls, _, delays, error, stderr, _ = self.run_seed([CENTRAL_429] * 8, clock=lambda: float(next(ticks)))
        self.assertRegex(str(error), r'^Seed failed after \d+ attempts; see .*gradle\.log$')
        self.assertLess(len(calls), 8)
        self.assertTrue(all(delay == 5 or delay >= 60 for delay in delays))
        self.assertIn('dependency-seed: last ', stderr)
        self.assertIn("  | FAILURE: Build failed", stderr)
        self.assertNotIn("\n::", stderr)

    def test_a_missing_module_on_the_mirror_route_is_never_final(self):
        missing = CENTRAL_429.replace('Could not GET', 'Could not find')
        missing = missing.split('   > ')[0] + '   > Could not find a:b:1.\n'
        self.assertFalse(bootstrap._seed_refused_fetch(missing))
        outputs = [CENTRAL_429, missing] * 4 + ['ok']
        calls, _, delays, error, _, _ = self.run_seed(outputs)
        self.assertIsNone(error)
        self.assertEqual([5, 120, 5, 300, 5, 300, 5, 300], delays)
        self.assertEqual(calls[0], calls[-1])

    def test_a_route_that_cannot_start_still_asks_central(self):
        class Broken:
            def __init__(self, java_home): pass
            def __enter__(self): raise FileNotFoundError('openssl')
        calls, _, _, error, stderr, _ = self.run_seed([CENTRAL_429, 'ok'], route=Broken)
        self.assertIsNone(error)
        self.assertEqual(calls[0], calls[1])
        self.assertIn('mirror route unavailable: FileNotFoundError', stderr)

    @unittest.skipIf(os.name == 'nt' or shutil.which('openssl') is None, 'needs openssl and a POSIX keytool stand-in')
    def test_the_route_serves_only_centrals_host_from_the_mirror(self):
        import io, socket, ssl, urllib.error
        from email.message import Message
        asked = []

        def opener(request, timeout):
            asked.append((request.get_method(), request.full_url))
            mirror = 'storage-download' in request.full_url
            if request.full_url.endswith('missing.pom') or mirror and request.full_url.endswith(('only.pom', 'refused.pom')):
                raise urllib.error.HTTPError(request.full_url, 404, 'missing', Message(), None)
            if request.full_url.endswith('refused.pom'):
                raise urllib.error.HTTPError(request.full_url, 429, 'refused', Message(), None)
            response = io.BytesIO(b'pinned bytes')
            response.status, response.headers = 200, {'Content-Length': '12'}
            return response

        with tempfile.TemporaryDirectory() as temporary:
            java = Path(temporary)
            (java / 'lib/security').mkdir(parents=True)
            (java / 'lib/security/cacerts').write_bytes(b'anchors')
            (java / 'bin').mkdir()
            (java / 'bin/keytool').write_text('#!/bin/sh\nexit 0\n')
            (java / 'bin/keytool').chmod(0o755)
            with bootstrap._CentralMirrorProxy(java, opener=opener) as proxy:
                work = Path(proxy._temporary.name)
                arguments = proxy.arguments()
                port = int(arguments[1].split('=')[1])
                trust = ssl.create_default_context(cafile=str(work / 'certificate.pem'))

                def fetch(path):
                    with socket.create_connection(('127.0.0.1', port), timeout=20) as raw:
                        raw.sendall(b'CONNECT repo.maven.apache.org:443 HTTP/1.1\r\n\r\n')
                        self.assertIn(b' 200 ', raw.recv(4096))
                        with trust.wrap_socket(raw, server_hostname='repo.maven.apache.org') as tls:
                            tls.sendall(b'GET ' + path + b' HTTP/1.1\r\nHost: repo.maven.apache.org\r\n\r\n')
                            body = b''
                            while chunk := tls.recv(4096):
                                body += chunk
                            return body

                self.assertTrue(fetch(b'/maven2/a/b.pom').endswith(b'\r\n\r\npinned bytes'))
                self.assertIn(b' 404 ', fetch(b'/maven2/a/missing.pom'))
                self.assertTrue(fetch(b'/maven2/a/only.pom').endswith(b'\r\n\r\npinned bytes'))
                self.assertIn(b' 429 ', fetch(b'/maven2/a/refused.pom'))
                self.assertIn(b' 400 ', fetch(b'/elsewhere'))
                with socket.create_connection(('127.0.0.1', port), timeout=20) as raw:
                    raw.sendall(b'GET http://repo.maven.apache.org/maven2/a HTTP/1.1\r\n\r\n')
                    self.assertIn(b' 405 ', raw.recv(4096))
            self.assertEqual(2, proxy.served)
            self.assertFalse(work.exists())
        base = 'https://maven-central.storage-download.googleapis.com/maven2/a/'
        central = 'https://repo.maven.apache.org/maven2/a/'
        self.assertEqual([('GET', base + 'b.pom')] + [('GET', origin + name) for name in
            ('missing.pom', 'only.pom', 'refused.pom') for origin in (base, central)], asked)

    def test_verification_or_test_failure_is_final_even_on_a_mirror(self):
        for prefix in ([], [CENTRAL_429]):
            for refusal in (VERIFICATION, VERIFICATION + CENTRAL_429,
                            VERIFICATION + 'x' * bootstrap._SEED_LOG_SCAN_BYTES,
                            'There were failing tests\n' + CENTRAL_429):
                with self.subTest(mirror=bool(prefix), size=len(refusal)):
                    calls, _, delays, error, _, folder = self.run_seed([*prefix, refusal, 'ok'])
                    self.assertIsNotNone(error)
                    self.assertEqual(len(prefix) + 1, len(calls))
                    self.assertEqual([5] if prefix else [], delays)
                    self.assertEqual(refusal, (folder / 'gradle.log').read_text())

    def test_unverified_commands_are_refused_before_any_launch(self):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(bootstrap.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'strictly verified'):
                bootstrap.run_strict_online_seed(['./gradlew', '-p', 'x', 'resolve'], cwd=Path(temporary),
                                                 environment={}, destination=Path(temporary), failure='Seed failed')
            run.assert_not_called()

    def test_refusal_detection_matches_the_lane_retry_policy(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / '.github/actions/run-ci-lane'))
        self.addCleanup(sys.path.remove, sys.path[0])
        import gradle_retry
        samples = (CENTRAL_429, MIRROR_503, VERIFICATION, 'FAILURE: Build failed\n> Task :x FAILED\n',
                   "FAILURE: Build failed\nPlugin [id: 'org.jetbrains.kotlin.jvm', version: '2.3.10', apply: false] "
                   "was not found in any of the following sources:\n- Plugin Repositories "
                   "(could not resolve plugin artifact 'org.jetbrains.kotlin.jvm:org.jetbrains.kotlin.jvm.gradle.plugin:2.3.10')",
                   CENTRAL_429.replace('Received status code 429 from server: Too Many Requests', '> Read timed out'),
                   'BUILD SUCCESSFUL\n')
        for text in samples:
            self.assertEqual(gradle_retry.transient_resolution_failure(text), bootstrap._seed_refused_fetch(text), text)
        for wording in gradle_retry.NAME_RESOLUTION_FAILURES:
            text = CENTRAL_429.split(' Received status')[0] + '\n > repo.maven.apache.org: ' + wording
            with self.subTest(wording=wording):
                self.assertTrue(bootstrap._seed_refused_fetch(text))
                self.assertFalse(bootstrap._seed_refused_fetch(VERIFICATION + text))
        # Between mirror attempts a seed continues the same schedule for longer.
        shared = len(gradle_retry.DELAYS_SECONDS)
        self.assertEqual(gradle_retry.DELAYS_SECONDS, bootstrap._SEED_REFUSAL_DELAYS[:shared])
        self.assertEqual({300}, set(bootstrap._SEED_REFUSAL_DELAYS[shared:]))
        self.assertEqual(70 * 60, bootstrap._SEED_REFUSAL_DEADLINE_SECONDS)
        self.assertGreater(sum(bootstrap._SEED_REFUSAL_DELAYS), 60 * 60)


class ReferencedLogReportTest(unittest.TestCase):
    """S74: a worker that fails "...; see <gradle.log>" prints that log's tail before exiting."""

    def test_named_existing_logs_are_printed_indented_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            log = root / 'worker' / 'gradle.log'
            log.parent.mkdir()
            log.write_text('::error::not a command\n> No cached version of x available for offline mode.\n')
            (root / 'link.log').symlink_to(log)
            stderr = __import__('io').StringIO()
            with patch('sys.stderr', stderr):
                bootstrap.report_referenced_logs(
                    f'iOS SDK binary phase failed with exit code 1; see {log}; again {log}; '
                    f'link {root / "link.log"}; missing {root / "missing.log"}; relative worker/gradle.log')
            out = stderr.getvalue()
            self.assertEqual(1, out.count('worker-failure: last 2 lines of'))
            self.assertIn('  | ::error::not a command', out)
            self.assertNotIn('\n::', out)
            self.assertIn('offline mode', out)
            self.assertNotIn('link.log', out)
            self.assertNotIn('missing.log', out)

    def test_every_worker_entrypoint_reports_before_exiting(self):
        root = Path(__file__).resolve().parents[1]
        for path in sorted(root.glob('*_workflow.py')):
            text = path.read_text()
            exits = text.count('parser.error(str(error))')
            if exits:
                self.assertEqual(exits, text.count('report_referenced_logs(str(error))\n'), path.name)


if __name__ == '__main__':
    unittest.main()
