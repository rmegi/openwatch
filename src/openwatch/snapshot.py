"""Snapshot preparer: an isolated checkout holding exactly the reviewed change range.

The snapshot is a fresh repository that contains only the history reachable
from the chosen base and head commits. It has no remote, no other branches and
no later commits, so an engine cannot see fixes or discussion made after the
reviewed revision through git alone.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .github import git_auth_args
from .procs import CommandError, run_simple

BASE_BRANCH = "review-base"
HEAD_BRANCH = "review-head"


def git(*args: str, cwd: str | Path | None = None, timeout_s: float = 600) -> str:
    return run_simple(["git", *args], cwd=cwd, timeout_s=timeout_s).strip()


def default_cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "openwatch" / "repos"


def _has_commit(repo: Path, sha: str) -> bool:
    try:
        git("cat-file", "-e", f"{sha}^{{commit}}", cwd=repo)
        return True
    except CommandError:
        return False


def ensure_github_cache(owner: str, repo: str, shas: list[str], pr_number: int | None,
                        cache_root: Path | None = None) -> Path:
    """Keep a bare mirror of the GitHub repository that contains the requested commits."""
    cache = (cache_root or default_cache_root()) / owner / f"{repo}.git"
    # Overridable so tests (or a GitHub Enterprise host) can point at another git server.
    url = os.environ.get("OPENWATCH_GIT_URL_TEMPLATE", "https://github.com/{owner}/{repo}.git").format(
        owner=owner, repo=repo)
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        run_simple(["git", *git_auth_args(), "clone", "--bare", "--quiet", url, str(cache)], timeout_s=1800)
    missing = [s for s in shas if not _has_commit(cache, s)]
    if missing:
        refspecs = ["+refs/heads/*:refs/heads/*"]
        if pr_number is not None:
            refspecs.append(f"+refs/pull/{pr_number}/head:refs/pull/{pr_number}/head")
        run_simple(["git", *git_auth_args(), "fetch", "--quiet", url, *refspecs], cwd=cache, timeout_s=1800)
    missing = [s for s in shas if not _has_commit(cache, s)]
    if missing:
        # GitHub also serves individual commits by id (e.g. old force-pushed PR heads).
        run_simple(["git", *git_auth_args(), "fetch", "--quiet", url, *missing], cwd=cache, timeout_s=1800)
    still_missing = [s for s in shas if not _has_commit(cache, s)]
    if still_missing:
        raise RuntimeError(f"commits not available from {owner}/{repo}: {', '.join(still_missing)}")
    return cache


@dataclass
class Snapshot:
    path: Path
    base_sha: str
    head_sha: str
    merge_base_sha: str
    head_tree: str
    snapshot_id: str
    changed_files: list[str]
    base_branch: str = BASE_BRANCH
    head_branch: str = HEAD_BRANCH

    def to_dict(self) -> dict:
        data = asdict(self)
        data["path"] = str(self.path)
        return data


def resolve_commit(source: Path, rev: str) -> str:
    return git("rev-parse", "--verify", f"{rev}^{{commit}}", cwd=source)


def prepare_snapshot(source: Path, base: str, head: str, dest: Path) -> Snapshot:
    """Create an isolated checkout of `head` with `base` available as a local branch.

    `source` is any local repository (the bare cache, or a working repo in tests)
    that already contains both commits.
    """
    base_sha = resolve_commit(source, base)
    head_sha = resolve_commit(source, head)
    dest.mkdir(parents=True, exist_ok=False)
    git("init", "--quiet", "-b", HEAD_BRANCH, cwd=dest)
    git("config", "core.fsmonitor", "false", cwd=dest)
    # Fetch only the two commits (and their ancestry); no remote is recorded.
    git("-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "--quiet", "--no-tags",
        str(source.resolve()), base_sha, head_sha, cwd=dest)
    git("branch", BASE_BRANCH, base_sha, cwd=dest)
    git("reset", "--quiet", "--hard", head_sha, cwd=dest)
    try:
        merge_base = git("merge-base", base_sha, head_sha, cwd=dest)
    except CommandError as exc:
        raise RuntimeError(f"base {base_sha} and head {head_sha} share no history") from exc
    head_tree = git("rev-parse", f"{head_sha}^{{tree}}", cwd=dest)
    changed = [f for f in git("diff", "--name-only", merge_base, head_sha, cwd=dest).splitlines() if f]
    ident = hashlib.sha256(f"{base_sha}:{head_sha}:{merge_base}:{head_tree}".encode()).hexdigest()[:16]
    return Snapshot(dest, base_sha, head_sha, merge_base, head_tree, f"snap-{ident}", changed)


def fingerprint(path: Path) -> dict:
    """State used to prove that a review left the reviewed source unchanged."""
    return {
        "head": git("rev-parse", "HEAD", cwd=path),
        "refs": git("for-each-ref", "--format=%(refname) %(objectname)", cwd=path),
        "status": git("status", "--porcelain=v1", "--untracked-files=all", "--ignored", cwd=path),
    }


def compare_fingerprints(before: dict, after: dict) -> list[str]:
    problems = []
    if before["head"] != after["head"]:
        problems.append(f"HEAD moved from {before['head']} to {after['head']}")
    if before["refs"] != after["refs"]:
        problems.append("branches or refs changed")
    if before["status"] != after["status"]:
        changed = sorted(set(after["status"].splitlines()) - set(before["status"].splitlines()))
        problems.append("working tree changed: " + "; ".join(changed[:20]))
    return problems
