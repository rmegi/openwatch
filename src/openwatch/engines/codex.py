"""Codex adapter: `codex exec review` (Codex's native review workflow) in a read-only sandbox."""

from __future__ import annotations

import json
import re
import subprocess

from ..procs import ProcResult
from .base import Engine, EngineContext, EngineOutcome, tail, unavailable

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
        for event in events:
            etype = event.get("type") if isinstance(event, dict) else None
            if etype == "turn.completed" and isinstance(event.get("usage"), dict):
                for key, val in event["usage"].items():
                    if isinstance(val, int):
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

        if usage_total and any(usage_total.values()):
            outcome.usage = {"availability": "measured", "source": "codex turn.completed events",
                             **usage_total}
        elif usage_total:
            # `codex exec review` (0.179) reports all-zero usage; treating that as measured would be false.
            outcome.usage = {"availability": "unavailable",
                             "note": "codex reported zero for every token count, so the real usage is unknown",
                             "reported": usage_total}
        outcome.cost = {"availability": "unavailable", "actual_usd": None,
                        "note": "Codex does not report a per-run price; ChatGPT plan usage counts against plan limits."}

        last_path = ctx.raw_dir / "last_message.md"
        final_text = last_path.read_text(errors="replace") if last_path.exists() else ""
        if not final_text.strip() and agent_messages:
            final_text = agent_messages[-1]

        if structured is not None:
            outcome.finding_format = "codex-structured"
            outcome.findings = list(structured.get("findings") or [])
            outcome.summary = structured.get("overall_explanation")
            outcome.engine_meta["overall_correctness"] = structured.get("overall_correctness")
            outcome.engine_meta["overall_confidence_score"] = structured.get("overall_confidence_score")
            return outcome

        outcome.finding_format = "codex-text"
        if not final_text.strip():
            if proc.exit_code == 0 and not proc.timed_out:
                outcome.errors.append("codex produced no review output")
            outcome.engine_meta["stderr_tail"] = tail(proc.stderr())
            return outcome
        if final_text.strip() == NO_RESPONSE:
            outcome.errors.append(f"codex: {NO_RESPONSE}")
            return outcome
        findings, unparsed = parse_review_text(final_text)
        outcome.findings = findings
        if unparsed:
            outcome.warnings.append(f"{len(unparsed)} finding-like line(s) could not be parsed; "
                                    "see diagnostics and the original output")
            outcome.engine_meta["unparsed_lines"] = unparsed
        header = FINDINGS_HEADER_RE.search(final_text)
        outcome.summary = (final_text[:header.start()] if header else final_text).strip() or None
        if header and not findings:
            outcome.warnings.append("review output announces findings but none could be parsed")
        return outcome


__all__ = ["CodexEngine", "parse_review_text", "unavailable"]
