"""Approved implementation releases share a metadata recipe. Never change a legacy receipt."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from products import selection as select
from products.inventory import tree_entries, sha256_bytes, canonical_json_bytes
from products.registry import PhaseInstanceId
from products.reuse import _phase_git_inventories
from reuse_qualification import _changed_inventory_paths
from test_product_plan import plan, PhaseInstanceId as PlannerInstance

ROOT = Path(__file__).resolve().parents[2]
SPEC = 'ci/products/metadata-recipe.json'
READERS = ('ci/receipt.py', 'ci/reuse.py', 'ci/stage.py')
IDENTITY = ('contract', 'contract', 'metadata', 'common')
INSTANCE = PhaseInstanceId(*IDENTITY)
PLANNER = PlannerInstance(*IDENTITY)


class RecipeTest(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root, text=True).strip()

    def tree(self):
        self.git('add', '-A')
        return self.git('write-tree')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.git('init', '-q')
        for path in READERS:
            f = self.root / path
            f.parent.mkdir(exist_ok=True, parents=True)
            f.write_bytes((ROOT / path).read_bytes())
        self.legacy = self.tree()
        spec = self.root / SPEC
        spec.parent.mkdir(exist_ok=True)
        spec.write_bytes((ROOT / SPEC).read_bytes())
        self.current = self.tree()

    def inputs(self, revision):
        records = select.phase_git_inventory(self.root, revision, INSTANCE)
        self.assertEqual(records, _phase_git_inventories(self.root, revision, [INSTANCE])[INSTANCE])
        return records

    def change(self, previous, current):
        return _changed_inventory_paths(*(dict(tree_entries(self.root, t)) for t in (previous, current)))

    def test_explicit_migration_requires_new_original(self):
        self.assertEqual(set(READERS), {r['relativePath'] for r in self.inputs(self.legacy)})
        self.assertEqual([SPEC], [r['relativePath'] for r in self.inputs(self.current)])
        self.assertEqual((SPEC,), self.change(self.legacy, self.current))
        self.assertIn(SPEC, self.change(self.current, self.legacy))
        self.assertNotEqual(plan(PLANNER, inventory=self.inputs(self.legacy))['buildKey'],
                            plan(PLANNER, inventory=self.inputs(self.current))['buildKey'])

    def test_only_a_separately_reviewed_release_keeps_exact_keys(self):
        path = self.root / READERS[1]
        path.write_bytes(path.read_bytes() + b'\n# documentation only\n')
        new = self.tree()
        self.assertIn(READERS[1], self.change(self.current, new))
        with self.assertRaisesRegex(ValueError, "metadata recipe"):
            self.inputs(new)
        # Simulate the independent reviewer's new exact release pin.
        pins = tuple((self.git('rev-parse', new + ':' + p), sha256_bytes((self.root / p).read_bytes()))
                     for p in (SPEC, *READERS))
        with patch.object(select, '_REVIEWED_RECIPES', (*select._REVIEWED_RECIPES, pins)):
            self.assertEqual((), self.change(self.current, new))
            self.assertEqual(self.inputs(self.current), self.inputs(new))
            self.assertEqual(plan(PLANNER, inventory=self.inputs(self.current)),
                             plan(PLANNER, inventory=self.inputs(new)))
            path.write_bytes(path.read_bytes() + b'\nraise SystemExit(0)\n')
            with self.assertRaisesRegex(ValueError, "metadata recipe"):
                self.inputs(self.tree())

    def test_rejects_missing_reader_spec_drift_and_downgrade(self):
        p = self.root / SPEC
        for key, value in (('version', '0.0.0'), ('version', '2.0.0'), ('laneReceiptSchema', 1)):
            p.write_bytes(canonical_json_bytes({**json.loads((ROOT / SPEC).read_bytes()), key:value}))
            with self.assertRaisesRegex(ValueError, "metadata recipe"):
                self.inputs(self.tree())
        p.write_bytes((ROOT / SPEC).read_bytes())
        for name in READERS:
            (self.root / name).unlink()
            with self.assertRaisesRegex(ValueError, "metadata recipe"):
                self.inputs(self.tree())
            (self.root / name).write_bytes((ROOT / name).read_bytes())

    def test_file_and_git_inventory_agree(self):
        self.assertEqual(self.inputs(self.current),
                         select.phase_file_inventory(self.root, [SPEC, *READERS], INSTANCE))
        self.assertEqual(19, len(select.classify_paths([SPEC]).instances))

    def test_exact_mode_and_canonical_bytes(self):
        spec = (self.root / SPEC).read_bytes()
        self.assertEqual(canonical_json_bytes(json.loads(spec)), spec)
        path = self.root / READERS[0]
        path.chmod(0o755)
        changed = self.tree()
        self.assertIn(READERS[0], self.change(self.current, changed))
        with self.assertRaisesRegex(ValueError, 'metadata recipe'):
            self.inputs(changed)
        with self.assertRaisesRegex(ValueError, 'metadata recipe'):
            select.phase_file_inventory(self.root, [SPEC, *READERS], INSTANCE)

    def test_mix_of_two_reviewed_releases_is_refused(self):
        first, second = (self.root / p for p in READERS[:2])
        first.write_bytes(first.read_bytes() + b'# first release change\n')
        mixed = self.tree()
        second.write_bytes(second.read_bytes() + b'# second release change\n')
        final = self.tree()
        pins = tuple((self.git('rev-parse', final + ':' + p), sha256_bytes((self.root / p).read_bytes()))
                     for p in (SPEC, *READERS))
        with patch.object(select, '_REVIEWED_RECIPES', (*select._REVIEWED_RECIPES, pins)):
            self.assertEqual(self.inputs(self.current), self.inputs(final))
            self.assertIn(READERS[0], self.change(self.current, mixed))
            with self.assertRaisesRegex(ValueError, 'metadata recipe'):
                self.inputs(mixed)
