"""Engine adapter interface.

An adapter turns a snapshot into one invocation of an engine's own review
workflow and reports what happened. It never decides the final status: it
reports facts (errors, warnings, findings as the engine stated them) and the
runner applies one status policy to every engine.
"""

from __future__ import annotations

import json
import os
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from ..procs import ProcResult, run_process, run_simple
from ..snapshot import Snapshot

AUTH_ERROR_RE = re.compile(
    r"not logged in|please (run )?/?login|log ?in required|authentication (failed|required|error)|"
    r"invalid api key|unauthori[sz]ed|\b401\b|oauth token (has )?expired|credentials? (are )?(missing|invalid)",
    re.IGNORECASE,
)


def unavailable(note: str) -> dict:
    return {"availability": "unavailable", "note": note}


def usage_from_counters(raw, source: str) -> dict:
    """Label usage `measured` only when real numeric counters are present.

    Booleans are not counters. Empty or all-zero usage is `unavailable`, with what was
    reported kept for inspection.
    """
    counters = {}
    if isinstance(raw, dict):
        counters = {k: v for k, v in raw.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if not counters:
        result = unavailable("engine reported no numeric usage counters")
    elif not any(counters.values()):
        result = unavailable("engine reported zero for every usage counter, so real usage is unknown")
    else:
        return {"availability": "measured", "source": source, **counters}
    if raw:
        result["reported"] = raw
    return result


@dataclass
class PRInfo:
    title: str
    body: str | None  # None: deliberately withheld (e.g. historical case)
    url: str | None


@dataclass
class Rules:
    """A versioned review policy appended to the engine's instructions."""
    name: str
    text: str
    sha256: str

    @property
    def version(self) -> str:
        return f"{self.name}@{self.sha256[:12]}"


@dataclass
class EngineContext:
    snapshot: Snapshot
    pr: PRInfo
    raw_dir: Path
    model: str | None
    effort: str | None
    timeout_s: float
    cancel_event: threading.Event | None = None
    rules: Rules | None = None


@dataclass
class EngineOutcome:
    proc: ProcResult | None
    finding_format: str
    findings: list = field(default_factory=list)
    summary: str | None = None
    errors: list[str] = field(default_factory=list)      # the review did not happen or cannot be trusted
    warnings: list[str] = field(default_factory=list)    # the review happened but is incomplete
    coverage_limitations: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=lambda: unavailable("engine did not report usage"))
    cost: dict = field(default_factory=lambda: unavailable("engine did not report cost"))
    resolved_model: str | None = None
    engine_meta: dict = field(default_factory=dict)
    cancelled: bool = False  # set when cancelled before or during the engine process

    @classmethod
    def cancelled_before_start(cls, finding_format: str) -> "EngineOutcome":
        return cls(proc=None, finding_format=finding_format, cancelled=True,
                   errors=["cancelled before the engine started"])


class Engine(ABC):
    name: str
    default_bin: str
    bin_env_var: str
    finding_format: str

    def binary(self) -> str:
        return os.environ.get(self.bin_env_var, self.default_bin)

    def cli_version(self) -> str | None:
        try:
            return run_simple([self.binary(), "--version"], timeout_s=30).strip() or None
        except Exception:  # noqa: BLE001 - version is informational
            return None

    def preflight(self) -> list[str]:
        """Problems that make a run pointless (e.g. not logged in). Empty means go."""
        return []

    @abstractmethod
    def describe(self, ctx: EngineContext) -> dict:
        """Prompt, rule and tool configuration recorded in the input manifest."""

    @abstractmethod
    def command(self, ctx: EngineContext) -> tuple[list[str], str | None]:
        """Return argv and optional stdin text."""

    @abstractmethod
    def interpret(self, ctx: EngineContext, proc: ProcResult) -> EngineOutcome:
        """Turn the captured output into an outcome without altering what the engine said."""

    def run(self, ctx: EngineContext) -> EngineOutcome:
        if ctx.cancel_event is not None and ctx.cancel_event.is_set():
            return EngineOutcome.cancelled_before_start(self.finding_format)
        problems = self.preflight()
        if problems:
            return EngineOutcome(proc=None, finding_format=self.finding_format, errors=problems)
        argv, stdin_text = self.command(ctx)
        (ctx.raw_dir / "command.json").write_text(json.dumps(
            {"argv": argv, "cwd": str(ctx.snapshot.path), "stdin": stdin_text}, indent=2))
        proc = run_process(argv, cwd=ctx.snapshot.path, stdout_path=ctx.raw_dir / "stdout.txt",
                           stderr_path=ctx.raw_dir / "stderr.txt", timeout_s=ctx.timeout_s,
                           stdin_text=stdin_text, cancel_event=ctx.cancel_event)
        if proc.cancelled and not proc.extra.get("launched", True):
            outcome = EngineOutcome.cancelled_before_start(self.finding_format)
            outcome.proc = proc
            return outcome
        if proc.launch_error:
            return EngineOutcome(proc=proc, finding_format=self.finding_format,
                                 errors=[f"could not start {argv[0]}: {proc.launch_error}"])
        outcome = self.interpret(ctx, proc)
        outcome.cancelled = proc.cancelled
        if proc.timed_out:
            outcome.errors.insert(0, f"timed out after {ctx.timeout_s:g}s; process was stopped")
        elif proc.cancelled:
            outcome.errors.insert(0, "cancelled; process was stopped")
        elif proc.exit_code != 0:
            outcome.errors.insert(0, f"{self.name} exited with code {proc.exit_code}")
        auth = AUTH_ERROR_RE.search(proc.stderr()[-4000:]) if proc.exit_code != 0 else None
        if auth:
            outcome.errors.append(f"authentication problem reported: {auth.group(0)!r}")
        return outcome


def tail(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-limit:]
