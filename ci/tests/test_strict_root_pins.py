"""Static policy and an authenticated, invocation-scoped Maven digest extension."""

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from products import gradle_bootstrap as g


ROOT = Path(__file__).resolve().parents[2]
PINS = Path("gradle/verification-metadata.xml")
SDK = Path(".github/actions/sdk-ios-binary-worker/verification-metadata.xml")
NS = "{https://schema.gradle.org/dependency-verification}"
GROUP = "io.github.codex-agent-labs"
MAVEN = Path(*GROUP.split("."))
PROPS = {"codexAgent."+name: name for name in (
    "contractPayload", "contractMetadataReceipt", "contractAttestation",
    "contractAttestationSignature", "contractPublicKey")}
PROPS.update({"codexAgent.contractVersion": "0.8.0", "codexAgent.component": "sdk-core"})


def inventory(raw):
    root = ET.fromstring(raw)
    if root.tag != NS+"verification-metadata":
        raise ValueError("Wrong pin namespace")
    config, modules = root
    if config.tag != NS+"configuration" or modules.tag != NS+"components" or [
            (item.tag, item.text) for item in config] != [
                (NS+"verify-metadata", "true"), (NS+"verify-signatures", "false")]:
        raise ValueError("Unexpected trust policy")
    return g._strict_pins(modules)


