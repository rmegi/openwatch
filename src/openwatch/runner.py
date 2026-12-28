"""Run one engine against one PR revision and store everything needed to inspect it later."""

from __future__ import annotations

import json
import secrets
import threading
import traceback
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import RESULT_SCHEMA_VERSION, __version__
from .engines import Engine, EngineContext, EngineOutcome, PRInfo
from .engines.base import Rules
from .normalize import normalize_findings
from .procs import utc_now
from .report import render_report
from .snapshot import Snapshot, compare_fingerprints, fingerprint, prepare_snapshot

COMPLETED, PARTIAL, FAILED, CANCELLED = "completed", "partial", "failed", "cancelled"

BASE_LIMITATIONS = [
    "Snapshot holds only history reachable from base and head; later commits and other branches are absent.",
    "Dependencies are not installed; the engine could inspect code but not build or run it.",
]


@dataclass
class ReviewTarget:
    repository: str            # owner/name
    pr_number: int | None
    pr_url: str | None
    title: str
    body: str | None           # None: withheld from the engine
    base_sha: str
    head_sha: str
    revision_source: str       # "pr-latest", "explicit" or "case"
    git_source: Path           # local repository that contains both commits
    base_ref_name: str | None = None
    head_ref_name: str | None = None
    pr_latest_head_sha: str | None = None
    case_id: str | None = None


