"""Composite actions may only use contexts GitHub evaluates inside them.

`vars` and `secrets` are workflow-only: a composite action that names them fails to load on the runner
("Unrecognized named-value: 'vars'"). S35 hit this in run-runtime-product-phase on every Runtime binary job,
a path only reached by a cold Runtime build, so static tests must catch it.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
FORBIDDEN = re.compile(r"(?<![\w.-])(vars|secrets)\s*[.\[]")


def violations(root=ROOT):
    found = []
    for path in sorted((root / ".github/actions").glob("*/action.y*ml")):
        text = path.read_text(encoding="utf-8")
        if not re.search(r"(?m)^\s*using:\s*['\"]?composite", text):
            continue
        for match in EXPRESSION.finditer(text):
            if FORBIDDEN.search(match.group(1)):
                line = text.count("\n", 0, match.start()) + 1
                found.append(f"{path.relative_to(root).as_posix()}:{line}: {match.group(0).strip()}")
    return found


class CompositeActionContextTest(unittest.TestCase):
    def test_composite_actions_never_read_workflow_only_contexts(self):
        self.assertEqual([], violations())

    def test_the_checker_rejects_vars_and_secrets_but_not_inputs(self):
        for expression, bad in (("${{ vars.X }}", True), ("${{ secrets.TOKEN }}", True),
                                ("${{ vars['X'] }}", True), ("${{ inputs.vars-x }}", False),
                                ("${{ inputs.package-tooling-run-id }}", False), ("${{ github.token }}", False)):
            with self.subTest(expression=expression):
                inner = EXPRESSION.search(expression).group(1)
                self.assertEqual(bad, bool(FORBIDDEN.search(inner)))

    def test_runtime_phase_receives_the_package_tooling_run_id_from_its_callers(self):
        workflow = (ROOT / ".github/workflows/product-validation.yml").read_text(encoding="utf-8")
        callers = workflow.count("uses: ./.github/actions/run-runtime-product-phase")
        self.assertGreater(callers, 0)
        self.assertEqual(callers, workflow.count(
            "package-tooling-run-id: ${{ vars.CODEX_AGENT_RUNTIME_PACKAGE_TOOLING_RUN_ID }}"))


if __name__ == "__main__":
    unittest.main()
