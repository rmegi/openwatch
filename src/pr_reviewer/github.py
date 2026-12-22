"""PR loader: resolve a GitHub PR URL to its identity and revisions using the gh CLI."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from .procs import run_simple

PR_URL_RE = re.compile(r"^https?://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)(?:[/?#].*)?$")
PR_FIELDS = "number,url,title,body,state,baseRefName,baseRefOid,headRefName,headRefOid"


def gh_bin() -> str:
    return os.environ.get("PR_REVIEWER_GH_BIN", "gh")


def parse_pr_url(url: str) -> tuple[str, str, int]:
    match = PR_URL_RE.match(url.strip())
    if not match:
        raise ValueError(f"not a GitHub pull request URL: {url!r} "
                         "(expected https://github.com/<owner>/<repo>/pull/<number>)")
    owner, repo, number = match.groups()
    return owner, repo.removesuffix(".git"), int(number)


@dataclass
class PullRequest:
    owner: str
    repo: str
    number: int
    url: str
    title: str
    body: str
    state: str
    base_ref_name: str
    base_sha: str
    head_ref_name: str
    head_sha: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


def load_pr(url: str) -> PullRequest:
    owner, repo, number = parse_pr_url(url)
    raw = run_simple([gh_bin(), "pr", "view", str(number), "-R", f"{owner}/{repo}", "--json", PR_FIELDS],
                     timeout_s=60)
    data = json.loads(raw)
    return PullRequest(
        owner=owner, repo=repo, number=number, url=data["url"], title=data.get("title") or "",
        body=data.get("body") or "", state=data.get("state") or "",
        base_ref_name=data["baseRefName"], base_sha=data["baseRefOid"],
        head_ref_name=data["headRefName"], head_sha=data["headRefOid"],
    )


def git_auth_args() -> list[str]:
    """Git -c options that make HTTPS fetches use gh's stored GitHub credentials."""
    return ["-c", "credential.helper=", "-c", f"credential.helper=!{gh_bin()} auth git-credential"]
