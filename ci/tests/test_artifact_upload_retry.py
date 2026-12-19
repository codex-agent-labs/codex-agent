"""Every job-failing artifact upload survives one lost runner network (S83 runtime-macos-x64, ENOTFOUND).

S83 attempt 1 lost a finished runtime-macos-x64 worker because actions/upload-artifact could not
resolve the artifact service once ("Failed to CreateArtifact: Unable to make request: ENOTFOUND").
A required upload is therefore always an attempt that continues on error, a named wait, and an
identical retry that runs only when the attempt failed; the retry has no continue-on-error, so two
failures still fail the job. When later steps read the upload, a resolve step keeps the original id,
forwards the successful attempt's outputs and fails with a named line when both attempts failed.
Only the explicitly best-effort uploads below may continue on error without a retry.
"""

import glob
import re
import subprocess
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
USES = "uses: actions/upload-artifact@"
# Uploads whose loss the job tolerates by design (shard and seed caches, retained attestations).
BEST_EFFORT = {
    (".github/actions/run-ci-lane/action.yml",
     "codex-agent-product-phase-contract-contract-binary-common-${{ inputs.validation-tree }}"),
    (".github/actions/run-ci-lane/action.yml", "${{ steps.cache-policy.outputs.seed-artifact }}"),
    (".github/actions/run-ci-lane/action.yml", "${{ steps.cache-policy.outputs.rust-seed-artifact }}"),
    (".github/workflows/product-validation.yml", "${{ steps.record.outputs.artifact_name }}"),
    (".github/workflows/product-validation.yml",
     "codex-agent-retained-validation-attestations-${{ steps.publication.outputs.tree }}"
     "-attempt-${{ steps.publication.outputs.attempt }}"),
}


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def steps(text):
    """Return every step block (lines) of a workflow or composite action, in order."""
    lines, result, current, dash = text.split("\n"), [], None, None
    for line in lines:
        stripped = line.lstrip(" ")
        if stripped.startswith("- ") and (dash is None or _indent(line) == dash) and (
                current is None or _indent(line) <= dash):
            if current is not None:
                result.append(current)
            current, dash = [line], _indent(line)
        elif current is not None and (not line.strip() or _indent(line) > dash):
            current.append(line)
        elif current is not None:
            result.append(current)
            current, dash = None, None
    if current is not None:
        result.append(current)
    return result


def field(step, name):
    dash = _indent(step[0])
    for index, line in enumerate(step):
        body = line[dash + 2:] if index else line[dash + 2:]
        if _indent(line) in (dash, dash + 2) and body.startswith(f"{name}:"):
            value = body.split(":", 1)[1].strip()
            if value in (">-", "|", ">"):
                return " ".join(item.strip() for item in step[index + 1:]
                                if item.strip() and _indent(item) > dash + 2).strip()
            return value
    return None


def with_block(step):
    dash = _indent(step[0])
    start = next(index for index, line in enumerate(step) if line[dash + 2:].startswith("with:"))
    end = start + 1
    while end < len(step) and (not step[end].strip() or _indent(step[end]) > dash + 2):
        end += 1
    return [line for line in step[start:end] if line.strip()]


def artifact_name(step):
    return next(line.split("name:", 1)[1].strip() for line in with_block(step) if line.strip().startswith("name:"))


def upload_files():
    return sorted(glob.glob(str(ROOT / ".github/workflows/*.yml")) + glob.glob(str(ROOT / ".github/actions/*/action.yml")))


def uploads(path):
    every = steps(Path(path).read_text())
    return every, [index for index, step in enumerate(every) if any(USES in line for line in step)]


