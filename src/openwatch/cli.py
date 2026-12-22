"""openwatch: review GitHub PRs with Codex and Claude and compare the results."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

from .cases import build_cases
from .compare import render_comparison
from .doctor import FAIL, render, run_doctor
from .engines import ENGINES, get_engine
from .engines.base import Rules
from .github import load_pr
from .runner import ReviewTarget, load_result, run_review
from .snapshot import default_cache_root, ensure_github_cache

EXIT_FOR_STATUS = {"completed": 0, "partial": 2, "failed": 1, "cancelled": 130}
STATUS_ORDER = ["completed", "partial", "failed", "cancelled"]  # worst last


def cache_root(args) -> Path:
    return Path(args.cache_dir) if args.cache_dir else default_cache_root()


def load_rules(path: str | None) -> Rules | None:
    if not path:
        return None
    text = Path(path).read_text()
    return Rules(name=Path(path).stem, text=text, sha256=hashlib.sha256(text.encode()).hexdigest())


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
    cache = ensure_github_cache(pr.owner, pr.repo, [base_sha, head_sha], pr.number, cache_root(args))
    if case:
        source = "case"
    elif base or head:
        source = "explicit"
    else:
        source = "pr-latest"
    return ReviewTarget(
        repository=pr.full_name, pr_number=pr.number, pr_url=pr.url,
        title=case.get("title", pr.title),
        body=case["description"] if "description" in case else pr.body,
        base_sha=base_sha, head_sha=head_sha, revision_source=source,
        git_source=cache, base_ref_name=pr.base_ref_name, head_ref_name=pr.head_ref_name,
        pr_latest_head_sha=pr.head_sha, case_id=case.get("id"),
    )


def cmd_run(args) -> int:
    runs_dir = Path(args.runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    engines = list(dict.fromkeys(args.engine))
    rules = load_rules(args.rules)
    if rules and "codex" in engines:
        print("Note: --rules applies to Claude only; native Codex review runs without it.", file=sys.stderr)
    target = build_target(args)
    settings = {
        "codex": (args.codex_model, args.codex_effort),
        "claude": (args.claude_model, args.claude_effort),
    }
    cancel = threading.Event()
    run_dirs: list[Path] = []
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {}
        for name in engines:
            model, effort = settings[name]
            print(f"Starting {name} review (timeout {args.timeout:g}s)…", file=sys.stderr)
            futures[pool.submit(run_review, target, get_engine(name), runs_dir, model=model, effort=effort,
                                timeout_s=args.timeout, cancel_event=cancel, rules=rules)] = name
        pending = set(futures)

        def report(fut):
            run_dir = fut.result()
            run_dirs.append(run_dir)
            result = json.loads((run_dir / "result.json").read_text())
            print(f"{futures[fut]}: {result['status'].upper()}, {len(result['findings'])} finding(s). "
                  f"Report: {run_dir / 'report.md'}")

        try:
            while pending:
                done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in done:
                    report(fut)
        except KeyboardInterrupt:
            print("\nCancelling: stopping running engines…", file=sys.stderr)
            cancel.set()
            for fut in pending:
                report(fut)

    results = [json.loads((d / "result.json").read_text()) for d in run_dirs]
    if len(results) > 1:
        path = write_comparison(runs_dir, results)
        print(f"Comparison: {path}")
    worst = max((r["status"] for r in results), key=STATUS_ORDER.index, default="failed")
    return EXIT_FOR_STATUS[worst]


def write_comparison(runs_dir: Path, results: list[dict]) -> Path:
    out_dir = runs_dir / "comparisons"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"compare-{stamp}-{'-'.join(r['engine']['name'] for r in results)}.md"
    path.write_text(render_comparison(results))
    return path


def cmd_compare(args) -> int:
    runs_dir = Path(args.runs_dir)
    results = [load_result(runs_dir, r) for r in args.runs]
    path = write_comparison(runs_dir, results)
    print(path.read_text())
    print(f"\nSaved: {path}", file=sys.stderr)
    return 0


def cmd_case(args) -> int:
    def resolve_source(pr, shas):
        return ensure_github_cache(pr.owner, pr.repo, shas, pr.number, cache_root(args))

    written = build_cases(args.pr, Path(args.out), resolve_source, include_description=args.include_description)
    for case_dir in written:
        case = json.loads((case_dir / "case.json").read_text())
        evaluator = json.loads((case_dir / "evaluator.json").read_text())
        print(f"{case_dir}: head {case['head'][:12]}, base {case['base'][:12]}, "
              f"{len(evaluator['copilot_comments'])} Copilot comment(s)")
    print("\nRun one with: openwatch run --case <dir>/case.json --engine codex --engine claude --jobs 2",
          file=sys.stderr)
    print("Keep evaluator.json for scoring only; never pass it to an engine.", file=sys.stderr)
    return 0


def cmd_doctor(args) -> int:
    checks = run_doctor(args.engine or sorted(ENGINES), args.repo, Path(args.runs_dir), cache_root(args))
    print(render(checks))
    failed = [c for c in checks if c.status == FAIL]
    print(f"\n{'Not ready' if failed else 'Ready'}: {len(failed)} failed check(s).")
    return 1 if failed else 0


def cmd_list(args) -> int:
    runs_dir = Path(args.runs_dir)
    rows = []
    for result_path in sorted(runs_dir.glob("*/result.json")):
        r = json.loads(result_path.read_text())
        pr = f"{r['repository']}#{r['pr'].get('number')}"
        rows.append((r["run_id"], r["engine"]["name"], r["status"], str(len(r["findings"])), pr,
                     (r["revisions"].get("head") or "")[:12], r.get("case_id") or ""))
    if not rows:
        print(f"No runs in {runs_dir}")
        return 0
    header = ("RUN", "ENGINE", "STATUS", "FINDINGS", "PR", "HEAD", "CASE")
    widths = [max(len(x) for x in col) for col in zip(header, *rows)]
    for row in [header, *rows[-args.limit:]]:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openwatch", description=__doc__)
    parser.add_argument("--runs-dir", default=os.environ.get("OPENWATCH_RUNS_DIR", "runs"),
                        help="where run results are stored (default: $OPENWATCH_RUNS_DIR or ./runs)")
    parser.add_argument("--cache-dir", default=os.environ.get("OPENWATCH_CACHE_DIR"),
                        help="repository cache (default: $OPENWATCH_CACHE_DIR or ~/.cache/openwatch/repos)")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="review one PR revision with one or more engines")
    run.add_argument("--pr", help="GitHub PR URL")
    run.add_argument("--case", help="case.json from `openwatch case` (or any JSON with pr, base, head)")
    run.add_argument("--engine", action="append", choices=sorted(ENGINES), required=True,
                     help="engine to run; repeat to run several on the same revision")
    run.add_argument("--base", help="explicit base commit (default: PR base at load time)")
    run.add_argument("--head", help="explicit head commit (default: PR latest head)")
    run.add_argument("--rules", help="review guidance file for Claude, e.g. rules/robot-code-v1.md")
    run.add_argument("--timeout", type=float, default=1800, help="per-engine timeout in seconds")
    run.add_argument("--jobs", type=int, default=1, help="engines to run at the same time")
    run.add_argument("--codex-model")
    run.add_argument("--codex-effort", help="Codex reasoning effort, e.g. medium or high")
    run.add_argument("--claude-model")
    run.add_argument("--claude-effort", help="Claude effort level, e.g. medium or high")
    run.set_defaults(func=cmd_run)

    cmp_ = sub.add_parser("compare", help="compare stored runs without rerunning engines")
    cmp_.add_argument("--runs", nargs="+", required=True, help="run IDs or run directories")
    cmp_.set_defaults(func=cmd_compare)

    case = sub.add_parser("case", help="build historical cases from a PR's Copilot reviews")
    case.add_argument("--pr", required=True, help="GitHub PR URL with at least one Copilot review")
    case.add_argument("--out", default="cases", help="where case folders are written (default: ./cases)")
    case.add_argument("--include-description", action="store_true",
                      help="give engines the PR description (it may have been edited after the review)")
    case.set_defaults(func=cmd_case)

    doctor = sub.add_parser("doctor", help="check this machine is ready to run reviews")
    doctor.add_argument("--engine", action="append", choices=sorted(ENGINES), help="default: all engines")
    doctor.add_argument("--repo", help="owner/name of a repository that must be readable")
    doctor.set_defaults(func=cmd_doctor)

    lst = sub.add_parser("list", help="list stored runs")
    lst.add_argument("--limit", type=int, default=50)
    lst.set_defaults(func=cmd_list)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (RuntimeError, ValueError, OSError) as exc:  # CommandError is a RuntimeError
        print(f"openwatch: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
