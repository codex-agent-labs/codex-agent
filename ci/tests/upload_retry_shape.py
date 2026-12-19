"""Collapse each retried artifact upload or checkout back to the single step it retries.

test_artifact_upload_retry proves every required upload is an attempt (continue-on-error), a named
wait, an identical retry and, when later steps read it, a resolve step that keeps the original id.
test_checkout_retry proves the same attempt, wait and retry for every job-failing actions/checkout
(a conditional checkout keeps its if on the attempt only). Tests that pin what one upload or checkout
step does read workflows through ``collapse`` so they keep asserting the step itself; ``collapse``
refuses any chain that is not exactly that shape.
"""

import re

# Wait step name -> (the action the retry repeats, the generated attempt id).
_SHAPES = {
    "name: Wait before retrying an artifact upload lost to the runner network":
        ("uses: actions/upload-artifact@", re.compile(r"upload-artifact-\d+")),
    "name: Wait before retrying a checkout lost to the runner network":
        ("uses: actions/checkout@", re.compile(r"checkout-\d+")),
}


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _step_end(lines, start):
    dash = _indent(lines[start])
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and (_indent(line) < dash + 2 or (_indent(line) == dash and line.lstrip().startswith("- "))):
            break
        end += 1
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return end


def collapse(text):
    lines = text.split("\n")
    out, index = [], 0
    while index < len(lines):
        line = lines[index]
        shape = next((value for wait, value in _SHAPES.items() if line.lstrip() == f"- {wait}"), None)
        if shape is None:
            out.append(line)
            index += 1
            continue
        uses, generated = shape
        dash = _indent(line)
        pad = " " * (dash + 2)
        start = len(out) - 1
        while not (out[start].lstrip().startswith("- ") and _indent(out[start]) == dash):
            start -= 1
        attempt = out[start:]
        first = next(item.split("id:", 1)[1].strip() for item in attempt
                     if re.match(rf"^ {{{dash}}}(?:- |  )id: ", item))
        failed = f"if: ${{{{ !cancelled() && steps.{first}.outcome == 'failure' }}}}"
        wait_end = _step_end(lines, index)
        if lines[index + 1] != pad + failed:
            raise ValueError(f"unexpected upload retry wait for {first}")
        retry_end = _step_end(lines, wait_end)
        if lines[wait_end + 1] != pad + failed or uses not in "\n".join(lines[wait_end:retry_end]):
            raise ValueError(f"unexpected upload retry for {first}")
        cursor = retry_end
        restored = [item for item in attempt if item != pad + "continue-on-error: true"]
        if len(restored) != len(attempt) - 1:
            raise ValueError(f"upload attempt {first} does not continue on error exactly once")
        if generated.fullmatch(first):
            if restored[0] != " " * dash + f"- id: {first}":
                raise ValueError(f"generated upload id {first} is not the first key")
            restored = [" " * dash + "- " + restored[1][dash + 2:]] + restored[2:]
        elif uses == "uses: actions/checkout@":
            raise ValueError(f"checkout attempt id {first} is not generated")
        else:
            original = re.sub(r"[-_]first$", "", first)
            if original == first:
                raise ValueError(f"upload attempt id {first} has no original id")
            restored = [re.sub(rf"id: {re.escape(first)}$", f"id: {original}", item) for item in restored]
            resolve_end = _step_end(lines, cursor)
            if lines[cursor] != " " * dash + f"- id: {original}" or f"artifact-upload-retry: {original} failed" not in (
                    "\n".join(lines[cursor:resolve_end])):
                raise ValueError(f"upload {original} has no resolve step")
            cursor = resolve_end
        out[start:] = restored
        index = cursor
    return "\n".join(out)