class ArtifactUploadRetryTest(unittest.TestCase):
    def transfer_marker(self, action, eligible, **statuses):
        text = (ROOT / ".github/actions" / action / "action.yml").read_text()
        last = steps(text)[-1]
        self.assertEqual("${{ failure() }}", field(last, "if"))
        self.assertEqual("bash", field(last, "shell"))
        env = {}
        for line in last[last.index("      env:") + 1:last.index("      run: |")]:
            match = re.fullmatch(r"        (\w+): \$\{\{ steps\.([\w-]+)\.(outcome|outputs\.wave_failed) \}\}", line)
            self.assertIsNotNone(match, line)
            key, step, attribute = match.groups()
            env[key] = statuses.get(step if attribute == "outcome" else "wave_failed", "skipped")
        script = textwrap.dedent("\n".join(last[last.index("      run: |") + 1:]))
        self.assertNotIn("transfer-ended", script)  # Actions also echoes the shell command itself.
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", script], check=True,
                                env=env, text=True, capture_output=True)
        expected = "success failure" if eligible else "failure skipped"
        self.assertEqual(f"transfer-ended {action} {expected}\n", result.stdout)

    def test_apple_transfer_requires_successful_proof_and_both_upload_failures(self):
        for action, checks in (("prepare-sdk-apple-signing", ["prepare"]),
                               ("attest-sdk-apple-validation", ["preparation", "capture", "sign"])):
            failed = {**dict.fromkeys(checks, "success"), "upload-first": "failure", "upload-retry": "failure"}
            self.transfer_marker(action, True, **failed)
            for step in checks:
                self.transfer_marker(action, False, **{**failed, step: "failure"})
            self.transfer_marker(action, False, **{**failed, "upload-retry": "success"})

    def test_collector_transfer_never_overrides_a_failed_wave_or_proof(self):
        action = "collect-runtime-wave"
        for pair, prerequisites in [
                (("upload-first", "upload-retry"), {}),
                (("upload_controls_first", "upload_controls_retry"), dict(upload="success", controls="success")),
                (("upload-artifact-2", "upload-artifact-2-retry"), dict(upload="success", routing="success"))]:
            failed = dict(captured="success", collect="success", wave_failed="false", **prerequisites,
                          **dict.fromkeys(pair, "failure"))
            self.transfer_marker(action, True, **failed)
            for check in ("captured", "collect", "controls", "routing"):
                self.transfer_marker(action, False, **{**failed, check: "failure"})
                self.transfer_marker(action, False, **{**failed, check: "cancelled"})
            self.transfer_marker(action, False, **{**failed, "wave_failed": "true"})
            self.transfer_marker(action, False, **{**failed, pair[1]: "success"})
        self.transfer_marker(action, False, **{"upload-artifact-1-retry": "failure", "collect": "failure"})

    def test_every_required_upload_is_attempt_wait_and_identical_retry(self):
        portable = set()
        other_retries = 0
        for path in upload_files():
            relative = str(Path(path).relative_to(ROOT))
            every, indexes = uploads(path)
            for index in indexes:
                step = every[index]
                identifier = field(step, "id") or ""
                with self.subTest(path=relative, step=identifier or artifact_name(step)):
                    if field(step, "continue-on-error") == "true":
                        guard = f"${{{{ !cancelled() && steps.{identifier}.outcome == 'failure' }}}}"
                        follower = every[index + 2] if index + 2 < len(every) else []
                        if not identifier or field(follower, "if") != guard:
                            self.assertIn((relative, artifact_name(step)), BEST_EFFORT)
                        continue
                    self.assertRegex(identifier, r"[-_]retry$")
                    first = every[index - 2]
                    first_id = field(first, "id")
                    condition = f"${{{{ !cancelled() && steps.{first_id}.outcome == 'failure' }}}}"
                    self.assertEqual(condition, field(step, "if"))
                    self.assertEqual("true", field(first, "continue-on-error"))
                    self.assertTrue(any(USES in line for line in first))
                    self.assertEqual(with_block(first), with_block(step))
                    self.assertEqual([line.split("#")[0].strip() for line in first if USES in line],
                                     [line.split("#")[0].strip() for line in step if USES in line])
                    wait = every[index - 1]
                    self.assertEqual(condition, field(wait, "if"))
                    self.assertIn(f"echo 'artifact-upload-retry: {first_id} failed; retrying in 30s'", "\n".join(wait))
                    self.assertIn("sleep 30", "\n".join(wait))
                    self.assertIsNone(field(step, "continue-on-error"))
                    if relative == ".github/workflows/portable-reuse-proof.yml":
                        portable.add(identifier)
                    else:
                        other_retries += 1
        # The 169-site baseline included 29 portable proof uploads. Only #20,
        # the retired recovery diagnostic, was removed. Protect every other ID.
        self.assertTrue({f"upload-artifact-{i}-retry" for i in range(1, 30) if i != 20} <= portable)
        self.assertGreaterEqual(other_retries, 140)

    def test_resolve_keeps_the_original_id_and_fails_when_both_attempts_failed(self):
        resolved = 0
        for path in upload_files():
            every, indexes = uploads(path)
            for index in indexes:
                retry = every[index]
                if field(retry, "continue-on-error") == "true" or index + 1 >= len(every):
                    continue
                first_id = field(every[index - 2], "id")
                match = re.fullmatch(r"(.+)[-_]first", first_id)
                if match is None:
                    self.assertRegex(first_id, r"^upload-artifact-\d+$")
                    continue
                original, retry_id = match[1], field(retry, "id")
                resolve = every[index + 1]
                text = "\n".join(resolve)
                with self.subTest(path=path, step=original):
                    self.assertEqual(original, field(resolve, "id"))
                    self.assertEqual(f"${{{{ !cancelled() && steps.{first_id}.outcome != 'skipped' }}}}",
                                     field(resolve, "if"))
                    for output in ("artifact-id", "artifact-digest", "artifact-url"):
                        self.assertIn(f"steps.{first_id}.outcome == 'success' && steps.{first_id}.outputs.{output} || "
                                      f"steps.{retry_id}.outputs.{output}", text)
                    self.assertIn('[ "$FIRST_OUTCOME" != success ] && [ "$RETRY_OUTCOME" != success ]', text)
                    self.assertIn(f"artifact-upload-retry: {original} failed on both attempts", text)
                    self.assertIn("exit 1", text)
                    self.assertIn('>> "$GITHUB_OUTPUT"', text)
                resolved += 1
        self.assertGreaterEqual(resolved, 48)

    def test_resolve_script_selects_the_successful_attempt(self):
        import os
        import subprocess
        import tempfile
        path = ROOT / ".github/actions/sdk-core-metadata-worker/action.yml"
        every = steps(path.read_text())
        resolve = next(step for step in every if field(step, "id") == "upload")
        dash = _indent(resolve[0])
        start = next(i for i, line in enumerate(resolve) if line[dash + 2:].startswith("run: |"))
        script = "\n".join(line[dash + 4:] for line in resolve[start + 1:])
        for first, retry, ok in (("success", "skipped", True), ("failure", "success", True),
                                 ("failure", "failure", False), ("failure", "skipped", False)):
            with self.subTest(first=first, retry=retry), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={
                    **os.environ, "FIRST_OUTCOME": first, "RETRY_OUTCOME": retry, "ARTIFACT_ID": "7",
                    "ARTIFACT_DIGEST": "d" * 64, "ARTIFACT_URL": "https://example.invalid/7",
                    "GITHUB_OUTPUT": str(output)})
                self.assertEqual(ok, result.returncode == 0, result.stderr)
                if ok:
                    self.assertEqual(f"artifact-id=7\nartifact-digest={'d' * 64}\nartifact-url=https://example.invalid/7\n",
                                     output.read_text())
                else:
                    self.assertFalse(output.exists())
                    self.assertIn("artifact-upload-retry: upload failed on both attempts", result.stderr)


if __name__ == "__main__":
    unittest.main()
