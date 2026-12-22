"""Result normalizer: map engine-native findings onto one shape without changing their meaning.

Rules (from the kickoff):
- keep the original claim verbatim and the raw item;
- missing information stays missing (None), never invented;
- severity is recorded as the engine stated it; `rank` is only a sort key;
- items that cannot be used are kept in `rejected`, never silently dropped.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

SEVERITY_RANK = {
    "codex": {"P0": 0, "P1": 1, "P2": 2, "P3": 3},
    "claude": {"critical": 0, "high": 1, "medium": 2, "low": 3},
}
PRIORITY_PREFIX_RE = re.compile(r"^\[(P\d)\]\s*")


def _text(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _location(path_reported: str | None, start, end, snapshot_root: Path) -> dict | None:
    if not path_reported:
        return None
    rel, outside = path_reported, False
    if os.path.isabs(path_reported):
        root = os.path.realpath(snapshot_root)
        real = os.path.realpath(path_reported)
        if real == root or real.startswith(root + os.sep):
            rel = os.path.relpath(real, root)
        else:
            outside = True
    start, end = _int(start), _int(end)
    return {"file": rel, "line_start": start, "line_end": end if end is not None else start,
            "path_as_reported": path_reported, "outside_snapshot": outside}


def _severity(scale: str, label: str | None) -> dict:
    return {"label": label, "scale": scale,
            "rank": SEVERITY_RANK[scale].get(label) if label else None}


def _from_codex_text(item: dict) -> dict:
    return {"title": item.get("title"), "claim": item.get("body"),
            "path": item.get("path"), "start": item.get("line_start"), "end": item.get("line_end"),
            "severity": ("codex", item.get("priority")), "confidence": None,
            "trigger": None, "consequence": None, "evidence": None, "introduced_by_change": None}


def _from_codex_structured(item: dict) -> dict:
    loc = item.get("code_location") or {}
    lines = loc.get("line_range") or {}
    priority = item.get("priority")
    label = f"P{priority}" if isinstance(priority, int) else None
    title = item.get("title")
    if label is None and isinstance(title, str) and (m := PRIORITY_PREFIX_RE.match(title)):
        label = m.group(1)
    return {"title": title, "claim": item.get("body"),
            "path": loc.get("absolute_file_path") or loc.get("file"),
            "start": lines.get("start"), "end": lines.get("end"),
            "severity": ("codex", label), "confidence": item.get("confidence_score"),
            "trigger": None, "consequence": None, "evidence": None, "introduced_by_change": None}


def _from_claude(item: dict) -> dict:
    return {"title": item.get("title"), "claim": item.get("body"),
            "path": item.get("file"), "start": item.get("line_start"), "end": item.get("line_end"),
            "severity": ("claude", item.get("severity")), "confidence": item.get("confidence"),
            "trigger": item.get("trigger"), "consequence": item.get("consequence"),
            "evidence": item.get("evidence"), "introduced_by_change": item.get("introduced_by_change")}


MAPPERS = {"codex-text": _from_codex_text, "codex-structured": _from_codex_structured,
           "claude-structured": _from_claude}


def normalize_findings(engine: str, finding_format: str, items: list, snapshot_root: Path
                       ) -> tuple[list[dict], list[dict]]:
    mapper = MAPPERS[finding_format]
    findings, rejected = [], []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            rejected.append({"index": index, "reason": "finding is not an object", "raw": item})
            continue
        mapped = mapper(item)
        title, claim = _text(mapped["title"]), _text(mapped["claim"])
        if title is None and claim is None:
            rejected.append({"index": index, "reason": "finding has neither title nor body", "raw": item})
            continue
        scale, label = mapped["severity"]
        known = label in SEVERITY_RANK[scale] if label else True
        finding = {
            "id": f"{engine}-{len(findings) + 1}",
            "engine": engine,
            "title": title,
            "claim": claim,
            "location": _location(_text(mapped["path"]), mapped["start"], mapped["end"], snapshot_root),
            "severity": _severity(scale, label if known else None) | (
                {} if known else {"unrecognized_label": label}),
            "confidence": mapped["confidence"],
            "trigger": _text(mapped["trigger"]),
            "consequence": _text(mapped["consequence"]),
            "evidence": _text(mapped["evidence"]),
            "introduced_by_change": mapped["introduced_by_change"],
            "missing": [k for k in ("location", "trigger", "consequence", "evidence") if not (
                _text(mapped[k]) if k != "location" else _text(mapped["path"]))],
            "source_index": index,
            "raw": item,
        }
        findings.append(finding)
    return findings, rejected
