"""No network or Gradle required. Exercise the actual seed/worker control flow."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ci.tests import sdk_seed_transport as probe
from ci.tests.test_gradle_bootstrap import PROPERTIES


# A separate process, so the exact flags and contents of each home are observable.
WRAPPER = """#!/bin/sh
set -eu
module="$GRADLE_USER_HOME/caches/modules-2/dependency.jar"
test ! -e "$GRADLE_USER_HOME/caches/other"
test ! -e "$GRADLE_USER_HOME/gradle.properties"
echo "$*" >> "$PWD/build/commands"
case " $* " in
  *" help ")
    test -f "$module"
    exit 0 ;;
  *" --dependency-verification=strict "*) ;;
  *) exit 9 ;;
esac
case " $* " in
  *" --offline "*)
    if ! test -f "$module"; then
      echo 'FAILURE: Build failed'
      echo 'No cached version of a:b:1 available for offline mode.'
      exit 1
    fi
    echo 'SDK_DEPENDENCY dependency.jar' ;;
  *)
    mkdir -p "$(dirname "$module")"
    touch "$GRADLE_USER_HOME/caches/other" "$module"
    echo 'SDK_DEPENDENCY dependency.jar' ;;
esac
"""


class SeedTransportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()
        self.source = self.work / 'source'
        self.home = self.work / 'original-home'
        cache = self.home / 'wrapper/dists/gradle-9.4.1-bin/arn2x92ynaizyzdaamcbpbhtj'
        (cache / 'gradle-9.4.1/lib').mkdir(parents=True)
        (cache / 'gradle-9.4.1/lib/gradle-launcher-9.4.1.jar').write_bytes(b'fixture')
        (cache / 'gradle-9.4.1-bin.zip.ok').touch()
        (self.home / 'gradle.properties').touch()
        (self.source / 'gradle/wrapper').mkdir(parents=True)
        (self.source / 'gradle/wrapper/gradle-wrapper.properties').write_bytes(PROPERTIES)
        self.commands = self.source / 'build/commands'
        self.commands.parent.mkdir()

    def run_probe(self, script):
        wrapper = self.source / 'gradlew'
        wrapper.write_text(script)
        wrapper.chmod(0o755)

        def blob(root, revision, relative, **limits):
            if relative.endswith('.xml'):
                return (b'<verification-metadata xmlns="https://schema.gradle.org/dependency-verification">'
                        b'<configuration><verify-metadata>true</verify-metadata></configuration>'
                        b'<components/></verification-metadata>')
            return (root / relative).read_bytes() if (root / relative).exists() else b'// fixture'

        with patch.object(probe.products, '_runtime_worker_checkout'), \
                patch.object(probe.products, 'git_regular_blob_bytes', blob), \
                patch.object(probe.bootstrap, 'git_regular_blob_bytes', blob):
            return probe.rehearse(self.source, self.work, {'commit': 'a' * 40}, self.home)

    def test_isolated_cache_preserves_strict_seed_and_real_offline_consumer_flags(self):
        self.assertEqual(1, self.run_probe(WRAPPER))
        empty, producer, restored, consumer = self.commands.read_text().splitlines()
        for row in (empty, producer, restored):
            self.assertIn('resolveSdkBuildDependencies --dependency-verification=strict', row)
        self.assertNotIn('--offline', producer)
        for row in (empty, restored, consumer):
            self.assertIn('--offline', row)
        self.assertEqual('--offline --no-daemon --configuration-cache --configuration-cache-problems=fail -p . help',
                         consumer)

    def test_empty_control_must_reach_a_classified_miss(self):
        with self.assertRaisesRegex(ValueError, 'empty'):
            self.run_probe(WRAPPER.replace('exit 1', 'exit 0'))

    def test_verification_failure_never_counts_as_the_expected_miss(self):
        with self.assertRaisesRegex(ValueError, 'strict offline resolution'):
            failure = "echo 'Dependency verification failed'\n      echo 'No cached"
            self.run_probe(WRAPPER.replace("echo 'No cached", failure))
        self.assertEqual(1, len(self.commands.read_text().splitlines()))

    def test_undersized_bundle_cannot_pass_by_an_online_refill(self):
        with self.assertRaisesRegex(ValueError, 'refill'):
            self.run_probe(WRAPPER.replace('if ! test -f "$module"', 'if true'))
        self.assertEqual(3, len(self.commands.read_text().splitlines()))

    def test_missing_dependency_stops_before_root_configuration(self):
        with self.assertRaisesRegex(ValueError, 'dependencies'):
            self.run_probe(WRAPPER.replace('SDK_DEPENDENCY dependency.jar', 'SDK_DEPENDENCY different.jar', 1))
        self.assertEqual(3, len(self.commands.read_text().splitlines()))

    def test_s74_a_successful_seed_is_insufficient_if_the_consumer_fails(self):
        with self.assertRaisesRegex(ValueError, 'consumer'):
            self.run_probe(WRAPPER.replace('exit 0', 'exit 1'))
        self.assertEqual(4, len(self.commands.read_text().splitlines()))
