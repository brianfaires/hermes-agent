"""A snapshot reads the files that changed since the last one, and never misses a change."""

import os
import re
import time

import pytest

from agent.checkpoints import manager as cm
from agent.checkpoints.index_stat import marker_path
from agent.checkpoints.maintenance import prune_checkpoints
from tests.waiting import wait_until

pytestmark = pytest.mark.skipif(os.name == "nt", reason="ctime is the creation time on Windows")


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_text(f"{name} one\n")
    return root


@pytest.fixture()
def mgr():
    return cm.CheckpointManager(enabled=True, max_snapshots=50)


def _snapshot(mgr, root, reason="next") -> bool:
    mgr.new_turn()
    return mgr.ensure_checkpoint(str(root), reason)


def _stored(root, name) -> str:
    ref = cm._ref_name(cm._project_hash(str(root)))
    ok, out, err = cm._run_git(["cat-file", "blob", f"{ref}:{name}"], cm._store_path(), str(root))
    assert ok, err
    return out


def _wait_for_the_next_second():
    start = int(time.time())
    # File times come from a clock a few milliseconds behind this one.
    wait_until(lambda: int(time.time() - 0.02) > start, timeout=5)


def _hide_a_change_from_git(mgr, root):
    """Snapshot ``a.txt`` as "aaaa", then make it "bbbb" with the same size, mtime and ctime second.

    The mtime is old: git itself re-reads a file whose mtime is as new as its index."""
    path = root / "a.txt"
    assert _snapshot(mgr, root, "warm up")
    for attempt in range(20):  # a busy host can cross into the next second
        _wait_for_the_next_second()
        path.write_text("aaaa")
        os.utime(path, (1_000_000_000, 1_000_000_000))
        (root / "b.txt").write_text(str(attempt))
        before = path.stat()
        assert _snapshot(mgr, root, "first")
        path.write_text("bbbb")
        os.utime(path, (1_000_000_000, 1_000_000_000))
        if int(path.stat().st_ctime) == int(before.st_ctime):
            return
    pytest.fail("could not rewrite a file within one second of its snapshot")


@pytest.fixture()
def files_read(monkeypatch):
    """Per ``git add``, the tracked files it has to read: those without a cached mtime."""
    reads = []
    real = cm._run_git

    def spy(args, store, working_dir, *rest, **kwargs):
        if args[0] == "add":
            _, out, _ = real(["ls-files", "--debug"], store, working_dir, index_file=kwargs["index_file"])
            reads.append(re.findall(r"^(\S+)\n  ctime: \S+\n  mtime: 0:0$", out, re.MULTILINE))
        return real(args, store, working_dir, *rest, **kwargs)

    monkeypatch.setattr(cm, "_run_git", spy)
    return reads


def test_snapshot_and_diff_read_only_the_changed_files(mgr, project, files_read):
    _wait_for_the_next_second()
    assert _snapshot(mgr, project, "first")
    (project / "b.txt").write_text("b.txt two\n")
    assert _snapshot(mgr, project, "second")
    assert files_read[-1] == ["b.txt"]
    assert _stored(project, "b.txt") == "b.txt two"

    first = mgr.list_checkpoints(str(project))[-1]["hash"]
    assert "b.txt two" in mgr.diff(str(project), first)["diff"]
    assert files_read[-1] == ["b.txt"]  # written in the same second as the last snapshot
    (project / "c.txt").write_text("c.txt two\n")
    assert _snapshot(mgr, project, "third")
    assert "a.txt" not in files_read[-1]


def test_same_size_rewrite_that_restores_the_mtime_is_captured(mgr, project):
    _hide_a_change_from_git(mgr, project)
    assert _snapshot(mgr, project, "second")
    assert _stored(project, "a.txt") == "bbbb"


def test_rewrite_after_a_failed_staging_is_captured(mgr, project, monkeypatch):
    _hide_a_change_from_git(mgr, project)
    real = cm._run_git
    with monkeypatch.context() as patched:
        patched.setattr(cm, "_run_git", lambda args, *rest, **kwargs: (False, "", "git timed out")
                        if args[0] == "add" else real(args, *rest, **kwargs))
        assert not _snapshot(mgr, project, "killed")
    _wait_for_the_next_second()
    assert _snapshot(mgr, project, "second")
    assert _stored(project, "a.txt") == "bbbb"


def test_an_edit_after_a_rollback_does_not_reread_the_folder(mgr, project, files_read):
    _wait_for_the_next_second()
    assert _snapshot(mgr, project, "first")
    (project / "b.txt").write_text("b.txt two\n")
    assert _snapshot(mgr, project, "second")
    first = mgr.list_checkpoints(str(project))[-1]["hash"]
    assert mgr.restore(str(project), first)["success"]
    (project / "b.txt").write_text("b.txt edited after the rollback\n")
    assert _snapshot(mgr, project, "third")
    assert files_read[-1] == ["b.txt"]
    assert _stored(project, "b.txt") == "b.txt edited after the rollback"


@pytest.mark.parametrize("ignored", [False, True])
def test_attributes_changes_apply_to_unchanged_files(mgr, project, ignored):
    def stored_size() -> str:
        ref = cm._ref_name(cm._project_hash(str(project)))
        return cm._run_git(["cat-file", "-s", f"{ref}:sub/d.txt"], cm._store_path(), str(project))[1]

    (project / "sub").mkdir()
    (project / "sub" / "d.txt").write_bytes(b"one\r\ntwo\r\n")
    if ignored:
        (project / ".gitignore").write_text(".gitattributes\n")
    _wait_for_the_next_second()
    assert _snapshot(mgr, project, "first")
    assert stored_size() == "10"
    attributes = project / "sub" / ".gitattributes"
    attributes.write_text("*.txt text\n")
    assert _snapshot(mgr, project, "attributes added")
    assert stored_size() == "8"  # stored with LF
    _wait_for_the_next_second()
    (project / "b.txt").write_text("b.txt two\n")
    assert _snapshot(mgr, project, "unrelated")
    attributes.unlink()
    assert _snapshot(mgr, project, "attributes removed")
    assert stored_size() == "10"


def test_captured_file_that_became_ignored_stays_captured(mgr, project):
    assert _snapshot(mgr, project, "first")
    (project / ".gitignore").write_text("a.txt\n")
    (project / "a.txt").write_text("a.txt two\n")
    assert _snapshot(mgr, project, "second")
    assert _stored(project, "a.txt") == "a.txt two"


def test_pruning_a_project_removes_its_marker(mgr, project):
    assert _snapshot(mgr, project, "first")
    marker = marker_path(cm._store_path(), cm._project_hash(str(project)))
    assert marker.exists()
    for child in project.iterdir():
        child.unlink()
    project.rmdir()
    assert prune_checkpoints(retention_days=0, delete_orphans=True)["deleted_orphan"] == 1
    assert not marker.exists()
