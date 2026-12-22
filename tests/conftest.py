import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from pr_reviewer.runner import ReviewTarget

FAKES = Path(__file__).parent / "fakes"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files: dict, message: str) -> str:
    for name, content in files.items():
        (repo / name).write_text(content)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@dataclass
class RepoShas:
    path: Path
    root: str
    base: str       # main tip when the PR was reviewed
    head: str       # PR head
    later_main: str  # commit made on main after the review (must not leak)
    later_head: str  # later PR commit (must not leak when reviewing `head`)


@pytest.fixture
def repo(tmp_path) -> RepoShas:
    path = tmp_path / "origin"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    root = commit(path, {"a.py": "def average(xs):\n    if not xs:\n        return 0\n    return sum(xs) / len(xs)\n"},
                  "initial")
    base = commit(path, {"README": "hello\n"}, "docs")
    git(path, "checkout", "-q", "-b", "feature")
    head = commit(path, {"a.py": "def average(xs):\n    # simplified\n    return sum(xs) / len(xs)\n",
                         "b.py": "import os\n"}, "simplify average")
    later_head = commit(path, {"a.py": "def average(xs):\n    return sum(xs) / len(xs) if xs else 0\n"},
                        "fix empty list (later)")
    git(path, "checkout", "-q", "main")
    later_main = commit(path, {"README": "hello again\n"}, "later main work")
    return RepoShas(path, root, base, head, later_main, later_head)


@pytest.fixture
def target(repo) -> ReviewTarget:
    return ReviewTarget(repository="acme/widgets", pr_number=7, pr_url="https://github.com/acme/widgets/pull/7",
                        title="Simplify average", body="Removes a redundant branch.",
                        base_sha=repo.base, head_sha=repo.head, revision_source="explicit",
                        git_source=repo.path, pr_latest_head_sha=repo.later_head)


def _wrapper(tmp_path: Path, name: str) -> str:
    script = tmp_path / f"bin-{name}"
    script.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{FAKES / f'fake_{name}.py'}' \"$@\"\n")
    script.chmod(0o755)
    return str(script)


@pytest.fixture
def fake_engines(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_REVIEWER_CODEX_BIN", _wrapper(tmp_path, "codex"))
    monkeypatch.setenv("PR_REVIEWER_CLAUDE_BIN", _wrapper(tmp_path, "claude"))

    def set_mode(mode: str):
        monkeypatch.setenv("FAKE_MODE", mode)
    return set_mode
