"""Every repository file a CI script runs, sources, copies or passes as an init script exists in the tree.

2026-12-09: replaying 9.5.8 stage A onto PR 40 applied without a conflict and every unit test passed, yet
stage A moved .github/actions/run-ci-lane/root-configuration-verification-metadata.xml to
gradle/verification-metadata.xml while PR 40's root-dependency-prefetch.sh still copied the old path: every
Contract-path job would have failed on the first campaign after the rebase. Nothing read the script's paths
before a runner did.

This check reads workflows, composite actions and CI shell scripts line by line (continuations joined) and
resolves each operand a command reads from the checkout:

  ``bash``/``sh``/``source``/``.`` and ``python3`` script operands, ``cp`` sources, ``--init-script`` values,
  ``uses: ./local-action`` directories (which must hold an action.yml) and ``uses: ./reusable-workflow.yml`` files.

``$PWD/`` and ``${{ github.workspace }}/`` prefixes are dropped, and a variable assigned exactly one literal path
in the same file (``lane=.github/actions/run-ci-lane``) is substituted. An operand still holding an expansion, a
glob or an absolute path is not judged. An operand is judged only when its first path component is tracked at the
repository root, so files a step creates in its own scratch directories are not, and never when a component is
``build`` (Gradle and CI outputs). Paths inside a second checkout of this repository (REPOSITORY_CHECKOUTS) are
judged against this tree. A judged path must be a tracked file (or, for a local action, a tracked directory with
an action.yml). Known exceptions go in GENERATED with the step that creates them.
"""

import re
import shlex
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Repository paths a CI command reads only after an earlier step created them: (file, path) -> what creates it.
GENERATED = {}
# actions/checkout `path:` values that hold another checkout of this repository (the trusted source, the product).
REPOSITORY_CHECKOUTS = ("product", "trusted-source")

_ASSIGNMENT = re.compile(r"^\s*(?:local\s+|export\s+|readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)=(\S+)\s*$")
_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\./\S+?)\s*(?:#.*)?$")
_PREFIXES = ("$PWD/", "${PWD}/", "${{ github.workspace }}/", "$GITHUB_WORKSPACE/", "${GITHUB_WORKSPACE}/", "./")
_SCRIPT_RUNNERS = {"bash", "sh", "source", "."}
_PYTHON = re.compile(r"^python3?(?:\.\d+)?$")


def tracked_files():
    output = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True).stdout.decode()
    return {path for path in output.split("\0") if path}


def ci_sources(files):
    """Workflows, composite actions and CI shell scripts, without test files (their fixtures name fake paths)."""
    return sorted(path for path in files
                  if (path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml")))
                  or (path.startswith(".github/actions/") and path.endswith((".yml", ".yaml", ".sh")))
                  or (path.startswith("ci/") and path.endswith(".sh"))
                  if not re.search(r"(^|/)tests?/|(^|/)test_[^/]*$", path))


def logical_lines(text):
    """(line number, text) for every non-comment line, with backslash continuations joined."""
    lines, result, index = text.split("\n"), [], 0
    while index < len(lines):
        start, line = index, lines[index]
        while line.rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            line = line.rstrip()[:-1] + " " + lines[index].strip()
        index += 1
        if not line.lstrip().startswith("#"):
            result.append((start + 1, line))
    return result


def literal_paths(text):
    """Variables assigned exactly one literal path-like value in the file."""
    values = {}
    for _, line in logical_lines(text):
        match = _ASSIGNMENT.match(line)
        if match:
            value = match.group(2).strip("'\"")
            values.setdefault(match.group(1), set()).add(value if re.fullmatch(r"[\w./-]+", value) else None)
    return {name: next(iter(found)) for name, found in values.items()
            if len(found) == 1 and None not in found and "/" in next(iter(found))}


def _split(line):
    try:
        return shlex.split(line, comments=True, posix=True)
    except ValueError:
        return line.split()


def read_operands(line):
    """The operands a shell line reads from the checkout, as written."""
    operands = []
    for segment in re.split(r"\s(?:&&|\|\||;|\|)\s|^\s*(?:-\s+)?run:\s*\|?\s*", line):
        words = _split(segment)
        while words and (words[0] in {"then", "do", "else", "exec", "time", "!", "-"}
                         or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0])):
            words = words[1:]
        if not words:
            continue
        command, rest = words[0], words[1:]
        if command in _SCRIPT_RUNNERS:
            script = next((word for word in rest if not word.startswith("-")), None)
            if script and (command in {"source", "."} or script.endswith(".sh")):
                operands.append(script)
        elif _PYTHON.match(command):
            index = 0
            while index < len(rest) and rest[index].startswith("-") and rest[index] not in {"-m", "-c"}:
                index += 1
            if index < len(rest) and rest[index].endswith(".py"):
                operands.append(rest[index])
        elif command == "cp":
            paths = [word for word in rest if not word.startswith("-")]
            operands.extend(paths[:-1])
        for index, word in enumerate(words[:-1]):
            if word == "--init-script":
                operands.append(words[index + 1])
        operands.extend(word.split("=", 1)[1] for word in words if word.startswith("--init-script="))
    return operands


