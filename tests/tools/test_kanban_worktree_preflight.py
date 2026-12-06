"""A controller learns at creation that a worktree path cannot dispatch, and can
bind an existing checkout to a card without an attended terminal."""
import json
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_db_workspace import resolve_workspace
from tools.registry import discover_builtin_tools, registry


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_HOME", "HERMES_KANBAN_WORKSPACES_ROOT",
                "HERMES_SESSION_KEY", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    discover_builtin_tools()
    kb.create_board("work")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "commit", "--allow-empty", "-m", "fixture")
    # Outside the repo, like ~/hermes-worktrees/<name>: no fallback anchor.
    checkout = tmp_path / "worktrees" / "feature"
    git(repo, "worktree", "add", "-b", "ang/feature", str(checkout))
    return "work", repo, checkout


def call(name, **args):
    return json.loads(registry.dispatch(name, args))


def _count(board_slug):
    with connect_closing(board=board_slug) as conn:
        return len(kb.list_tasks(conn))


def test_create_refuses_a_path_outside_any_repo(board, tmp_path):
    slug, _, _ = board
    result = call("kanban_create", board=slug, title="fix", workspace_kind="worktree",
                  workspace_path=str(tmp_path / "worktrees" / "missing"))
    assert "not inside a git repo" in result["error"]
    assert _count(slug) == 0


def test_create_names_the_branch_that_reuses_an_existing_checkout(board):
    slug, _, checkout = board
    result = call("kanban_create", board=slug, title="ship", workspace_kind="worktree",
                  workspace_path=str(checkout))
    assert "branch_name='ang/feature'" in result["error"]
    assert _count(slug) == 0
    created = call("kanban_create", board=slug, title="ship", workspace_kind="worktree",
                   workspace_path=str(checkout), branch_name="ang/feature")
    assert created.get("ok"), created
    with connect_closing(board=slug) as conn:
        task = kb.get_task(conn, created["task_id"])
    assert resolve_workspace(task, board=slug) == checkout.resolve()


def test_create_accepts_a_repo_root(board):
    slug, repo, _ = board
    created = call("kanban_create", board=slug, title="fresh", workspace_kind="worktree",
                   workspace_path=str(repo))
    assert created.get("ok"), created


def test_adopt_checkout_binds_path_branch_and_custody(board, monkeypatch):
    from hermes_cli.kanban_db_workspace import get_checkout
    slug, repo, checkout = board
    tid = call("kanban_create", board=slug, title="ship", workspace_kind="worktree",
               workspace_path=str(repo), assignee="builder")["task_id"]
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    assert "orchestrator-only" in call("kanban_adopt_checkout", board=slug, task_id=tid,
                                       path=str(checkout))["error"]
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    adopted = call("kanban_adopt_checkout", board=slug, task_id=tid, path=str(checkout))
    assert adopted.get("ok"), adopted
    assert adopted["task"]["branch_name"] == "ang/feature"
    with connect_closing(board=slug) as conn:
        task = kb.get_task(conn, tid)
        assert get_checkout(conn, tid).path == str(checkout.resolve())
    assert resolve_workspace(task, board=slug) == checkout.resolve()


def test_adopt_checkout_refuses_a_non_checkout(board, tmp_path):
    slug, repo, _ = board
    tid = call("kanban_create", board=slug, title="ship", workspace_kind="worktree",
               workspace_path=str(repo))["task_id"]
    plain = tmp_path / "plain"
    plain.mkdir()
    assert "existing linked git checkout" in call(
        "kanban_adopt_checkout", board=slug, task_id=tid, path=str(plain))["error"]
