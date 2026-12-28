"""Stand-in for the codex CLI. Behavior is chosen with FAKE_MODE."""

import json
import os
import sys
import time

MODE = os.environ.get("FAKE_MODE", "findings")
args = sys.argv[1:]

if args[:1] == ["--version"]:
    print("codex-cli 0.0.0-fake")
    sys.exit(0)
if "--help" in args:
    if args[:2] == ["exec", "review"]:
        print("--base --json --ephemeral -o, --output-last-message")
    else:
        print("-s, --sandbox <SANDBOX_MODE>")
    sys.exit(0)
if args[:2] == ["login", "status"]:
    if MODE == "logged_out":
        print("Not logged in", file=sys.stderr)
        sys.exit(1)
    print("Logged in using ChatGPT", file=sys.stderr)  # the real CLI writes this to stderr
    sys.exit(0)

out_file = args[args.index("-o") + 1] if "-o" in args else None
cwd = os.getcwd()

FINDINGS_TEXT = f"""The change introduces a regression in path handling.

Full review comments:

- [P1] Division by zero when count is empty — {cwd}/a.py:3-4
  `average()` divides by `len(xs)` without checking for an empty list.
  Calling it with [] raises ZeroDivisionError.

- [P3] Unused import — {cwd}/b.py:1
  `os` is imported but never used.
"""


def emit(event):
    print(json.dumps(event), flush=True)


emit({"type": "thread.started", "thread_id": "fake"})
emit({"type": "turn.started"})

if MODE == "hang":
    time.sleep(600)
if MODE == "exit1":
    print("boom", file=sys.stderr)
    sys.exit(1)
if MODE == "auth":
    print("Error: 401 Unauthorized. Please run codex login.", file=sys.stderr)
    sys.exit(1)
if MODE == "garbage":
    print("this is not json")
    sys.exit(0)
if MODE == "modify":
    with open(os.path.join(cwd, "a.py"), "a") as fh:
        fh.write("# touched\n")

if MODE == "truncated":  # stream stops mid-review: no turn.completed, no final message file
    emit({"type": "item.completed", "item": {"id": "i1", "type": "agent_message",
                                             "text": "I will inspect the diff next."}})
    sys.exit(0)

text = {
    "findings": FINDINGS_TEXT, "modify": FINDINGS_TEXT,
    "clean": "I did not find any discrete, actionable bugs in this change.",
    "clean_correct": "The patch looks correct. It only renames a local variable.",
    "cannot_complete": "I could not complete the review because the repository files are inaccessible.",
    "unrecognized": "The change rewrites average() to drop the empty-list branch.",
    "unparsed": FINDINGS_TEXT + "\n- [P2] A finding without a location\n",
    "no_response": "Reviewer failed to output a response.",
    "empty": "",
}.get(MODE, FINDINGS_TEXT)

if MODE == "structured":
    emit({"type": "item.completed", "item": {"type": "exited_review_mode", "review_output": {
        "findings": [{"title": "[P0] Data loss on save", "body": "Overwrites the file.",
                      "confidence_score": 0.8, "priority": 0,
                      "code_location": {"absolute_file_path": f"{cwd}/a.py", "line_range": {"start": 2, "end": 2}}}],
        "overall_correctness": "patch is incorrect", "overall_explanation": "One blocking bug.",
        "overall_confidence_score": 0.7}}})
    text = "One blocking bug."

if text:
    emit({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": text}})
usage = {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 300}
if MODE == "zero_usage":  # what codex exec review 0.179 actually reports
    usage = {k: 0 for k in usage}
emit({"type": "turn.completed", "usage": usage})
if out_file and MODE != "no_last_file":
    with open(out_file, "w") as fh:
        fh.write(text)
sys.exit(0)
