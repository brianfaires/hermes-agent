"""A controller learns at creation that a worktree path cannot dispatch, and an
existing checkout can be bound to a card without an attended terminal."""
import argparse
import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.kanban_db_workspace import adopt_task_checkout, get_checkout, resolve_workspace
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
    result = call("kanban_create", board=slug, title="fix", assignee="builder",
                  workspace_kind="worktree", workspace_path=str(tmp_path / "worktrees" / "missing"))
    assert "not inside a git repo" in result["error"]
    assert _count(slug) == 0


def test_create_refuses_a_relative_worktree_path(board):
    slug, _, _ = board
    result = call("kanban_create", board=slug, title="fix", assignee="builder",
                  workspace_kind="worktree", workspace_path="repo/feature")
    assert "must be absolute" in result["error"]
    assert _count(slug) == 0


def test_create_names_the_branch_that_reuses_an_existing_checkout(board):
    slug, _, checkout = board
    result = call("kanban_create", board=slug, title="ship", assignee="builder",
                  workspace_kind="worktree", workspace_path=str(checkout))
    assert "branch_name='ang/feature'" in result["error"]
    assert _count(slug) == 0
    created = call("kanban_create", board=slug, title="ship", assignee="builder",
                   workspace_kind="worktree", workspace_path=str(checkout),
                   branch_name="ang/feature")
    assert created.get("ok"), created
    with connect_closing(board=slug) as conn:
        task = kb.get_task(conn, created["task_id"])
    assert task.branch_name == "ang/feature"
    assert resolve_workspace(task, board=slug) == checkout.resolve()


def test_create_refuses_a_checkout_another_task_holds(board):
    """Dispatch's adopt refuses a checkout another task owns, so creation refuses it first."""
    slug, repo, checkout = board
    owner = _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        adopt_task_checkout(conn, owner, checkout)
    before = _count(slug)
    result = call("kanban_create", board=slug, title="again", assignee="builder",
                  workspace_kind="worktree", workspace_path=str(checkout), branch_name="ang/feature")
    assert "another task's custody" in result["error"]
    assert _count(slug) == before


def test_create_accepts_a_repo_root_and_a_new_path_inside_it(board):
    slug, repo, _ = board
    for path in (repo, repo / "wt" / "new"):
        created = call("kanban_create", board=slug, title="fresh", assignee="builder",
                       workspace_kind="worktree", workspace_path=str(path))
        assert created.get("ok"), created
    assert _count(slug) == 2


def test_create_refuses_branch_name_without_a_worktree(board):
    slug, _, _ = board
    result = call("kanban_create", board=slug, title="fix", assignee="builder",
                  branch_name="ang/feature")
    assert "only valid for worktree" in result["error"]
    assert _count(slug) == 0


