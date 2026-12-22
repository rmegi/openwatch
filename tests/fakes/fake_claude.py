"""Stand-in for the claude CLI in print mode. Behavior is chosen with FAKE_MODE."""

import json
import os
import sys
import time

MODE = os.environ.get("FAKE_MODE", "findings")
args = sys.argv[1:]

if args[:1] == ["--version"]:
    print("9.9.9 (Claude Code, fake)")
    sys.exit(0)
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": MODE != "logged_out", "authMethod": "claude.ai",
                      "email": "someone@example.com"}))
    sys.exit(0 if MODE != "logged_out" else 1)
if args[:1] == ["--help"]:
    print("--json-schema --permission-mode --allowedTools --tools --strict-mcp-config --no-session-persistence")
    sys.exit(0)

if MODE == "hang_before_read":  # never reads stdin, so a large prompt fills the pipe
    time.sleep(600)
prompt = sys.stdin.read()
if os.environ.get("FAKE_PROMPT_OUT"):
    with open(os.environ["FAKE_PROMPT_OUT"], "w") as fh:
        fh.write(prompt)

FINDING = {
    "title": "Empty list crashes average()", "body": "average([]) divides by zero.",
    "file": "a.py", "line_start": 3, "line_end": 4, "severity": "high", "confidence": "high",
    "trigger": "Caller passes an empty list.", "consequence": "ZeroDivisionError.",
    "evidence": "a.py:3 returns sum(xs) / len(xs).", "introduced_by_change": True,
}
SPARSE = {"title": "Possible race", "body": "Two writers may interleave.", "file": None, "severity": "medium"}


def envelope(structured=None, is_error=False, result="done", subtype="success"):
    return {
        "type": "result", "subtype": subtype, "is_error": is_error, "result": result,
        "structured_output": structured, "num_turns": 4, "duration_ms": 1000,
        "total_cost_usd": 0.0421,
        "usage": {"input_tokens": 900, "output_tokens": 250, "cache_read_input_tokens": 5000},
        "modelUsage": {"claude-fake-1": {"inputTokens": 900}},
    }


if MODE == "hang":
    time.sleep(600)
if MODE == "garbage":
    print("not json at all")
    sys.exit(0)
if MODE == "is_error":
    print(json.dumps(envelope(is_error=True, result="Invalid API key · Please run /login",
                              subtype="error_during_execution")))
    sys.exit(1)
if MODE in ("modify", "break_git"):
    with open("b.py", "w") as fh:
        fh.write("changed\n")
if MODE == "break_git":  # makes the post-review integrity check itself fail
    with open(os.path.join(".git", "HEAD"), "w") as fh:
        fh.write("garbage\n")

# Received results that skip the schema; written exactly as given.
RAW = {
    "missing_fields": {"findings": []},
    "string_bool": {"findings": [], "summary": "Could not finish.", "coverage_limitations": [],
                    "review_complete": "false"},
    "object_summary": {"findings": [], "summary": {"unexpected": "object"}, "coverage_limitations": [],
                       "review_complete": True},
    "bad_limits": {"findings": [], "summary": "ok", "coverage_limitations": [{"x": 1}], "review_complete": True},
    "not_object": ["findings"],
    "findings_bad_summary": {"findings": [FINDING], "summary": 42, "coverage_limitations": [],
                             "review_complete": True},
}
if MODE in RAW:
    print(json.dumps(envelope(structured=RAW[MODE])))
    sys.exit(0)
if MODE in ("empty_usage", "bool_usage"):
    env = envelope(structured={"findings": [], "summary": "ok", "coverage_limitations": [],
                               "review_complete": True})
    env["usage"] = {} if MODE == "empty_usage" else {"input_tokens": True, "service_tier": "standard"}
    env["total_cost_usd"] = True if MODE == "bool_usage" else env["total_cost_usd"]
    print(json.dumps(env))
    sys.exit(0)

structured = {
    "findings": {"findings": [FINDING]}, "modify": {"findings": [FINDING]},
    "clean": {"findings": []},
    "sparse": {"findings": [SPARSE, {"title": "", "body": ""}, "not an object"]},
    "incomplete": {"findings": [FINDING], "review_complete": False},
    "wrong_shape": {"issues": []},
}.get(MODE, {"findings": [FINDING]})
structured.setdefault("summary", "Reviewed the change.")
structured.setdefault("coverage_limitations", ["Did not run tests."])
structured.setdefault("review_complete", True)

if MODE == "text_only":
    print(json.dumps(envelope(structured=None, result="```json\n" + json.dumps(structured) + "\n```")))
else:
    print(json.dumps(envelope(structured=structured)))
sys.exit(0)
