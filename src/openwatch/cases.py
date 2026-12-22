"""Historical cases built from Copilot reviews.

For each Copilot review of a PR this writes two separate files:

- `case.json`: what a reviewer may see. The PR, the commit Copilot reviewed (head) and the
  fork point from the base branch (base). The PR description is left out by default because
  it may have been edited after the review.
- `evaluator.json`: what only the evaluator may see. Copilot's comments, later PR commits and
  empty slots for human judgment. It is never passed to an engine.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .github import PullRequest, gh_bin, load_pr
from .procs import run_simple
from .snapshot import git

COPILOT_LOGIN_RE = re.compile(r"copilot", re.IGNORECASE)
VERDICTS = ["confirmed_worth_fixing", "incorrect_or_unreachable", "pre_existing",
            "intentional_change", "needs_domain_context"]


def gh_api(path: str) -> list:
    """GET a paginated GitHub REST list via gh."""
    raw = run_simple([gh_bin(), "api", "--paginate", "--slurp", path], timeout_s=120)
    pages = json.loads(raw)
    return [item for page in pages for item in (page if isinstance(page, list) else [page])]


def is_copilot(user: dict | None) -> bool:
    return bool(user) and bool(COPILOT_LOGIN_RE.search(user.get("login") or ""))


def build_cases(pr_url: str, out_dir: Path, resolve_source: Callable[[PullRequest, list[str]], Path],
                include_description: bool = False) -> list[Path]:
    pr = load_pr(pr_url)
    base_path = f"repos/{pr.owner}/{pr.repo}/pulls/{pr.number}"
    reviews = [r for r in gh_api(f"{base_path}/reviews") if is_copilot(r.get("user"))]
    if not reviews:
        raise RuntimeError(f"{pr.full_name}#{pr.number} has no Copilot reviews")
    comments = [c for c in gh_api(f"{base_path}/comments") if is_copilot(c.get("user"))]
    pr_commits = [c["sha"] for c in gh_api(f"{base_path}/commits")]

    reviews.sort(key=lambda r: r.get("submitted_at") or "")
    source = resolve_source(pr, [pr.base_sha] + [r["commit_id"] for r in reviews])
    written = []
    for index, review in enumerate(reviews, start=1):
        head = review["commit_id"]
        fork_point = git("merge-base", pr.base_sha, head, cwd=source)
        case_id = f"{pr.owner}-{pr.repo}-{pr.number}-r{index}"
        case_dir = out_dir / case_id
        case_dir.mkdir(parents=True, exist_ok=True)
        review_comments = [c for c in comments if c.get("pull_request_review_id") == review["id"]]
        later = pr_commits[pr_commits.index(head) + 1:] if head in pr_commits else []

        case = {
            "id": case_id,
            "pr": pr.url,
            "base": fork_point,
            "head": head,
            "title": pr.title,
            "description": pr.body if include_description else None,
            "notes": ("base is the fork point of the reviewed commit from the base branch, so base-branch "
                      "work after the review is excluded. description is null so a later edit cannot "
                      "reveal the outcome; set it to text known at review time if needed."),
        }
        evaluator = {
            "case_id": case_id,
            "warning": "Evaluator-only. Never give this file to a reviewing engine.",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pr": {"url": pr.url, "state": pr.state, "head_ref_name": pr.head_ref_name},
            "copilot_review": {"id": review["id"], "commit_id": head, "submitted_at": review.get("submitted_at"),
                               "body": review.get("body"), "url": review.get("html_url")},
            "copilot_comments": [{
                "id": c["id"], "path": c.get("path"),
                "line": c.get("original_line") or c.get("line"),
                "start_line": c.get("original_start_line") or c.get("start_line"),
                "body": c.get("body"), "url": c.get("html_url"),
                "human_judgment": {"verdict": None, "allowed": VERDICTS, "notes": None},
            } for c in review_comments],
            "later_pr_commits": later,
            "known_defect": None,
        }
        (case_dir / "case.json").write_text(json.dumps(case, indent=2) + "\n")
        (case_dir / "evaluator.json").write_text(json.dumps(evaluator, indent=2) + "\n")
        written.append(case_dir)
    return written