def repository_path(path, roots):
    """The path inside this repository's tree, or None when it names no tracked root or a build output."""
    first, _, rest = path.partition("/")
    if first in REPOSITORY_CHECKOUTS and first not in roots and rest:
        path, first = rest, rest.split("/", 1)[0]
    if first not in roots or "build" in path.split("/"):
        return None
    return path


def resolve(operand, variables):
    """The repository-relative path an operand names, or None when it cannot be judged statically."""
    value = operand
    for name, path in variables.items():
        value = re.sub(r"\$(?:\{" + name + r"\}|" + name + r"(?![A-Za-z0-9_]))", path, value)
    changed = True
    while changed:
        changed = False
        for prefix in _PREFIXES:
            if value.startswith(prefix):
                value, changed = value[len(prefix):], True
    if not value or re.search(r"[$*?`\[{~]", value) or value.startswith("/"):
        return None
    return value.rstrip("/")


class CiScriptPathsTest(unittest.TestCase):
    def test_every_path_a_ci_command_reads_exists(self):
        files = tracked_files()
        directories = {str(parent) for path in files for parent in Path(path).parents if str(parent) != "."}
        roots = {path.split("/", 1)[0] for path in files}
        missing, judged = [], 0
        for relative in ci_sources(files):
            text = (ROOT / relative).read_text(encoding="utf-8")
            variables = literal_paths(text)
            for number, line in logical_lines(text):
                uses = _USES.match(line)
                if uses:
                    target = repository_path(uses.group(1)[2:].rstrip("/"), roots)
                    if target is None:
                        missing.append(f"{relative}:{number}: local action {uses.group(1)} is outside the repository")
                        continue
                    judged += 1
                    if target.endswith((".yml", ".yaml")):
                        if target not in files:
                            missing.append(f"{relative}:{number}: reusable workflow {target} is not tracked")
                    elif target not in directories or not ({f"{target}/action.yml", f"{target}/action.yaml"} & files):
                        missing.append(f"{relative}:{number}: local action {target} has no action.yml")
                    continue
                for operand in read_operands(line):
                    path = resolve(operand, variables)
                    path = path and repository_path(path, roots)
                    if path is None:
                        continue
                    judged += 1
                    if path not in files and (relative, path) not in GENERATED:
                        missing.append(f"{relative}:{number}: {path} (from {operand})")
        self.assertEqual([], missing)
        # The scan must keep seeing the scripts it exists for.
        self.assertGreater(judged, 100)

    def test_generated_exceptions_are_still_read_and_still_untracked(self):
        files = tracked_files()
        roots = {path.split("/", 1)[0] for path in files}
        workflows = "\n".join((ROOT / path).read_text(encoding="utf-8") for path in ci_sources(files))
        for checkout in REPOSITORY_CHECKOUTS:
            self.assertNotIn(checkout, roots)
            self.assertIn(f"path: {checkout}\n", workflows)
        for (relative, path), reason in GENERATED.items():
            self.assertTrue(reason)
            self.assertNotIn(path, files, f"{path} is tracked now: remove its GENERATED entry")
            self.assertIn(path, (ROOT / relative).read_text(encoding="utf-8"))

    def test_resolution_follows_the_shapes_ci_uses(self):
        text = ('lane=.github/actions/run-ci-lane\npins=gradle/verification-metadata.xml\n'
                'cp "$lane/root-configuration-verification-metadata.xml" "$pins"\n')
        variables = literal_paths(text)
        self.assertEqual({"lane": ".github/actions/run-ci-lane", "pins": "gradle/verification-metadata.xml"},
                         variables)
        self.assertEqual([".github/actions/run-ci-lane/root-configuration-verification-metadata.xml"],
                         [resolve(item, variables) for item in read_operands(text.split("\n")[2])])
        self.assertEqual(["ci/run-lane.sh", "a.py", "x/init.gradle", "y.gradle"], read_operands(
            "bash ci/run-lane.sh contracts && python3 -B a.py --flag; ./gradlew --init-script x/init.gradle "
            "--init-script=y.gradle help"))
        self.assertEqual(["ci/lib.sh"], read_operands("          source ci/lib.sh"))
        self.assertEqual([], read_operands("python3 -B -m unittest ci.tests.x"))
        self.assertEqual([], read_operands('bash -e -c "$script"'))
        self.assertEqual(".github/actions/x/a.init.gradle",
                         resolve('"$PWD/.github/actions/x/a.init.gradle"'.strip('"'), {}))
        self.assertIsNone(resolve("$RUNNER_TEMP/a.sh", {}))
        self.assertIsNone(resolve("build/*.xml", {}))
        reassigned = literal_paths("a=ci/x.sh\na=ci/y.sh\nb=$(pwd)/z\n")
        self.assertEqual({}, reassigned)
        roots = {"ci", ".github"}
        self.assertEqual(".github/actions/a", repository_path("trusted-source/.github/actions/a", roots))
        self.assertIsNone(repository_path("ci/build/out.json", roots))
        self.assertIsNone(repository_path("scratch/a.sh", roots))


if __name__ == "__main__":
    unittest.main()
