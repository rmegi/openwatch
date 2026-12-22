"""pr-reviewer command line."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

from .compare import render_comparison
from .engines import ENGINES, get_engine
from .github import load_pr
from .runner import ReviewTarget, load_result, run_review
from .snapshot import ensure_github_cache

EXIT_FOR_STATUS = {"completed": 0, "partial": 2, "failed": 1, "cancelled": 130}
STATUS_ORDER = ["completed", "partial", "failed", "cancelled"]  # worst last


def build_target(args) -> ReviewTarget:
    case = json.loads(Path(args.case).read_text()) if args.case else {}
    pr_url = args.pr or case.get("pr")
    if not pr_url:
        raise SystemExit("error: give --pr <url> or --case <file> with a \"pr\" field")
    base = args.base or case.get("base")
    head = args.head or case.get("head")
    pr = load_pr(pr_url)
    base_sha, head_sha = base or pr.base_sha, head or pr.head_sha
    print(f"Loaded {pr.full_name}#{pr.number}: {pr.title}", file=sys.stderr)
    print("Preparing repository cache…", file=sys.stderr)
    cache = ensure_github_cache(pr.owner, pr.repo, [base_sha, head_sha], pr.number,
                                Path(args.cache_dir) if args.cache_dir else None)
    return ReviewTarget(
        repository=pr.full_name, pr_number=pr.number, pr_url=pr.url, title=pr.title, body=pr.body,
        base_sha=base_sha, head_sha=head_sha,
        revision_source="explicit" if (base or head) else "pr-latest",
        git_source=cache, base_ref_name=pr.base_ref_name, head_ref_name=pr.head_ref_name,
        pr_latest_head_sha=pr.head_sha,
    )


def cmd_run(args) -> int:
    runs_dir = Path(args.runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    target = build_target(args)
    engines = list(dict.fromkeys(args.engine))
    settings = {
        "codex": (args.codex_model, args.codex_effort),
        "claude": (args.claude_model, args.claude_effort),
    }
    cancel = threading.Event()
    statuses: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {}
        for name in engines:
            model, effort = settings[name]
            print(f"Starting {name} review (timeout {args.timeout:g}s)…", file=sys.stderr)
            futures[pool.submit(run_review, target, get_engine(name), runs_dir, model=model,
                                effort=effort, timeout_s=args.timeout, cancel_event=cancel)] = name
        pending = set(futures)
        try:
            while pending:
                done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in done:
                    run_dir = fut.result()
                    result = json.loads((run_dir / "result.json").read_text())
                    statuses.append(result["status"])
                    print(f"{futures[fut]}: {result['status'].upper()}, {len(result['findings'])} finding(s). "
                          f"Report: {run_dir / 'report.md'}")
        except KeyboardInterrupt:
            print("\nCancelling: stopping running engines…", file=sys.stderr)
            cancel.set()
            for fut in pending:
                run_dir = fut.result()
                statuses.append(json.loads((run_dir / "result.json").read_text())["status"])
                print(f"{futures[fut]}: {statuses[-1].upper()}. Report: {run_dir / 'report.md'}")
    worst = max(statuses, key=STATUS_ORDER.index, default="failed")
    return EXIT_FOR_STATUS[worst]


def cmd_compare(args) -> int:
    runs_dir = Path(args.runs_dir)
    results = [load_result(runs_dir, r) for r in args.runs]
    text = render_comparison(results)
    out_dir = runs_dir / "comparisons"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"compare-{stamp}.md"
    path.write_text(text)
    print(text)
    print(f"\nSaved: {path}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pr-reviewer", description=__doc__)
    parser.add_argument("--runs-dir", default="runs", help="where run results are stored (default: ./runs)")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="review one PR revision with one or more engines")
    run.add_argument("--pr", help="GitHub PR URL")
    run.add_argument("--case", help="JSON file with pr, and optionally base and head (historical review)")
    run.add_argument("--engine", action="append", choices=sorted(ENGINES), required=True,
                     help="engine to run; repeat to run several on the same revision")
    run.add_argument("--base", help="explicit base commit (default: PR base at load time)")
    run.add_argument("--head", help="explicit head commit (default: PR latest head)")
    run.add_argument("--timeout", type=float, default=1800, help="per-engine timeout in seconds")
    run.add_argument("--jobs", type=int, default=1, help="engines to run at the same time")
    run.add_argument("--codex-model")
    run.add_argument("--codex-effort", help="Codex reasoning effort, e.g. medium or high")
    run.add_argument("--claude-model")
    run.add_argument("--claude-effort", help="Claude effort level, if the installed CLI supports it")
    run.add_argument("--cache-dir", help="repository cache (default: ~/.cache/pr-reviewer/repos)")
    run.set_defaults(func=cmd_run)

    cmp_ = sub.add_parser("compare", help="compare stored runs without rerunning engines")
    cmp_.add_argument("--runs", nargs="+", required=True, help="run IDs or run directories")
    cmp_.set_defaults(func=cmd_compare)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
