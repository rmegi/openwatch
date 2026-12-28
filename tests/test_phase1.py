"""Regression tests for issue #1 (Phase 1 correctness)."""

import json
import sys
import threading
import time

import pytest

from openwatch import runner as runner_mod
from openwatch.engines import get_engine
from openwatch.engines.base import usage_from_counters
from openwatch.engines.claude import validate_review
from openwatch.engines.codex import classify_clean_verdict
from openwatch.procs import run_process
from openwatch.runner import run_review

# Generous bound: each case should finish in well under a second of real work plus the timeout.
BOUND_S = 8.0


def review(target, tmp_path, engine, **kw):
    run_dir = run_review(target, get_engine(engine), tmp_path / "runs", **kw)
    return run_dir, json.loads((run_dir / "result.json").read_text())


# 1. Codex completion evidence ------------------------------------------------------------

@pytest.mark.parametrize("mode,status", [
    ("cannot_complete", "partial"),   # turn.completed, but the message is not a clean verdict
    ("unrecognized", "partial"),      # no findings section and no recognizable verdict
    ("truncated", "failed"),          # no turn.completed and no final message file
    ("no_last_file", "failed"),       # turn.completed but the final message file was never written
])
def test_codex_unconfirmed_output_is_never_a_clean_review(target, tmp_path, fake_engines, mode, status):
    fake_engines(mode)
    run_dir, result = review(target, tmp_path, "codex")
    assert result["status"] == status, result["status_reasons"]
    assert result["status_reasons"]
    assert "This is not a clean result" in (run_dir / "report.md").read_text() or status == "partial"
    assert (run_dir / "raw" / "stdout.txt").read_text()  # original output kept


def test_codex_truncated_keeps_last_message_for_inspection(target, tmp_path, fake_engines):
    fake_engines("truncated")
    _, result = review(target, tmp_path, "codex")
    meta = result["diagnostics"]["engine_meta"]
    assert meta["completion_evidence"] == {"turn_completed_event": False, "final_message_file": False,
                                           "agent_messages": 1}
    assert meta["last_agent_message"] == "I will inspect the diff next."


@pytest.mark.parametrize("mode", ["clean", "clean_correct"])
def test_codex_positive_clean_verdict_still_completes(target, tmp_path, fake_engines, mode):
    fake_engines(mode)
    _, result = review(target, tmp_path, "codex")
    assert result["status"] == "completed", result["status_reasons"]
    assert result["findings"] == []
    assert result["diagnostics"]["engine_meta"]["clean_verdict"] == "clean"


@pytest.mark.parametrize("text,verdict", [
    ("I did not find any discrete, actionable bugs in this change.", "clean"),
    ("No issues found.", "clean"),
    ("The patch is correct.", "clean"),
    ("I could not complete the review because the repository files are inaccessible.", "incomplete"),
    ("I will inspect the diff next.", "incomplete"),
    ("I did not find any bugs, but I was unable to read src/main.ts.", "incomplete"),
    ("The change rewrites average().", "unrecognized"),
])
def test_clean_verdict_classifier(text, verdict):
    assert classify_clean_verdict(text) == verdict


# 2. Claude result validation and report failures ------------------------------------------

@pytest.mark.parametrize("mode", ["missing_fields", "string_bool", "object_summary", "bad_limits", "not_object"])
def test_claude_invalid_result_fails_and_stays_inspectable(target, tmp_path, fake_engines, mode):
    fake_engines(mode)
    run_dir, result = review(target, tmp_path, "claude")
    assert result["status"] == "failed", result["status_reasons"]
    assert "invalid review result" in result["status_reasons"][0]
    assert "invalid_structured_output" in result["diagnostics"]["engine_meta"]
    assert (run_dir / "report.md").exists()


def test_claude_invalid_result_keeps_findings_as_rejected(target, tmp_path, fake_engines):
    fake_engines("findings_bad_summary")
    _, result = review(target, tmp_path, "claude")
    assert result["status"] == "failed"
    assert result["findings"] == []
    [rejected] = result["diagnostics"]["rejected_findings"]
    assert rejected["raw"]["title"] == "Empty list crashes average()"


def test_validate_review_accepts_schema_shape():
    assert validate_review({"findings": [], "summary": "ok", "coverage_limitations": ["x"],
                            "review_complete": True}) == []
    assert "review_complete is str, expected bool" in validate_review(
        {"findings": [], "summary": "s", "coverage_limitations": [], "review_complete": "false"})


def test_report_failure_never_leaves_a_completed_result(target, tmp_path, fake_engines, monkeypatch):
    fake_engines("findings")

    def broken(result):
        raise AttributeError("renderer exploded")
    monkeypatch.setattr(runner_mod, "render_report", broken)
    run_dir, result = review(target, tmp_path, "claude")
    assert result["status"] == "failed"
    assert "report generation failed" in result["status_reasons"][0]
    assert "renderer exploded" in result["diagnostics"]["report_error"]
    report = (run_dir / "report.md").read_text()
    assert "could not be rendered" in report and "not a clean review" in report
    assert len(result["findings"]) == 1  # findings are kept for inspection, not discarded


# 3. Timeout and cancellation during stdin delivery ----------------------------------------

