"""End-to-end CLI tests with stand-in gh, codex and claude, and a local git 'remote'."""

import json
import subprocess
import sys

import pytest
from conftest import FAKES

from openwatch.cli import main

PR_URL = "https://github.com/acme/widgets/pull/7"
API = "repos/acme/widgets/pulls/7"


@pytest.fixture
def github(repo, tmp_path, monkeypatch, fake_engines):
    gh = tmp_path / "bin-gh"
    gh.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKES / 'fake_gh.py'}' \"$@\"\n")
    gh.chmod(0o755)
    data = {
        "pr": {"number": 7, "url": PR_URL, "title": "Simplify average", "body": "Fixed later in r2!",
               "state": "MERGED", "baseRefName": "main", "baseRefOid": repo.later_main,
               "headRefName": "feature", "headRefOid": repo.later_head},
        "api": {
            f"{API}/reviews": [
                {"id": 11, "user": {"login": "copilot-pull-request-reviewer[bot]"}, "commit_id": repo.head,
                 "submitted_at": "2026-01-01T10:00:00Z", "body": "Copilot summary", "html_url": "u11"},
                {"id": 12, "user": {"login": "alice"}, "commit_id": repo.head,
                 "submitted_at": "2026-01-01T11:00:00Z", "body": "LGTM"},
                {"id": 13, "user": {"login": "copilot-pull-request-reviewer[bot]"}, "commit_id": repo.later_head,
                 "submitted_at": "2026-01-02T10:00:00Z", "body": "Second pass", "html_url": "u13"},
            ],
            f"{API}/comments": [
                {"id": 101, "pull_request_review_id": 11, "user": {"login": "Copilot"}, "path": "a.py",
                 "original_line": 3, "body": "average([]) now raises ZeroDivisionError", "html_url": "c101"},
                {"id": 102, "pull_request_review_id": 12, "user": {"login": "alice"}, "path": "a.py",
                 "line": 1, "body": "nit"},
            ],
            f"{API}/commits": [{"sha": repo.head}, {"sha": repo.later_head}],
        },
        "readable_repos": ["acme/widgets"],
    }
    data_file = tmp_path / "gh.json"
    data_file.write_text(json.dumps(data))
    monkeypatch.setenv("OPENWATCH_GH_BIN", str(gh))
    monkeypatch.setenv("FAKE_GH_DATA", str(data_file))
    monkeypatch.setenv("OPENWATCH_GIT_URL_TEMPLATE", str(repo.path))
    monkeypatch.setenv("OPENWATCH_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("OPENWATCH_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.chdir(tmp_path)
    return data


def test_case_builder_pins_copilot_revision_and_separates_evaluator_data(repo, tmp_path, github):
    assert main(["case", "--pr", PR_URL]) == 0
    r1, r2 = tmp_path / "cases" / "acme-widgets-7-r1", tmp_path / "cases" / "acme-widgets-7-r2"
    case = json.loads((r1 / "case.json").read_text())
    assert case["head"] == repo.head
    assert case["base"] == repo.base, "base must be the fork point, not the later main tip"
    assert case["description"] is None
    assert "ZeroDivisionError" not in (r1 / "case.json").read_text()

    evaluator = json.loads((r1 / "evaluator.json").read_text())
    assert [c["id"] for c in evaluator["copilot_comments"]] == [101]
    assert evaluator["copilot_comments"][0]["line"] == 3
    assert evaluator["later_pr_commits"] == [repo.later_head]
    assert json.loads((r2 / "case.json").read_text())["head"] == repo.later_head


def test_case_builder_requires_copilot_review(github, tmp_path, capsys):
    github["api"][f"{API}/reviews"] = [r for r in github["api"][f"{API}/reviews"] if r["id"] == 12]
    (tmp_path / "gh.json").write_text(json.dumps(github))
    assert main(["case", "--pr", PR_URL]) == 1
    assert "no Copilot reviews" in capsys.readouterr().err


def test_run_case_with_both_engines(repo, tmp_path, github, fake_engines, monkeypatch):
    fake_engines("findings")
    prompt_out = tmp_path / "prompt.txt"
    monkeypatch.setenv("FAKE_PROMPT_OUT", str(prompt_out))
    main(["case", "--pr", PR_URL])
    code = main(["run", "--case", "cases/acme-widgets-7-r1/case.json",
                 "--engine", "codex", "--engine", "claude", "--jobs", "2"])
    assert code == 0
    results = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*/result.json")]
    assert len(results) == 2
    for r in results:
        assert r["status"] == "completed"
        assert r["case_id"] == "acme-widgets-7-r1"
        assert r["revisions"]["head"] == repo.head and r["revisions"]["source"] == "case"
        snapshot = tmp_path / "runs" / r["run_id"] / "snapshot"
        later = subprocess.run(["git", "cat-file", "-e", repo.later_head], cwd=snapshot)
        assert later.returncode != 0, "a later PR commit leaked into the snapshot"
    prompt = prompt_out.read_text()
    assert "No PR description is provided" in prompt and "Fixed later" not in prompt
    assert list((tmp_path / "runs" / "comparisons").glob("compare-*.md"))


def test_rules_reach_claude_and_are_versioned(tmp_path, github, fake_engines, monkeypatch):
    fake_engines("clean")
    prompt_out = tmp_path / "prompt.txt"
    monkeypatch.setenv("FAKE_PROMPT_OUT", str(prompt_out))
    rules = tmp_path / "house-rules.md"
    rules.write_text("Check every lock release on the shutdown path.\n")
    assert main(["run", "--pr", PR_URL, "--engine", "claude", "--rules", str(rules)]) == 0
    assert "Check every lock release on the shutdown path." in prompt_out.read_text()
    [manifest] = [json.loads(p.read_text()) for p in (tmp_path / "runs").glob("*/manifest.json")]
    assert manifest["engine"]["rules_version"].startswith("house-rules@")
    assert manifest["engine"]["pr_description"] == "included"


def test_failed_run_exit_code(github, fake_engines):
    fake_engines("garbage")
    assert main(["run", "--pr", PR_URL, "--engine", "claude"]) == 1


def test_doctor_ready(github, capsys):
    assert main(["doctor", "--repo", "acme/widgets"]) == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out and "Ready" in out
    assert "someone@example.com" not in out


def test_doctor_reports_problems(github, fake_engines, capsys):
    fake_engines("logged_out")
    assert main(["doctor", "--repo", "acme/secret"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  access acme/secret" in out
    assert out.count("FAIL") >= 3  # repo access, codex login, claude login


def test_list_runs(github, fake_engines, capsys):
    fake_engines("clean")
    main(["run", "--pr", PR_URL, "--engine", "codex"])
    capsys.readouterr()
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "codex" in out and "completed" in out and "acme/widgets#7" in out