def _cli_create(argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return kc._cmd_create(root.parse_args(["kanban", "create", *argv]))


def test_cli_create_refuses_an_undispatchable_worktree(board, tmp_path, monkeypatch, capsys):
    slug, _, checkout = board
    monkeypatch.setenv("HERMES_KANBAN_BOARD", slug)
    assert _cli_create(["ship", "--assignee", "builder",
                        "--workspace", f"worktree:{tmp_path / 'worktrees' / 'missing'}"]) == 2
    assert "not inside a git repo" in capsys.readouterr().err
    assert _count(slug) == 0
    assert _cli_create(["ship", "--assignee", "builder", "--workspace", f"worktree:{checkout}",
                        "--branch", "ang/feature"]) == 0
    assert _count(slug) == 1


def _worktree_task(slug, path, **extra):
    return call("kanban_create", board=slug, title="ship", assignee="builder",
                workspace_kind="worktree", workspace_path=str(path), **extra)["task_id"]


def test_adopt_task_checkout_binds_path_branch_and_custody(board):
    slug, repo, checkout = board
    tid = _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        record = adopt_task_checkout(conn, tid, checkout)
        task = kb.get_task(conn, tid)
        assert get_checkout(conn, tid).path == str(checkout.resolve())
    assert record.state == "ready"
    assert (task.workspace_path, task.branch_name) == (str(checkout.resolve()), "ang/feature")
    assert resolve_workspace(task, board=slug) == checkout.resolve()


@pytest.mark.parametrize("target", ["plain", "relative", "missing"])
def test_adopt_task_checkout_refuses_a_non_checkout(board, tmp_path, target):
    slug, repo, _ = board
    tid = _worktree_task(slug, repo)
    path = {"plain": tmp_path / "plain", "relative": Path("worktrees/feature"),
            "missing": tmp_path / "gone"}[target]
    if target == "plain":
        path.mkdir()
    with connect_closing(board=slug) as conn:
        with pytest.raises(ValueError, match="existing linked git checkout"):
            adopt_task_checkout(conn, tid, path)
        assert get_checkout(conn, tid) is None
        assert kb.get_task(conn, tid).workspace_path == str(repo)


def test_adopt_task_checkout_refuses_a_non_worktree_task(board):
    slug, _, checkout = board
    tid = call("kanban_create", board=slug, title="notes", assignee="builder")["task_id"]
    with connect_closing(board=slug) as conn:
        with pytest.raises(ValueError, match="only a worktree task"):
            adopt_task_checkout(conn, tid, checkout)
        assert get_checkout(conn, tid) is None


def test_adopt_task_checkout_refuses_a_detached_checkout(board):
    slug, repo, checkout = board
    git(checkout, "checkout", "--detach")
    tid = _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        with pytest.raises(ValueError, match="no current branch"):
            adopt_task_checkout(conn, tid, checkout)
        assert get_checkout(conn, tid) is None


def test_adopt_task_checkout_leaves_a_second_task_untouched(board):
    slug, repo, checkout = board
    owner, other = _worktree_task(slug, repo), _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        adopt_task_checkout(conn, owner, checkout)
        with pytest.raises(ValueError, match="already owned"):
            adopt_task_checkout(conn, other, checkout)
        task = kb.get_task(conn, other)
        assert get_checkout(conn, other) is None
    assert (task.workspace_path, task.branch_name) == (str(repo), None)


def test_adopt_task_checkout_refuses_a_live_claimed_task(board):
    slug, repo, checkout = board
    tid = _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
        # This process stands in for the spawned worker: alive, fingerprinted.
        kbd._set_worker_pid(conn, tid, os.getpid())
        with pytest.raises(kb.LiveClaimError):
            adopt_task_checkout(conn, tid, checkout)
        assert get_checkout(conn, tid) is None
        assert kb.get_task(conn, tid).workspace_path == str(repo)


def test_adopt_task_checkout_refuses_a_subdirectory_of_a_checkout(board):
    slug, repo, checkout = board
    (checkout / "src").mkdir()
    tid = _worktree_task(slug, repo)
    with connect_closing(board=slug) as conn:
        with pytest.raises(ValueError, match="existing linked git checkout"):
            adopt_task_checkout(conn, tid, checkout / "src")
        assert get_checkout(conn, tid) is None


def test_create_refuses_a_detached_checkout_with_no_fallback_repo(board):
    slug, _, checkout = board
    git(checkout, "checkout", "--detach")
    result = call("kanban_create", board=slug, title="ship", assignee="builder",
                  workspace_kind="worktree", workspace_path=str(checkout))
    assert "detached checkout" in result["error"]
    assert _count(slug) == 0


def test_create_strips_branch_name_like_the_stored_value(board):
    slug, _, checkout = board
    created = call("kanban_create", board=slug, title="ship", assignee="builder",
                   workspace_kind="worktree", workspace_path=str(checkout),
                   branch_name=" ang/feature ")
    assert created.get("ok"), created
    with connect_closing(board=slug) as conn:
        assert kb.get_task(conn, created["task_id"]).branch_name == "ang/feature"


def test_create_accepts_another_branchs_checkout_inside_a_repo(board):
    # Dispatch falls back to a fresh per-task worktree in the enclosing repo.
    slug, repo, _ = board
    nested = repo / "nested" / "other"
    git(repo, "worktree", "add", "-b", "ang/other", str(nested))
    created = call("kanban_create", board=slug, title="ship", assignee="builder",
                   workspace_kind="worktree", workspace_path=str(nested))
    assert created.get("ok"), created