class StrictRootTest(unittest.TestCase):
    def test_strict_root_matches_reviewed_seed_and_remains_in_contract(self):
        for path in (PINS, SDK):
            self.assertTrue((ROOT/path).is_file() and not (ROOT/path).is_symlink())
        static = inventory((ROOT/PINS).read_bytes())
        self.assertTrue(inventory((ROOT/SDK).read_bytes()).items() <= static.items())
        self.assertTrue(inventory((ROOT/"gradle/build-logic/src/test/dependency-verification"/PINS.name)
                                  .read_bytes()).items() <= static.items())
        self.assertFalse(any(key[0] == GROUP for key in static))
        for filename in ("gradle.properties", "gradle/build-logic/gradle.properties"):
            if (ROOT / filename).exists():
                self.assertNotRegex((ROOT/filename).read_text(), r"(?m)^\s*org\.gradle\.dependency\.verification\s*=\s*(off|lenient)")
        for lane in ("shared", "contract-product"):
            lines = (ROOT / f"ci/lanes/{lane}.production.pathspec").read_text().splitlines()
            self.assertEqual(sorted(set(lines)), lines)
            self.assertIn(str(PINS), lines)
        self.assertIn('copyFile("gradle/verification-metadata.xml", fixture)',
                      (ROOT / "gradle/build-logic/src/test/kotlin/ContractIsolationFixtureTest.kt").read_text())

    def test_pin_set_rejects_duplicate_coordinates_or_conflicting_digest(self):
        import copy
        for kind in ("module", "artifact", "digest", "conflict", "empty"):
            root = ET.parse(ROOT/PINS).getroot()
            modules = root[1]
            module = modules[0]
            artifact = module[0]
            if kind == "module":
                modules.append(copy.deepcopy(module))
            elif kind == "artifact":
                module.append(copy.deepcopy(artifact))
            elif kind == "empty":
                artifact.clear()
            else:
                artifact.append(copy.deepcopy(artifact[0]))
                if kind == "conflict":
                    artifact[1].set("value", "1"*64)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                inventory(ET.tostring(root))

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.home/PINS
        self.path.parent.mkdir()
        self.raw = (ROOT/PINS).read_bytes()
        self.path.write_bytes(self.raw)
        self.enterContext(patch.object(g, "git_regular_blob_bytes", return_value=self.raw))
        self.materialize = self.enterContext(patch("products.contract_attestation.materialize_contract_payload",
                                                   side_effect=self.bundle))

    def bundle(self, *args, **kwargs):
        self.assertEqual("release", kwargs["required_trust_domain"])
        module = args[-1]/"maven"/MAVEN/"codex-agent-core"/"0.8.0"
        module.mkdir(parents=True)
        (module/"core.module").write_bytes(b'{"variants":[{"files":[{"name":"alias.jar","url":"src.jar"}]}]}')
        (module/"src.jar").write_bytes(b"verified")
        return {"mavenFiles": [dict(path=p.relative_to(args[-1]).as_posix(), bytes=p.stat().st_size,
                                     sha256="sha256:"+hashlib.sha256(p.read_bytes()).hexdigest())
                               for p in module.iterdir()]}

    def invoke(self, *, apk=None):
        return g.authenticated_root_pins(self.home, "c"*40, PROPS, {"GITHUB_ACTIONS":"true"}, apk=apk)

    def test_new_coordinates_match_only_verified_bytes_and_restore_on_error(self):
        def evidence(*args):
            directory = args[-1]/MAVEN/"codex-agent-runtime-android"/"0.8.0"
            directory.mkdir(parents=True)
            (directory/"package.aar").write_bytes(b"android")
            return "0.8.0"
        apk = {k:self.home/k for k in (
            "packageStage","packageReceipt","binaryStage","binaryReceipt",
            "compatibilityRequest","binaryContractEvidence")}
        apk["packageReceipt"].write_bytes(g.canonical_json_bytes({"outputs": [
            {"relativePath": f"outputs/maven/{MAVEN.as_posix()}/codex-agent-runtime-android/0.8.0/package.aar",
             "sha256": "sha256:"+hashlib.sha256(b"android").hexdigest(), "kind":"maven"}]}))
        with patch("products.sdk_android_evidence_repository.materialize_android_evidence_repository",
                   side_effect=evidence), self.assertRaisesRegex(RuntimeError, "worker"):
            with self.invoke(apk=apk):
                pins = inventory(self.path.read_bytes())
                self.assertTrue(inventory(self.raw).items() <= pins.items())
                self.assertEqual(hashlib.sha256(b"verified").hexdigest(),
                    pins[GROUP,"codex-agent-core","0.8.0","alias.jar"])
                self.assertEqual(hashlib.sha256(b"android").hexdigest(),
                    pins[GROUP,"codex-agent-runtime-android","0.8.0","package.aar"])
                raise RuntimeError("worker")
        self.assertEqual(self.raw, self.path.read_bytes())
        self.materialize.side_effect = ValueError("bad signature")
        with self.assertRaisesRegex(ValueError, "bad signature"), self.invoke():
            self.fail("Launched with a bad signature")
        self.assertEqual(self.raw, self.path.read_bytes())

    def test_extension_is_the_only_checkout_change_the_apple_evidence_check_accepts(self):
        """Run 52059915940: the iOS build refused its own pins as a dirty checkout; only a mocked manager was tested."""
        def git(*arguments):
            return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                                  cwd=self.home, check=True, capture_output=True, text=True).stdout
        git("init", "-q")
        git("add", "--", str(PINS))
        git("commit", "-qm", "pins")
        with self.invoke() as digest:
            self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), digest)
            self.assertEqual(f" M {PINS.as_posix()}\n", git("status", "--porcelain=v1", "--untracked-files=normal"))
            before, after = (list(ET.fromstring(raw)[1]) for raw in (self.raw, self.path.read_bytes()))
            self.assertEqual([ET.canonicalize(ET.tostring(item), strip_text=True) for item in before],
                             [ET.canonicalize(ET.tostring(item), strip_text=True) for item in after[:len(before)]])
            self.assertEqual({GROUP}, {item.get("group") for item in after[len(before):]})
        self.assertEqual("", git("status", "--porcelain=v1", "--untracked-files=normal"))
        task = (ROOT/"gradle/build-logic/src/main/kotlin/AppleRustSliceTasks.kt").read_text()
        self.assertIn(f'const val AUTHENTICATED_ROOT_PINS = "{g.AUTHENTICATED_ROOT_PINS}"', task)
        self.assertIn(f'const val ROOT_PINS_PATH = "{PINS.as_posix()}"', task)

    def test_private_copy_cannot_replace_the_authenticated_file_or_an_alias(self):
        def changed(*args, **kwargs):
            result = self.bundle(*args, **kwargs)
            (args[-1]/"maven"/MAVEN/"codex-agent-core/0.8.0/src.jar").write_bytes(b"replaced")
            return result
        self.materialize.side_effect = changed
        with self.assertRaisesRegex(ValueError, "authenticated records"), self.invoke():
            self.fail("Changed materialization reached Gradle")
        self.assertEqual(self.raw, self.path.read_bytes())

    def test_mismatch_and_substitution_refuse(self):
        self.path.write_bytes(self.raw+b" ")
        with self.assertRaises(ValueError), self.invoke():
            self.fail("Changed root pins reached Gradle")
        self.path.write_bytes(self.raw)
        with self.assertRaises(ValueError), self.invoke():
            self.path.write_bytes(self.path.read_bytes()+b" ")
        self.path.unlink()
        (self.home/"other").write_bytes(self.raw)
        self.path.symlink_to(self.home/"other")
        with self.assertRaises((ValueError, OSError)), self.invoke():
            self.fail("Linked pins reached Gradle")
        self.assertEqual(self.raw, (self.home/"other").read_bytes())
