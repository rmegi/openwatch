"""Compare stored runs side by side without rerunning any engine.

Overlap hints are a reading aid only (same file, nearby lines). Nothing is
merged or deduplicated: every engine's findings appear as they were reported.
"""

from __future__ import annotations

from collections import defaultdict

from .report import location_text, severity_text, short, usage_text

NEARBY_LINES = 3


def _overlaps(a: dict, b: dict) -> bool:
    la, lb = a.get("location"), b.get("location")
    if not la or not lb or la["file"] != lb["file"]:
        return False
    if la.get("line_start") is None or lb.get("line_start") is None:
        return True
    return (la["line_start"] - NEARBY_LINES <= (lb.get("line_end") or lb["line_start"])
            and lb["line_start"] - NEARBY_LINES <= (la.get("line_end") or la["line_start"]))


def revision_mismatches(results: list[dict]) -> list[str]:
    first = results[0]
    problems = []
    for other in results[1:]:
        for key in ("base", "head", "merge_base"):
            if first["revisions"].get(key) != other["revisions"].get(key):
                problems.append(f"{key} differs: {first['run_id']}={short(first['revisions'].get(key))} "
                                f"vs {other['run_id']}={short(other['revisions'].get(key))}")
        if first.get("snapshot_id") != other.get("snapshot_id"):
            problems.append(f"snapshot differs: {first.get('snapshot_id')} vs {other.get('snapshot_id')}")
    return problems


def render_comparison(results: list[dict]) -> str:
    first = results[0]
    out = [f"# Comparison: {first['repository']}"
           + (f" #{first['pr']['number']}" if first["pr"].get("number") else ""), ""]
    mismatches = revision_mismatches(results)
    if mismatches:
        out += ["⚠️ **These runs did not review the same input.** Differences:"]
        out += [f"- {m}" for m in mismatches] + [""]
    else:
        rev = first["revisions"]
        out += [f"All runs reviewed the same change range `{short(rev['merge_base'])}..{short(rev['head'])}` "
                f"(snapshot `{first.get('snapshot_id')}`).", ""]

    out += ["| Run | Engine | Status | Findings | Engine time | Usage |", "|---|---|---|---|---|---|"]
    for r in results:
        out.append(f"| `{r['run_id']}` | {r['engine']['name']} | {r['status']} | {len(r['findings'])} "
                   f"| {r['timing'].get('engine_duration_s') or '?'}s | {usage_text(r['usage'])} |")
    out.append("")
    not_done = [r for r in results if r["status"] != "completed"]
    for r in not_done:
        out.append(f"- `{r['run_id']}` is **{r['status']}**: "
                   + ("; ".join(r["status_reasons"]) or "no reason recorded"))
    if not_done:
        out.append("")

    all_findings = [f | {"_run": r["run_id"]} for r in results for f in r["findings"]]
    by_file: dict[str, list[dict]] = defaultdict(list)
    for f in all_findings:
        by_file[f["location"]["file"] if f.get("location") else "(no location)"].append(f)

    out += ["## Findings by file", ""]
    if not all_findings:
        out += ["No findings from any run.", ""]
    for file in sorted(by_file):
        out += [f"### `{file}`", ""]
        for f in sorted(by_file[file], key=lambda x: ((x.get("location") or {}).get("line_start") or 0, x["id"])):
            near = [g["id"] for g in all_findings if g["engine"] != f["engine"] and _overlaps(f, g)]
            hint = f" (possible overlap: {', '.join(near)})" if near else ""
            out.append(f"- **{f['id']}** {location_text(f.get('location'))}, {severity_text(f['severity'])}: "
                       f"{f['title'] or '(no title)'}{hint}")
        out.append("")
    out += ["Overlap hints only mean the same file and nearby lines. Judge each finding on its own; "
            "a finding reported by one engine only may still be correct.", ""]
    return "\n".join(out)
