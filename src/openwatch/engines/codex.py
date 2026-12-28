"""Codex adapter: `codex exec review` (Codex's native review workflow) in a read-only sandbox."""

from __future__ import annotations

import json
import re
import subprocess

from ..procs import ProcResult
from .base import Engine, EngineContext, EngineOutcome, tail, unavailable, usage_from_counters

FINDING_LINE_RE = re.compile(r"^- (?P<title>.+) — (?P<path>.+?):(?P<start>\d+)(?:-(?P<end>\d+))?\s*$")
PRIORITY_RE = re.compile(r"^\[(P\d)\]\s*")
FINDINGS_HEADER_RE = re.compile(r"^(Full review comments|Review comments?):\s*$", re.MULTILINE)
NO_RESPONSE = "Reviewer failed to output a response."


def parse_review_text(text: str) -> tuple[list[dict], list[str]]:
    """Parse Codex's rendered review text into findings.

    Returns (findings, unparsed) where `unparsed` lists finding-like lines that
    did not match the expected layout, so they can be shown, never dropped.
    """
    findings: list[dict] = []
    unparsed: list[str] = []
    current: dict | None = None
    in_block = bool(FINDINGS_HEADER_RE.search(text))
    seen_header = False
    for line in text.splitlines():
        if FINDINGS_HEADER_RE.match(line):
            seen_header = True
            continue
        if line.startswith("- "):
            match = FINDING_LINE_RE.match(line)
            if match and (seen_header or not in_block):
                title = match["title"].strip()
                prio = PRIORITY_RE.match(title)
                current = {
                    "title": title, "priority": prio.group(1) if prio else None,
                    "path": match["path"], "line_start": int(match["start"]),
                    "line_end": int(match["end"] or match["start"]), "body_lines": [],
                }
                findings.append(current)
                continue
            if seen_header or PRIORITY_RE.match(line[2:]):
                unparsed.append(line)
                current = None
                continue
        if current is not None and (line.startswith("  ") or line == ""):
            current["body_lines"].append(line[2:] if line.startswith("  ") else "")
        elif current is not None:
            current = None
    for item in findings:
        item["body"] = "\n".join(item.pop("body_lines")).strip()
    return findings, unparsed


def _find_structured_review(event) -> dict | None:
    """Locate a structured review payload ({findings: [...], overall_*}) anywhere in an event."""
    if isinstance(event, dict):
        if isinstance(event.get("findings"), list) and any(k.startswith("overall_") for k in event):
            return event
        for value in event.values():
            found = _find_structured_review(value)
            if found is not None:
                return found
    elif isinstance(event, list):
        for value in event:
            found = _find_structured_review(value)
            if found is not None:
                return found
    return None