def sleeper(seconds: float) -> list[str]:
    """A child that never reads stdin."""
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def test_timeout_while_child_never_reads_stdin(tmp_path):
    started = time.monotonic()
    proc = run_process(sleeper(30), cwd=tmp_path, stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
                       timeout_s=0.5, stdin_text="x" * (1024 * 1024))
    assert time.monotonic() - started < BOUND_S
    assert proc.timed_out is True
    assert proc.exit_code != 0
    assert proc.extra["stdin"]["complete"] is False


def test_cancel_during_blocked_stdin_write(tmp_path):
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    proc = run_process(sleeper(30), cwd=tmp_path, stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
                       timeout_s=60, stdin_text="x" * (1024 * 1024), cancel_event=cancel)
    assert time.monotonic() - started < BOUND_S
    assert proc.cancelled is True and proc.timed_out is False
    assert proc.extra["stdin"]["complete"] is False


def test_preset_cancellation_does_not_launch(tmp_path):
    cancel = threading.Event()
    cancel.set()
    marker = tmp_path / "launched"
    proc = run_process([sys.executable, "-c", f"open({str(marker)!r}, 'w')"], cwd=tmp_path,
                       stdout_path=tmp_path / "o", stderr_path=tmp_path / "e", timeout_s=10,
                       stdin_text="x" * (1024 * 1024), cancel_event=cancel)
    assert proc.cancelled is True and proc.extra["launched"] is False
    assert not marker.exists()


def test_large_stdin_is_delivered_to_a_reading_child(tmp_path):
    data = "abc" * 400_000
    proc = run_process([sys.executable, "-c", "import sys; sys.stdout.write(str(len(sys.stdin.read())))"],
                       cwd=tmp_path, stdout_path=tmp_path / "o", stderr_path=tmp_path / "e",
                       timeout_s=30, stdin_text=data)
    assert proc.exit_code == 0 and proc.stdout() == str(len(data))
    assert proc.extra["stdin"] == {"bytes": len(data), "written": len(data), "complete": True, "error": None}


def test_cancelled_before_start_skips_snapshot_and_engine(target, tmp_path, fake_engines):
    fake_engines("findings")
    cancel = threading.Event()
    cancel.set()
    run_dir, result = review(target, tmp_path, "claude", cancel_event=cancel)
    assert result["status"] == "cancelled"
    assert result["process"]["cancelled"] is True
    assert not (run_dir / "snapshot").exists()
    assert result["integrity"]["source_unchanged"] is None


def test_claude_timeout_with_large_rules_prompt(target, tmp_path, fake_engines):
    """End to end: a large prompt to an engine that hangs before reading stdin still times out."""
    fake_engines("hang_before_read")
    from openwatch.engines.base import Rules
    rules = Rules(name="big", text="Check locks.\n" * 100_000, sha256="0" * 64)
    started = time.monotonic()
    _, result = review(target, tmp_path, "claude", timeout_s=1, rules=rules)
    assert time.monotonic() - started < BOUND_S + 10
    assert result["status"] == "failed" and result["process"]["timed_out"] is True


# 4. Usage labels ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,availability", [
    ({}, "unavailable"),
    (None, "unavailable"),
    ({"input_tokens": True, "tier": "standard"}, "unavailable"),
    ({"input_tokens": 0, "output_tokens": 0}, "unavailable"),
    ({"input_tokens": 12, "output_tokens": 0, "flag": False}, "measured"),
])
def test_usage_from_counters(raw, availability):
    usage = usage_from_counters(raw, "test")
    assert usage["availability"] == availability
    if availability == "measured":
        assert "flag" not in usage and usage["input_tokens"] == 12


@pytest.mark.parametrize("mode", ["empty_usage", "bool_usage"])
def test_claude_unusable_usage_is_unavailable(target, tmp_path, fake_engines, mode):
    fake_engines(mode)
    _, result = review(target, tmp_path, "claude")
    assert result["status"] == "completed"
    assert result["usage"]["availability"] == "unavailable"
    if mode == "bool_usage":
        assert result["cost"]["reported_api_equivalent_usd"] is None
    assert result["cost"]["actual_usd"] is None


def test_claude_real_usage_and_estimate_keep_labels(target, tmp_path, fake_engines):
    fake_engines("findings")
    _, result = review(target, tmp_path, "claude")
    assert result["usage"]["availability"] == "measured"
    assert result["cost"] == {"availability": "unavailable", "actual_usd": None,
                              "note": result["cost"]["note"], "reported_api_equivalent_usd": 0.0421}


# 5. Integrity verification -----------------------------------------------------------------

def test_failed_integrity_check_reports_unknown(target, tmp_path, fake_engines):
    fake_engines("break_git")
    run_dir, result = review(target, tmp_path, "claude")
    integrity = result["integrity"]
    assert integrity["source_unchanged"] is None
    assert integrity["verified"] is False and integrity["verification_error"]
    assert result["status"] == "partial"
    assert any("could not be verified" in r for r in result["status_reasons"])
    assert "unknown, not verified" in (run_dir / "report.md").read_text()


def test_verified_change_still_detected(target, tmp_path, fake_engines):
    fake_engines("modify")
    _, result = review(target, tmp_path, "codex")
    assert result["integrity"]["verified"] is True
    assert result["integrity"]["source_unchanged"] is False
    assert result["status"] == "partial"


def test_verified_unchanged(target, tmp_path, fake_engines):
    fake_engines("clean")
    _, result = review(target, tmp_path, "claude")
    assert result["integrity"] == {"source_unchanged": True, "verified": True, "problems": [],
                                   "verification_error": None}
