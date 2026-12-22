"""Markdown report for a developer, written next to result.json."""

from __future__ import annotations

import json
from pathlib import Path

STATUS_BANNER = {
    "completed": "✅ **COMPLETED**: the engine finished the review.",
    "partial": "⚠️ **PARTIAL**: the review ran but is incomplete. Read the reasons before relying on it.",
    "failed": "❌ **FAILED**: no usable review. This is not a clean result with zero findings.",
    "cancelled": "⏹️ **CANCELLED**: the review was stopped before finishing.",
}


def short(sha: str | None) -> str:
    return sha[:12] if sha else "?"


def location_text(loc: dict | None) -> str:
    if not loc:
        return "location not given"
    lines = ""
    if loc.get("line_start") is not None:
        lines = f":{loc['line_start']}"
        if loc.get("line_end") not in (None, loc["line_start"]):
            lines += f"-{loc['line_end']}"
    note = " (outside snapshot)" if loc.get("outside_snapshot") else ""
    return f"`{loc['file']}{lines}`{note}"


def severity_text(sev: dict) -> str:
    label = sev.get("label") or sev.get("unrecognized_label")
    return f"{label} ({sev['scale']} scale)" if label else "severity not given"


def integrity_text(integrity: dict) -> str:
    value = integrity.get("source_unchanged")
    if value is True:
        return "yes (verified)"
    if value is False:
        return "NO, the review changed the source: " + "; ".join(integrity.get("problems") or [])
    error = integrity.get("verification_error")
    return "unknown, not verified" + (f" ({error})" if error else "")


def usage_text(usage: dict) -> str:
    if usage.get("availability") != "measured":
        return f"unavailable ({usage.get('note', 'not reported')})"
    parts = [f"{k}={v:,}" for k, v in usage.items()
             if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return "measured: " + ", ".join(parts)


def cost_text(cost: dict) -> str:
    if cost.get("availability") == "measured":
        return f"${cost['actual_usd']:.4f} (measured)"
    text = f"actual cost unavailable: {cost.get('note', '')}".strip()
    if cost.get("reported_api_equivalent_usd") is not None:
        text += f" The CLI reported an API-equivalent estimate of ${cost['reported_api_equivalent_usd']:.4f}."
    return text


def render_report(result: dict) -> str:
    pr, rev, eng = result["pr"], result["revisions"], result["engine"]
    out = [f"# {eng['name'].capitalize()} review: {result['repository']}"
           + (f" #{pr['number']}" if pr.get("number") else ""), ""]
    out += [STATUS_BANNER[result["status"]], ""]
    if result["status_reasons"]:
        out += ["Reasons:"] + [f"- {r}" for r in result["status_reasons"]] + [""]

    out += ["## Reviewed change", "",
            f"- PR: {pr.get('url') or '(none)'}" + (f": {pr['title']}" if pr.get("title") else ""),
            f"- Change range: `{short(rev.get('merge_base'))}..{short(rev['head'])}` "
            f"(base `{short(rev['base'])}`, revisions from {rev['source']})",
            f"- Snapshot: `{result.get('snapshot_id') or 'not created'}`, "
            f"{len(result['coverage']['changed_files'])} changed file(s)"]
    latest = pr.get("latest_head_sha_at_load")
    if latest and latest != rev["head"]:
        out.append(f"- Note: the PR's latest head is `{short(latest)}`; this run reviewed an earlier revision.")
    out.append("")

    findings = sorted(result["findings"], key=lambda f: (
        f["severity"].get("rank") if f["severity"].get("rank") is not None else 99, f["id"]))
    out += [f"## Findings ({len(findings)})", ""]
    if not findings:
        out += ["No findings." if result["status"] == "completed"
                else "No accepted findings. The review did not complete, so this is not evidence of a clean change.", ""]
    for f in findings:
        out += [f"### {f['id']}: {f['title'] or '(no title)'}", "",
                f"- Location: {location_text(f['location'])}",
                f"- Severity as reported: {severity_text(f['severity'])}"]
        if f.get("confidence") is not None:
            out.append(f"- Confidence as reported: {f['confidence']}")
        if f.get("introduced_by_change") is False:
            out.append("- Engine says this is pre-existing, not introduced by this change.")
        for key in ("trigger", "consequence", "evidence"):
            out.append(f"- {key.capitalize()}: {f[key] if f.get(key) else '_not provided_'}")
        out += ["", f["claim"] or "_No body provided._", ""]

    if result.get("summary"):
        out += ["## Engine summary", "", result["summary"].strip(), ""]

    out += ["## Coverage limitations", ""] + [f"- {x}" for x in result["coverage"]["limitations"]] + [""]

    timing, proc = result["timing"], result["process"]
    out += ["## Execution", "",
            f"- Engine: {eng['name']} `{eng.get('cli_version') or 'version unknown'}`; "
            f"model configured: {eng.get('configured_model') or 'CLI default'}, "
            f"resolved: {eng.get('resolved_model') or 'not exposed'}; effort: {eng.get('effort') or 'default'}",
            f"- Workflow: {eng.get('workflow', '?')}; prompt version: {(eng.get('prompt') or {}).get('version', '?')}",
            f"- Started {timing['started_at']}, ended {timing['ended_at']}, "
            f"engine time {timing['engine_duration_s'] if timing['engine_duration_s'] is not None else '?'}s",
            f"- Exit code: {proc['exit_code']}; timed out: {proc['timed_out']}; cancelled: {proc['cancelled']}",
            f"- Source unchanged by review: {integrity_text(result['integrity'])}",
            f"- Usage: {usage_text(result['usage'])}",
            f"- Cost: {cost_text(result['cost'])}",
            f"- Run ID: `{result['run_id']}`; attempt `{result['attempt_id']}`", ""]

    diag = result["diagnostics"]
    if diag["errors"] or diag["warnings"] or diag["rejected_findings"] or diag.get("traceback"):
        out += ["## Diagnostics", ""]
        out += [f"- Error: {e}" for e in diag["errors"]] + [f"- Warning: {w}" for w in diag["warnings"]]
        for r in diag["rejected_findings"]:
            out.append(f"- Not accepted (item {r['index']}: {r['reason']}): "
                       f"`{json.dumps(r['raw'], default=str)[:300]}`")
        if diag.get("traceback"):
            out += ["", "```", diag["traceback"].strip(), "```"]
        out.append("")

    out += ["## Original output", "", "Unmodified engine output is in `raw/`: "
            + ", ".join(f"`{p}`" for p in result["raw_files"]), ""]
    return "\n".join(out)


def write_report(run_dir: Path, result: dict) -> Path:
    path = run_dir / "report.md"
    path.write_text(render_report(result))
    return path
