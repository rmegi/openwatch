import pytest
from conftest import git

from pr_reviewer.github import parse_pr_url
from pr_reviewer.snapshot import compare_fingerprints, fingerprint, prepare_snapshot


def test_parse_pr_url_variants():
    assert parse_pr_url("https://github.com/rmegi/hive/pull/1") == ("rmegi", "hive", 1)
    assert parse_pr_url("https://github.com/o/r.js/pull/12/files#diff") == ("o", "r.js", 12)
    with pytest.raises(ValueError):
        parse_pr_url("https://github.com/o/r/issues/3")


def test_snapshot_selects_exact_revisions(repo, tmp_path):
    snap = prepare_snapshot(repo.path, repo.base, repo.head, tmp_path / "snap")
    assert snap.base_sha == repo.base
    assert snap.head_sha == repo.head
    assert snap.merge_base_sha == repo.base
    assert git(snap.path, "rev-parse", "HEAD") == repo.head
    assert git(snap.path, "rev-parse", "review-base") == repo.base
    assert sorted(snap.changed_files) == ["a.py", "b.py"]
    assert "# simplified" in (snap.path / "a.py").read_text()


def test_snapshot_excludes_later_history_and_remotes(repo, tmp_path):
    snap = prepare_snapshot(repo.path, repo.base, repo.head, tmp_path / "snap")
    assert git(snap.path, "remote") == ""
    branches = git(snap.path, "for-each-ref", "--format=%(refname)").splitlines()
    assert branches == ["refs/heads/review-base", "refs/heads/review-head"]
    for later in (repo.later_main, repo.later_head):
        result = __import__("subprocess").run(["git", "cat-file", "-e", later], cwd=snap.path)
        assert result.returncode != 0, "later commit leaked into the snapshot"


def test_snapshot_merge_base_differs_from_stale_base(repo, tmp_path):
    # Reviewing against the later main tip: base moves, merge-base stays at the fork point.
    snap = prepare_snapshot(repo.path, repo.later_main, repo.head, tmp_path / "snap")
    assert snap.base_sha == repo.later_main
    assert snap.merge_base_sha == repo.base
    assert sorted(snap.changed_files) == ["a.py", "b.py"]


def test_same_input_gives_same_snapshot_id(repo, tmp_path):
    a = prepare_snapshot(repo.path, repo.base, repo.head, tmp_path / "a")
    b = prepare_snapshot(repo.path, repo.base, repo.head, tmp_path / "b")
    c = prepare_snapshot(repo.path, repo.base, repo.later_head, tmp_path / "c")
    assert a.snapshot_id == b.snapshot_id != c.snapshot_id


def test_fingerprint_detects_modification(repo, tmp_path):
    snap = prepare_snapshot(repo.path, repo.base, repo.head, tmp_path / "snap")
    before = fingerprint(snap.path)
    assert compare_fingerprints(before, fingerprint(snap.path)) == []
    (snap.path / "new.txt").write_text("x")
    problems = compare_fingerprints(before, fingerprint(snap.path))
    assert problems and "new.txt" in problems[0]
