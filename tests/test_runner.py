import json
import threading
import time

import pytest

from pr_reviewer.compare import render_comparison
from pr_reviewer.engines import get_engine
from pr_reviewer.runner import run_review


def review(target, tmp_path, engine, **kw):
    run_dir = run_review(target, get_engine(engine), tmp_path / "runs", **kw)
    return run_dir, json.loads((run_dir / "result.json").read_text())


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_completed_review_with_findings(target, tmp_path, fake_engines, engine):
    fake_engines("findings")
    run_dir, result = review(target, tmp_path, engine)
    assert result["status"] == "completed", result["status_reasons"]
    assert len(result["findings"]) >= 1
    first = result["findings"][0]
    assert first["location"]["file"] == "a.py"
    assert result["revisions"] == {"base": target.base_sha, "head": target.head_sha,
                                   "merge_base": target.base_sha, "source": "explicit"}
    assert result["integrity"]["source_unchanged"] is True
    assert result["usage"]["availability"] == "measured"
    assert result["cost"]["availability"] == "unavailable" and result["cost"]["actual_usd"] is None
    assert (run_dir / "report.md").exists()
    assert (run_dir / "raw" / "stdout.txt").exists()
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert manifest["attempt_id"] == result["attempt_id"]
    assert manifest["engine"]["cli_version"]
    assert manifest["snapshot"]["snapshot_id"] == result["snapshot_id"]


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_clean_review_is_completed_with_zero_findings(target, tmp_path, fake_engines, engine):
    fake_engines("clean")
    _, result = review(target, tmp_path, engine)
    assert result["status"] == "completed"
    assert result["findings"] == []


@pytest.mark.parametrize("engine,mode", [
    ("codex", "exit1"), ("codex", "auth"), ("codex", "garbage"), ("codex", "empty"),
    ("codex", "no_response"), ("codex", "logged_out"),
    ("claude", "garbage"), ("claude", "is_error"), ("claude", "wrong_shape"),
])
def test_failures_are_never_clean_reviews(target, tmp_path, fake_engines, engine, mode):
    fake_engines(mode)
    run_dir, result = review(target, tmp_path, engine)
    assert result["status"] == "failed", (mode, result["status_reasons"])
    assert result["status_reasons"]
    assert result["findings"] == []
    assert "FAILED" in (run_dir / "report.md").read_text()


def test_auth_failure_is_named(target, tmp_path, fake_engines):
    fake_engines("auth")
    _, result = review(target, tmp_path, "codex")
    assert any("authentication" in r for r in result["status_reasons"])


def test_timeout_fails_and_stops_process(target, tmp_path, fake_engines):
    fake_engines("hang")
    started = time.monotonic()
    _, result = review(target, tmp_path, "claude", timeout_s=1)
    assert time.monotonic() - started < 30
    assert result["status"] == "failed"
    assert result["process"]["timed_out"] is True
    assert "timed out" in result["status_reasons"][0]


def test_cancellation(target, tmp_path, fake_engines):
    fake_engines("hang")
    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    _, result = review(target, tmp_path, "codex", cancel_event=cancel, timeout_s=60)
    assert result["status"] == "cancelled"
    assert result["process"]["cancelled"] is True


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_source_modification_is_detected(target, tmp_path, fake_engines, engine):
    fake_engines("modify")
    _, result = review(target, tmp_path, engine)
    assert result["status"] == "partial"
    assert result["integrity"]["source_unchanged"] is False
    assert any("source integrity" in r for r in result["status_reasons"])


def test_all_zero_usage_is_not_reported_as_measured(target, tmp_path, fake_engines):
    fake_engines("zero_usage")
    _, result = review(target, tmp_path, "codex")
    assert result["status"] == "completed"
    assert result["usage"]["availability"] == "unavailable"
    assert "zero" in result["usage"]["note"]


def test_partial_when_findings_cannot_be_parsed(target, tmp_path, fake_engines):
    fake_engines("unparsed")
    _, result = review(target, tmp_path, "codex")
    assert result["status"] == "partial"
    assert len(result["findings"]) == 2
    assert result["diagnostics"]["engine_meta"]["unparsed_lines"]


def test_partial_when_engine_says_incomplete(target, tmp_path, fake_engines):
    fake_engines("incomplete")
    _, result = review(target, tmp_path, "claude")
    assert result["status"] == "partial"


def test_rejected_findings_are_kept(target, tmp_path, fake_engines):
    fake_engines("sparse")
    _, result = review(target, tmp_path, "claude")
    assert result["status"] == "partial"
    assert len(result["findings"]) == 1
    assert result["findings"][0]["trigger"] is None
    assert len(result["diagnostics"]["rejected_findings"]) == 2


def test_codex_structured_output_preferred(target, tmp_path, fake_engines):
    fake_engines("structured")
    _, result = review(target, tmp_path, "codex")
    assert result["status"] == "completed"
    assert [f["severity"]["label"] for f in result["findings"]] == ["P0"]
    assert result["diagnostics"]["finding_format"] == "codex-structured"


def test_claude_text_fallback_is_flagged(target, tmp_path, fake_engines):
    fake_engines("text_only")
    _, result = review(target, tmp_path, "claude")
    assert result["status"] == "partial"
    assert len(result["findings"]) == 1


def test_claude_prompt_names_exact_change_range(target, tmp_path, fake_engines, monkeypatch):
    fake_engines("clean")
    out = tmp_path / "prompt.txt"
    monkeypatch.setenv("FAKE_PROMPT_OUT", str(out))
    review(target, tmp_path, "claude")
    prompt = out.read_text()
    assert f"git diff {target.base_sha}..{target.head_sha}" in prompt
    assert "<pr_description>\nRemoves a redundant branch.\n</pr_description>" in prompt


def test_repeated_attempts_are_kept_separately(target, tmp_path, fake_engines):
    fake_engines("findings")
    dir_a, a = review(target, tmp_path, "codex")
    dir_b, b = review(target, tmp_path, "codex")
    assert dir_a != dir_b and dir_a.exists() and dir_b.exists()
    assert a["attempt_id"] != b["attempt_id"]
    assert a["snapshot_id"] == b["snapshot_id"]


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_relative_runs_dir(target, tmp_path, fake_engines, monkeypatch, engine):
    fake_engines("findings")
    monkeypatch.chdir(tmp_path)
    run_dir = run_review(target, get_engine(engine), __import__("pathlib").Path("runs"))
    result = json.loads((run_dir / "result.json").read_text())
    assert run_dir.is_absolute()
    assert result["status"] == "completed", result["status_reasons"]


def test_setup_failure_is_reported(target, tmp_path, fake_engines):
    fake_engines("findings")
    target.head_sha = "0" * 40
    run_dir, result = review(target, tmp_path, "codex")
    assert result["status"] == "failed"
    assert result["diagnostics"]["traceback"]
    assert (run_dir / "report.md").exists()


def test_comparison_of_two_engines(target, tmp_path, fake_engines):
    fake_engines("findings")
    _, codex = review(target, tmp_path, "codex")
    _, claude = review(target, tmp_path, "claude")
    text = render_comparison([codex, claude])
    assert "All runs reviewed the same change range" in text
    assert "possible overlap: claude-1" in text
    assert "codex-2" in text


def test_comparison_flags_different_inputs(target, tmp_path, fake_engines, repo):
    fake_engines("clean")
    _, first = review(target, tmp_path, "codex")
    target.head_sha = repo.later_head
    _, second = review(target, tmp_path, "claude")
    assert "did not review the same input" in render_comparison([first, second])
