"""Native completion/archive retain checkout custody for explicit reconciliation.

Legacy tasks receive a durable retained disposition; child completion cannot bypass it.
Execution scratch keeps its existing lifecycle unless it contains an adopted checkout.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_db_connect as kbc


def _git(*args: str, cwd: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A project repo with a remote whose history is fully pushed."""
    project = tmp_path / "project"
    _git("init", "-b", "main", str(project))
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "-c", "commit.gpgsign=false", "commit", "-m", "init")
    _git("-C", str(project), "update-ref", "refs/remotes/origin/main", "HEAD")
    return project


def _make_worktree(repo: Path, task_id: str, branch: str | None = None) -> Path:
    target = repo / ".worktrees" / task_id
    kbw._ensure_git_worktree(repo, target, branch or f"wt/{task_id}")
    return target


def _branch_exists(repo: Path, branch: str) -> bool:
    out = _git("-C", str(repo), "branch", "--list", branch)
    return bool(out.strip())


def _worktree_task(conn, repo: Path, title: str = "worktree task") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title, workspace_kind="worktree", workspace_path=str(repo))
    wt = kbw.resolve_workspace(kb.get_task(conn, tid))
    kbw.set_workspace_path(conn, tid, wt)
    kbw.set_branch_name(conn, tid, f"wt/{tid}")
    return tid, wt


@pytest.mark.parametrize("content", ["clean", "dirty", "hidden", "ignored", "unique"])
def test_completion_retains_legacy_checkout_with_owner_receipt(kanban_home, repo, content):
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        changes = {
            "clean": lambda: None,
            "dirty": lambda: (wt / "evidence.txt").write_text("evidence\n"),
            "hidden": lambda: (_git("-C", str(wt), "update-index", "--assume-unchanged", "README.md"),
                               (wt / "README.md").write_text("hidden evidence\n")),
            "ignored": lambda: ((repo / ".git" / "info" / "exclude").write_text("evidence.txt\n"),
                                (wt / "evidence.txt").write_text("ignored evidence\n")),
            "unique": lambda: _git("-C", str(wt), "commit", "--allow-empty", "-m", "unique source"),
        }
        changes[content]()
        tip = _git("-C", str(wt), "rev-parse", "HEAD")
        assert kb.complete_task(conn, tid, summary="Accepted", fire_lifecycle_hook=False)
        receipt = [e.payload for e in kb.list_events(conn, tid) if e.kind == "checkout_disposition"][-1]
        assert receipt["physical"] == "retain"
        assert receipt["source"] == "retain"
        assert receipt["owner"]["task_id"] == tid
        assert "adopt" in receipt["reason"]
        assert wt.is_dir()
        assert _git("-C", str(wt), "rev-parse", "HEAD") == tip
        assert _branch_exists(repo, f"wt/{tid}")
        if content in {"dirty", "ignored"}:
            assert "evidence" in (wt / "evidence.txt").read_text()
        if content == "hidden":
            assert (wt / "README.md").read_text() == "hidden evidence\n"


def test_archive_retains_legacy_checkout(kanban_home, repo):
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        assert kb.archive_task(conn, tid)
        assert wt.is_dir()
        assert any(e.kind == "checkout_disposition" for e in kb.list_events(conn, tid))


def test_completed_parent_checkout_survives_last_child(kanban_home, repo):
    with kbc.connect_closing() as conn:
        parent, wt = _worktree_task(conn, repo)
        child = kb.create_task(conn, title="child", parents=[parent])
        assert kb.complete_task(conn, parent, summary="Parent accepted", fire_lifecycle_hook=False)
        assert kb.complete_task(conn, child, summary="Child accepted", fire_lifecycle_hook=False)
        assert wt.is_dir()
        assert _branch_exists(repo, f"wt/{parent}")


def _running_scratch_parent(conn, title: str = "parent") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title)
    assert kb.claim_task(conn, tid) is not None  # -> running
    ws = Path(kbw.resolve_workspace(kb.get_task(conn, tid)))
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


@pytest.mark.parametrize("live_status", ["running", "blocked", "review"])
def test_live_parent_scratch_survives_last_child_archived(
    kanban_home: Path, live_status: str
) -> None:
    """#133501: the deferred sweep must not reap a still-live parent's scratch.

    ``_try_cleanup_parent_workspaces`` (#33774) exists for a parent that is
    already terminal while children still need its handoff files. A parent
    still running/blocked/review owns its workspace until its own terminal
    transition, so archiving its last active child must not delete it.
    """
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "work.txt").write_text("in progress", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        if live_status == "blocked":
            assert kb.block_task(conn, parent, reason="waiting")
        elif live_status == "review":
            assert kb.request_review(conn, parent, summary="please review", force=True)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == live_status
    assert (ws / "work.txt").is_file()


def test_live_parent_worktree_survives_last_child_archived(
    kanban_home: Path, repo: Path
) -> None:
    """#133501, worktree flavour: a running parent's clean linked worktree —
    its worker's cwd — must not be removed because a child got archived."""
    with kbc.connect_closing() as conn:
        parent, parent_wt = _worktree_task(conn, repo, title="live parent")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == "running"
    assert parent_wt.is_dir()


def test_terminal_scratch_parent_still_swept_after_last_child(
    kanban_home: Path,
) -> None:
    """#33774 unchanged by the #133501 guard: a parent that finished while a
    child was still active still gets its scratch reaped by the last child's
    completion."""
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "handoff.txt").write_text("x", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.complete_task(conn, parent, summary="parent done")
        assert ws.is_dir()  # live child still needs the handoff files
        assert kb.archive_task(conn, child)
    assert not ws.exists()
