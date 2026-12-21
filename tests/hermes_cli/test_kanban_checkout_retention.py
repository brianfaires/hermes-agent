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


def test_imported_board_does_not_inherit_the_exporters_custody(kanban_home: Path, repo: Path, tmp_path: Path) -> None:
    """``import_board`` copies the event log, adoptions included; the exporting card still owns
    that checkout, so the copy neither claims it nor counts it as in use."""
    from hermes_cli import kanban_transfer

    kb.create_board("alpha")
    checkout = _make_worktree(repo, "t_lane")
    with kbc.connect_closing(board="alpha") as conn:
        tid = kb.create_task(conn, title="adopts", assignee="ang")
        kbw.adopt_checkout(conn, tid, checkout)
        assert kbw.get_checkout(conn, tid).path == str(checkout)
    archive = kanban_transfer.export_board("alpha", str(tmp_path / "alpha.tar.gz"))["archive"]
    slug = kanban_transfer.import_board(archive)["board"]
    assert slug != "alpha"
    with kbc.connect_closing(board=slug) as conn:
        assert kbw.get_checkout(conn, tid) is None
        assert not kbw.custody_under(conn, kbw._path_key(checkout))
    with kbc.connect_closing(board="alpha") as conn:
        assert kbw.get_checkout(conn, tid).path == str(checkout)
