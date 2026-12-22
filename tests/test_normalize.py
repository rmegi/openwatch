from pr_reviewer.engines.codex import parse_review_text
from pr_reviewer.normalize import normalize_findings

CODEX_TEXT = """Overall the patch has one bug.

Full review comments:

- [P1] Crash on empty input — /snap/a.py:3-4
  average() divides by len(xs).

  Second paragraph of the body.

- [P2] Title with — dash inside — /snap/sub/b.py:10
  Body two.
"""


def test_codex_text_parsing_preserves_bodies():
    findings, unparsed = parse_review_text(CODEX_TEXT)
    assert unparsed == []
    assert [f["priority"] for f in findings] == ["P1", "P2"]
    assert findings[0]["body"] == "average() divides by len(xs).\n\nSecond paragraph of the body."
    assert findings[0]["line_start"] == 3 and findings[0]["line_end"] == 4
    assert findings[1]["title"] == "[P2] Title with — dash inside"
    assert findings[1]["line_end"] == 10


def test_codex_text_reports_unparseable_lines():
    findings, unparsed = parse_review_text(CODEX_TEXT + "\n- [P3] no location here\n")
    assert len(findings) == 2
    assert unparsed == ["- [P3] no location here"]


def test_codex_text_without_findings_section():
    findings, unparsed = parse_review_text("Looks correct.\n\n- This bullet is prose, not a finding\n")
    assert findings == [] and unparsed == []


def test_missing_fields_stay_missing_and_severity_is_not_changed(tmp_path):
    items = [{"title": "Race", "body": "Two writers.", "file": None, "severity": "medium"}]
    [finding], rejected = normalize_findings("claude", "claude-structured", items, tmp_path)
    assert rejected == []
    assert finding["location"] is None
    assert finding["trigger"] is None and finding["consequence"] is None and finding["evidence"] is None
    assert set(finding["missing"]) == {"location", "trigger", "consequence", "evidence"}
    assert finding["severity"]["label"] == "medium"
    assert finding["claim"] == "Two writers."
    assert finding["raw"] == items[0]


def test_invalid_items_are_rejected_not_dropped(tmp_path):
    items = [{"title": "", "body": "  "}, "text", {"title": "ok", "body": "b", "file": "x.py", "severity": "huge"}]
    findings, rejected = normalize_findings("claude", "claude-structured", items, tmp_path)
    assert [r["index"] for r in rejected] == [0, 1]
    assert len(findings) == 1
    assert findings[0]["severity"]["label"] is None
    assert findings[0]["severity"]["unrecognized_label"] == "huge"


def test_absolute_paths_become_repo_relative(tmp_path):
    (tmp_path / "sub").mkdir()
    items = [{"title": "t", "body": "b", "path": str(tmp_path / "sub" / "b.py"), "line_start": 5, "line_end": 5,
              "priority": "P1"},
             {"title": "t2", "body": "b", "path": "/elsewhere/c.py", "line_start": 1, "line_end": 2, "priority": None}]
    findings, _ = normalize_findings("codex", "codex-text", items, tmp_path)
    assert findings[0]["location"]["file"] == "sub/b.py"
    assert findings[0]["location"]["outside_snapshot"] is False
    assert findings[1]["location"]["outside_snapshot"] is True
    assert findings[1]["severity"]["label"] is None


def test_codex_structured_mapping(tmp_path):
    item = {"title": "[P0] Data loss", "body": "Overwrites.", "confidence_score": 0.8, "priority": 0,
            "code_location": {"absolute_file_path": str(tmp_path / "a.py"), "line_range": {"start": 2, "end": 3}}}
    [f], _ = normalize_findings("codex", "codex-structured", [item], tmp_path)
    assert f["severity"]["label"] == "P0" and f["severity"]["rank"] == 0
    assert f["location"] == {"file": "a.py", "line_start": 2, "line_end": 3,
                             "path_as_reported": str(tmp_path / "a.py"), "outside_snapshot": False}
    assert f["confidence"] == 0.8