def new_run_id(engine: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{engine}-{secrets.token_hex(3)}"


@dataclass
class Integrity:
    """Whether the review left the snapshot unchanged, and whether that was actually verified."""
    verified: bool = False
    problems: list[str] | None = None
    error: str | None = None

    @property
    def source_unchanged(self) -> bool | None:
        if not self.verified:
            return None  # unknown: never claim "unchanged" without a completed check
        return not self.problems

    def to_dict(self) -> dict:
        return {"source_unchanged": self.source_unchanged, "verified": self.verified,
                "problems": self.problems or [], "verification_error": self.error}


def decide_status(outcome: EngineOutcome | None, integrity: Integrity, rejected: list,
                  setup_error: str | None) -> tuple[str, list[str]]:
    """One status policy for every engine. A clean exit alone never means `completed`."""
    if outcome is not None and (outcome.cancelled or (outcome.proc is not None and outcome.proc.cancelled)):
        return CANCELLED, list(outcome.errors) or ["cancelled"]
    if setup_error:
        return FAILED, [setup_error]
    assert outcome is not None
    if outcome.errors:
        return FAILED, list(outcome.errors)
    reasons = list(outcome.warnings)
    if rejected:
        reasons.append(f"{len(rejected)} finding(s) could not be normalized; kept in diagnostics")
    if not integrity.verified:
        reasons.append(f"source integrity could not be verified: {integrity.error or 'check did not run'}")
    reasons += [f"source integrity: {p}" for p in integrity.problems or []]
    return (PARTIAL, reasons) if reasons else (COMPLETED, [])


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")


def run_review(target: ReviewTarget, engine: Engine, runs_dir: Path, *, model: str | None = None,
               effort: str | None = None, timeout_s: float = 1800,
               cancel_event: threading.Event | None = None, rules: Rules | None = None) -> Path:
    run_id = new_run_id(engine.name)
    # Engines run inside the snapshot, so every path handed to them must be absolute.
    run_dir = runs_dir.resolve() / run_id
    raw_dir = run_dir / "raw"
    raw_dir.mkdir(parents=True)
    started_at = utc_now()

    manifest = {
        "schema_version": RESULT_SCHEMA_VERSION, "tool_version": __version__,
        "run_id": run_id, "attempt_id": str(uuid.uuid4()), "created_at": started_at,
        "case_id": target.case_id,
        "repository": target.repository,
        "pr": {"number": target.pr_number, "url": target.pr_url, "title": target.title,
               "base_ref_name": target.base_ref_name, "head_ref_name": target.head_ref_name,
               "latest_head_sha_at_load": target.pr_latest_head_sha},
        "revisions": {"base": target.base_sha, "head": target.head_sha, "merge_base": None,
                      "source": target.revision_source},
        "snapshot": None, "companion_revisions": {},
        "engine": {"name": engine.name, "cli_version": engine.cli_version(),
                   "configured_model": model, "effort": effort},
        "limits": {"timeout_s": timeout_s},
    }
    _write_json(run_dir / "manifest.json", manifest)

    outcome: EngineOutcome | None = None
    snapshot: Snapshot | None = None
    integrity = Integrity()
    setup_error = None
    findings: list[dict] = []
    rejected: list[dict] = []
    crash = None
    try:
        if cancel_event is not None and cancel_event.is_set():
            # Queued work cancelled before it began: do not prepare a snapshot or start an engine.
            outcome = EngineOutcome.cancelled_before_start(engine.finding_format)
        else:
            snapshot = prepare_snapshot(target.git_source, target.base_sha, target.head_sha,
                                        run_dir / "snapshot")
            manifest["revisions"]["merge_base"] = snapshot.merge_base_sha
            manifest["snapshot"] = {k: v for k, v in snapshot.to_dict().items() if k != "path"} | {
                "path": "snapshot"}
            ctx = EngineContext(snapshot=snapshot, pr=PRInfo(target.title, target.body, target.pr_url),
                                raw_dir=raw_dir, model=model, effort=effort, timeout_s=timeout_s,
                                cancel_event=cancel_event, rules=rules)
            manifest["engine"].update(engine.describe(ctx))
            _write_json(run_dir / "manifest.json", manifest)

            before = fingerprint(snapshot.path)
            outcome = engine.run(ctx)
            try:
                integrity = Integrity(verified=True,
                                      problems=compare_fingerprints(before, fingerprint(snapshot.path)))
            except Exception as exc:  # noqa: BLE001 - an unverifiable source is "unknown", not "unchanged"
                integrity = Integrity(verified=False, error=f"{type(exc).__name__}: {exc}")
        if outcome.findings and not outcome.errors:
            findings, rejected = normalize_findings(engine.name, outcome.finding_format,
                                                    outcome.findings, snapshot.path)
        elif outcome.findings:
            # The run failed, but keep whatever the engine said for diagnostics.
            rejected = [{"index": i, "reason": "run did not complete; finding not accepted", "raw": f}
                        for i, f in enumerate(outcome.findings)]
    except Exception as exc:  # noqa: BLE001 - every failure must become a visible failed result
        setup_error = f"{type(exc).__name__}: {exc}"
        crash = traceback.format_exc()

    status, reasons = decide_status(outcome, integrity, rejected if outcome and not outcome.errors else [],
                                    setup_error)
    proc = outcome.proc if outcome else None
    result = {
        "schema_version": RESULT_SCHEMA_VERSION,
        "run_id": run_id, "attempt_id": manifest["attempt_id"], "case_id": target.case_id,
        "status": status, "status_reasons": reasons,
        "repository": target.repository, "pr": manifest["pr"], "revisions": manifest["revisions"],
        "snapshot_id": snapshot.snapshot_id if snapshot else None,
        "engine": manifest["engine"] | {"resolved_model": outcome.resolved_model if outcome else None},
        "timing": {"started_at": started_at, "ended_at": utc_now(),
                   "engine_duration_s": proc.duration_s if proc else None},
        "process": {"argv": proc.argv if proc else None, "exit_code": proc.exit_code if proc else None,
                    "timed_out": proc.timed_out if proc else False,
                    "cancelled": bool(outcome and outcome.cancelled) or bool(proc and proc.cancelled)},
        "integrity": integrity.to_dict(),
        "coverage": {"limitations": BASE_LIMITATIONS + (outcome.coverage_limitations if outcome else []),
                     "changed_files": snapshot.changed_files if snapshot else []},
        "summary": outcome.summary if outcome else None,
        "findings": findings,
        "usage": outcome.usage if outcome else {"availability": "unavailable", "note": "engine did not run"},
        "cost": outcome.cost if outcome else {"availability": "unavailable", "actual_usd": None,
                                              "note": "engine did not run"},
        "diagnostics": {"errors": outcome.errors if outcome else [],
                        "warnings": outcome.warnings if outcome else [],
                        "rejected_findings": rejected, "engine_meta": outcome.engine_meta if outcome else {},
                        "finding_format": outcome.finding_format if outcome else None,
                        "traceback": crash},
        "raw_files": sorted(str(p.relative_to(run_dir)) for p in raw_dir.iterdir()),
    }
    # Render before saving, so result.json never claims success for a run whose report failed.
    try:
        report_text = render_report(result)
    except Exception as exc:  # noqa: BLE001
        result["status"] = FAILED
        result["status_reasons"] = [f"report generation failed ({type(exc).__name__}: {exc}); "
                                    "the review output was not verified as presentable"] + result["status_reasons"]
        result["diagnostics"]["report_error"] = traceback.format_exc()
        report_text = fallback_report(result)
    _write_json(run_dir / "result.json", result)
    (run_dir / "report.md").write_text(report_text)
    return run_dir


def fallback_report(result: dict) -> str:
    """Minimal report used when normal rendering fails; it must not depend on engine output."""
    lines = [f"# Review run {result['run_id']}", "",
             f"❌ **{result['status'].upper()}**: the report could not be rendered. "
             "This is not a clean review.", "", "Reasons:"]
    lines += [f"- {r}" for r in result["status_reasons"]]
    lines += ["", "Inspect `result.json` (diagnostics.report_error) and the original output in `raw/`.", ""]
    return "\n".join(lines)


def load_result(runs_dir: Path, run_id: str) -> dict:
    path = Path(run_id)
    if not path.is_dir():
        path = runs_dir / run_id
    result_path = path / "result.json"
    if not result_path.exists():
        raise FileNotFoundError(f"no result.json for run {run_id!r} in {runs_dir}")
    return json.loads(result_path.read_text())