class CodexEngine(Engine):
    name = "codex"
    default_bin = "codex"
    bin_env_var = "OPENWATCH_CODEX_BIN"
    finding_format = "codex"

    def preflight(self) -> list[str]:
        try:
            proc = subprocess.run([self.binary(), "login", "status"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [f"could not run codex login status: {exc}"]
        # Codex prints the status on stderr; accept either stream.
        status = f"{proc.stdout}\n{proc.stderr}".strip()
        if proc.returncode != 0 or not re.search(r"^logged in", status, re.IGNORECASE | re.MULTILINE):
            return [f"codex is not logged in (exit {proc.returncode}): {status[:200]}"]
        return []

    def describe(self, ctx: EngineContext) -> dict:
        return {
            "workflow": "codex exec review --base (native review)",
            "prompt": {"version": "codex-native", "custom_instructions": None},
            "rules_version": None,
            "rules_note": ("review rules were given but not applied: native Codex review takes no custom "
                           "policy here, so both engines are not getting the same guidance") if ctx.rules else None,
            "pr_description": "not used by native review",
            "tools": {"sandbox": "read-only", "network": "blocked by read-only sandbox",
                      "session_persistence": "ephemeral"},
        }

    def command(self, ctx: EngineContext) -> tuple[list[str], str | None]:
        argv = [self.binary(), "exec", "-s", "read-only", "review",
                "--base", ctx.snapshot.base_branch, "--json", "--ephemeral",
                "-o", str(ctx.raw_dir / "last_message.md")]
        if ctx.pr.title:
            argv += ["--title", ctx.pr.title]
        if ctx.model:
            argv += ["-m", ctx.model]
        if ctx.effort:
            argv += ["-c", f"model_reasoning_effort={ctx.effort}"]
        return argv, None

    def interpret(self, ctx: EngineContext, proc: ProcResult) -> EngineOutcome:
        outcome = EngineOutcome(proc=proc, finding_format=self.finding_format)
        events, bad_lines = [], 0
        for line in proc.stdout().splitlines():
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                bad_lines += 1
        if bad_lines:
            outcome.engine_meta["non_json_stdout_lines"] = bad_lines

        usage_total: dict[str, int] = {}
        agent_messages: list[str] = []
        structured = None
        turn_completed = False
        for event in events:
            etype = event.get("type") if isinstance(event, dict) else None
            if etype == "turn.completed":
                turn_completed = True
                for key, val in (event.get("usage") or {}).items():
                    if isinstance(val, int) and not isinstance(val, bool):
                        usage_total[key] = usage_total.get(key, 0) + val
            elif etype in ("error", "turn.failed"):
                msg = event.get("message") or (event.get("error") or {}).get("message") or json.dumps(event)
                outcome.errors.append(f"codex reported {etype}: {msg}")
            elif etype in ("item.completed",):
                item = event.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    agent_messages.append(item["text"])
            if isinstance(event, dict) and outcome.resolved_model is None:
                model = event.get("model") or (event.get("thread") or {}).get("model")
                if isinstance(model, str):
                    outcome.resolved_model = model
            structured = _find_structured_review(event) or structured
        outcome.engine_meta["event_count"] = len(events)
        outcome.engine_meta["event_types"] = sorted({e.get("type") for e in events
                                                     if isinstance(e, dict) and e.get("type")})

        outcome.usage = usage_from_counters(usage_total, "codex turn.completed events")
        outcome.cost = {"availability": "unavailable", "actual_usd": None,
                        "note": "Codex does not report a per-run price; ChatGPT plan usage counts against plan limits."}

        last_path = ctx.raw_dir / "last_message.md"
        final_text = last_path.read_text(errors="replace") if last_path.exists() else ""
        outcome.engine_meta["completion_evidence"] = {
            "turn_completed_event": turn_completed,
            "final_message_file": bool(final_text.strip()),
            "agent_messages": len(agent_messages),
        }
        if agent_messages:
            outcome.engine_meta["last_agent_message"] = tail(agent_messages[-1], 2000)

        # Completion evidence: Codex emits turn.completed when the turn finishes and writes the
        # final message file (-o) only at the end. Without both, the review did not finish.
        if proc.timed_out or proc.cancelled:
            return outcome
        if not turn_completed:
            outcome.errors.append("codex did not report turn.completed; the review did not finish")
        if not final_text.strip():
            outcome.errors.append("codex wrote no final review message")
        if outcome.errors:
            outcome.engine_meta["stderr_tail"] = tail(proc.stderr())
            return outcome

        if structured is not None:
            return self._from_structured(outcome, structured)

        outcome.finding_format = "codex-text"
        if final_text.strip() == NO_RESPONSE:
            outcome.errors.append(f"codex: {NO_RESPONSE}")
            return outcome
        findings, unparsed = parse_review_text(final_text)
        outcome.findings = findings
        header = FINDINGS_HEADER_RE.search(final_text)
        outcome.summary = (final_text[:header.start()] if header else final_text).strip() or None
        if unparsed:
            outcome.warnings.append(f"{len(unparsed)} finding-like line(s) could not be parsed; "
                                    "see diagnostics and the original output")
            outcome.engine_meta["unparsed_lines"] = unparsed
        if header and not findings:
            outcome.warnings.append("review output announces findings but none could be parsed")
        if not header:
            # No findings section. Accept a clean review only on a positive no-issues verdict.
            verdict = classify_clean_verdict(final_text)
            outcome.engine_meta["clean_verdict"] = verdict
            if verdict != "clean":
                outcome.warnings.append(
                    "codex returned no findings section and its message is not a recognized "
                    "no-issues verdict, so a clean review could not be confirmed; read the original output")
        return outcome

    @staticmethod
    def _from_structured(outcome: EngineOutcome, structured: dict) -> EngineOutcome:
        outcome.finding_format = "codex-structured"
        findings = structured.get("findings")
        correctness = structured.get("overall_correctness")
        outcome.engine_meta["overall_correctness"] = correctness
        outcome.engine_meta["overall_confidence_score"] = structured.get("overall_confidence_score")
        explanation = structured.get("overall_explanation")
        outcome.summary = explanation if isinstance(explanation, str) else None
        if not isinstance(findings, list):
            outcome.errors.append("codex structured review has no findings list")
            return outcome
        outcome.findings = findings
        if not isinstance(correctness, str) or not correctness.strip():
            outcome.warnings.append("codex structured review has no overall_correctness verdict")
        return outcome


# A zero-finding text review is accepted only when it positively states that nothing was found,
# and says nothing about being unable to finish. Anything else stays partial for a human to read.
CLEAN_VERDICT_RE = re.compile(
    r"\b(?:did not|didn't|could not|couldn't)\s+(?:find|identify|spot|see)\s+any\b"
    r"|\b(?:found|identified|there (?:are|were)|has|have)\s+no\b[^.\n]{0,60}\b(?:bugs?|issues?|problems?|"
    r"regressions?|defects?|findings?|concerns?)\b"
    r"|\bno\s+(?:discrete|actionable|blocking|correctness|significant)?\s*(?:bugs?|issues?|problems?|"
    r"regressions?|defects?|findings?)\b"
    r"|\b(?:patch|change|diff|code)\s+(?:looks|is|appears|seems)\s+(?:correct|good|fine|sound)\b",
    re.IGNORECASE)
INCOMPLETE_RE = re.compile(
    r"\b(?:could not|couldn't|unable to|was not able|wasn't able|not able to|failed to|cannot|can't)\s+"
    r"(?:complete|finish|access|read|open|inspect|review|run|load|determine)\b"
    r"|\b(?:inaccessible|permission denied|timed out|ran out of)\b"
    r"|\b(?:I will|I'll|I am going to|let me|next,? I)\b",
    re.IGNORECASE)


def classify_clean_verdict(text: str) -> str:
    """Return 'clean', 'incomplete' or 'unrecognized' for a review message with no findings section."""
    if INCOMPLETE_RE.search(text):
        return "incomplete"
    if CLEAN_VERDICT_RE.search(text):
        return "clean"
    return "unrecognized"


__all__ = ["CodexEngine", "classify_clean_verdict", "parse_review_text", "unavailable"]
