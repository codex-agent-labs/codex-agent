"""Opt-in local check of the SDK build-logic cache and the S74 offline consumer.

Run on a clean committed source with the pinned wrapper already provisioned:
python3 -B ci/tests/sdk_seed_transport.py --work /absolute/path/to/new-directory

Only the producer may use the online seed. No CI privileges, output admission,
or product tasks. Offline Gradle arguments alone do not prove network isolation.
"""
from pathlib import Path
import argparse
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'ci')]
import product_reuse as products
from products import gradle_bootstrap as bootstrap


class RefillRequested(ValueError):
    pass


def _offline(command, **kwargs):
    """Stop the real resolution loop before it can silently refill a restored home."""
    if command.count('--dependency-verification=strict') != 1 or 'resolveSdkBuildDependencies' not in command:
        raise ValueError('Expected the strict SDK build seed')
    if '--offline' not in command:
        raise RefillRequested('Unexpected online refill')
    return subprocess.run(command, **kwargs)


def _dependencies(log):
    return sorted(line for line in log.read_bytes().splitlines() if line.startswith(b'SDK_DEPENDENCY '))


def rehearse(source, work, producer, gradle_home):
    properties = (source / 'gradle/wrapper/gradle-wrapper.properties').read_bytes()
    distribution = bootstrap.require_preprovisioned_gradle(properties, {'GRADLE_USER_HOME': str(gradle_home)}).parent
    offline = SimpleNamespace(run=_offline, STDOUT=subprocess.STDOUT)

    def home(name):
        directory = work / name
        shutil.copytree(distribution, directory / distribution.relative_to(gradle_home))
        environment = {key: os.environ[key] for key in ('JAVA_HOME', 'LANG', 'TMPDIR', 'PATH') if key in os.environ}
        environment.update(GRADLE_USER_HOME=str(directory), HOME=str(directory))
        return environment

    def worker(name, environment):
        destination = source / 'build' / name
        environment['CODEX_SDK_MODULE_CACHE_RESTORED'] = 'true'
        with patch.object(bootstrap, 'subprocess', offline):
            return products._runtime_worker_environment(source, producer, destination, environment,
                                                        build_directory='.')

    # Prove a miss actually takes the production refill branch. A failed
    # verification or an absent first attempt must never count as a miss.
    try:
        worker('empty', home('empty'))
    except RefillRequested:
        if not (source / 'build/empty-dependency-seed/gradle-offline.log').is_file():
            raise ValueError('Expected an offline attempt before refill')
    else:
        raise ValueError('Unexpected empty home success')

    # Match cache-warm.yml. Transfer only the modules-2 directory into a
    # separate home. No project outputs or init scripts cross this boundary.
    bootstrap.seed_sdk_gradle_dependencies(source, producer['commit'], source / 'gradlew',
                                            home('producer'), work / 'seed')
    new_home = home('restored')
    modules = 'caches/modules-2'
    shutil.copytree(work / 'producer' / modules, work / 'restored' / modules)
    environment, wrapper = worker('restored', new_home)
    dependencies = _dependencies(work / 'seed/gradle.log')
    if not dependencies or dependencies != _dependencies(source / 'build/restored-dependency-seed/gradle.log'):
        raise ValueError('Resolved SDK dependencies differ between the producer and restored home')

    # S74. A seed can succeed while the product's repository view cannot
    # configure the root. Keep its exact command except for the task.
    command = products._runtime_worker_command(wrapper, {}, environment, build_directory='.')
    if '--offline' not in command or command[-1] != 'ciProductPhase':
        raise ValueError('Expected the offline SDK command')
    log = work / 'offline-help.log'
    with log.open('xb') as output:
        result = subprocess.run([*command[:-1], 'help'], cwd=source, env=environment,
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    if result.returncode:
        raise ValueError(f'Offline SDK consumer failed, see {log}')
    return len(dependencies)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--gradle-home', type=Path, default=Path.home() / '.gradle')
    args = parser.parse_args()
    work = args.work.resolve()
    if os.name != 'posix' or work.is_relative_to(ROOT):
        parser.error('Use POSIX and a fresh work directory outside the checkout')
    producer = {'commit': products._git_value(ROOT, 'rev-parse', 'HEAD'),
                'tree': products._git_value(ROOT, 'rev-parse', 'HEAD^{tree}')}
    products._runtime_worker_checkout(ROOT, producer)
    work.mkdir(parents=True)
    source = work / 'source'
    subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(ROOT), str(source)], check=True)
    subprocess.run(['git', 'checkout', '--quiet', '--detach', producer['commit']], cwd=source, check=True)
    count = rehearse(source, work, producer, args.gradle_home.resolve(strict=True))
    print(f"SDK build seed {producer['commit']} passed with {count} dependency rows and offline root help")


if __name__ == '__main__':
    main()
