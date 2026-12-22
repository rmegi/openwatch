"""`openwatch doctor`: check that a machine can run reviews before spending any model usage."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .engines import get_engine
from .github import gh_bin

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

# Options each adapter depends on; a CLI upgrade that drops one should fail here, not mid-review.
CODEX_REVIEW_FLAGS = ["--base", "--json", "--ephemeral", "--output-last-message"]
CODEX_EXEC_FLAGS = ["--sandbox"]
CLAUDE_FLAGS = ["--json-schema", "--permission-mode", "--allowedTools", "--tools",
                "--strict-mcp-config", "--no-session-persistence"]
MIN_FREE_GB = 2


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _run(argv: list[str], timeout: float = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _flags_check(name: str, argv: list[str], flags: list[str]) -> Check:
    proc = _run(argv)
    if proc is None:
        return Check(name, FAIL, f"could not run {' '.join(argv)}")
    text = proc.stdout + proc.stderr
    missing = [f for f in flags if f not in text]
    if missing:
        return Check(name, FAIL, f"installed version lacks {', '.join(missing)}")
    return Check(name, PASS, "required options present")


def check_tools() -> list[Check]:
    checks = []
    py = sys.version_info
    checks.append(Check("python", PASS if py >= (3, 11) else FAIL, sys.version.split()[0]))
    git = _run(["git", "--version"])
    checks.append(Check("git", PASS if git and git.returncode == 0 else FAIL,
                        git.stdout.strip() if git else "not found"))
    return checks


def check_github(repo: str | None) -> list[Check]:
    gh = gh_bin()
    version = _run([gh, "--version"])
    if version is None or version.returncode != 0:
        return [Check("gh", FAIL, "GitHub CLI not found; install it and run `gh auth login`")]
    checks = [Check("gh", PASS, version.stdout.splitlines()[0])]
    auth = _run([gh, "auth", "status"])
    if auth is None or auth.returncode != 0:
        checks.append(Check("gh auth", FAIL, "not logged in; run `gh auth login`"))
        return checks
    checks.append(Check("gh auth", PASS, "logged in"))
    if repo:
        view = _run([gh, "repo", "view", repo, "--json", "nameWithOwner"])
        ok = view is not None and view.returncode == 0
        checks.append(Check(f"access {repo}", PASS if ok else FAIL,
                            "readable" if ok else (view.stderr.strip()[:200] if view else "gh failed")))
    return checks


def check_codex() -> list[Check]:
    engine = get_engine("codex")
    version = engine.cli_version()
    if not version:
        return [Check("codex", FAIL, "Codex CLI not found (install: npm install -g @openai/codex)")]
    checks = [Check("codex", PASS, version)]
    problems = engine.preflight()
    checks.append(Check("codex login", FAIL if problems else PASS,
                        problems[0] if problems else "logged in"))
    checks.append(_flags_check("codex review options", [engine.binary(), "exec", "review", "--help"],
                               CODEX_REVIEW_FLAGS))
    checks.append(_flags_check("codex sandbox option", [engine.binary(), "exec", "--help"], CODEX_EXEC_FLAGS))
    return checks


def check_claude() -> list[Check]:
    engine = get_engine("claude")
    version = engine.cli_version()
    if not version:
        return [Check("claude", FAIL, "Claude Code CLI not found")]
    checks = [Check("claude", PASS, version)]
    status = engine.auth_status()
    if status["logged_in"]:
        detail = f"logged in ({status.get('method') or 'unknown method'})"
        if status.get("expires_at"):
            detail += f", login expires {status['expires_at']}"
        checks.append(Check("claude login", PASS, detail))
    else:
        checks.append(Check("claude login", FAIL, status.get("detail") or "not logged in"))
    checks.append(_flags_check("claude options", [engine.binary(), "--help"], CLAUDE_FLAGS))
    return checks


def check_storage(runs_dir: Path, cache_dir: Path) -> list[Check]:
    checks = []
    for label, path in (("runs dir", runs_dir), ("cache dir", cache_dir)):
        try:
            path.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path):
                pass
            free_gb = shutil.disk_usage(path).free / 1e9
            status = PASS if free_gb >= MIN_FREE_GB else WARN
            checks.append(Check(label, status, f"{path.resolve()} writable, {free_gb:.1f} GB free"))
        except OSError as exc:
            checks.append(Check(label, FAIL, f"{path}: {exc}"))
    return checks


def run_doctor(engines: list[str], repo: str | None, runs_dir: Path, cache_dir: Path) -> list[Check]:
    checks = check_tools() + check_github(repo)
    if "codex" in engines:
        checks += check_codex()
    if "claude" in engines:
        checks += check_claude()
    checks += check_storage(runs_dir, cache_dir)
    if os.environ.get("OPENAI_API_KEY") and "codex" in engines:
        checks.append(Check("billing note", WARN, "OPENAI_API_KEY is set; if Codex uses it, reviews are billed per token"))
    if os.environ.get("ANTHROPIC_API_KEY") and "claude" in engines:
        checks.append(Check("billing note", WARN, "ANTHROPIC_API_KEY is set; Claude will bill the API per token"))
    return checks


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    return "\n".join(f"{c.status:4}  {c.name.ljust(width)}  {c.detail}" for c in checks)
