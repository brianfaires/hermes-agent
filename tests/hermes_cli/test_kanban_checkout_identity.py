"""Native checkout resolution must refuse ambiguous branch ownership."""

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_db_workspace import resolve_workspace, set_workspace_path


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
         *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def checkout_board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "boards"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "commit", "--allow-empty", "-m", "fixture")
    checkout = tmp_path / "checkout"
    git(repo, "worktree", "add", "-b", "wt/feature", str(checkout))
    with connect(tmp_path / "board.db") as conn:
        task = kb.create_task(conn, title="feature", workspace_kind="scratch")
        yield repo, checkout, conn, task


def test_resolution_refuses_foreign_branch_at_tasks_canonical_checkout(tmp_path, monkeypatch):
    """An occupied canonical path cannot silently become this task's checkout."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board" / "kanban.db"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "tracked.txt").write_text("source\n")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "fixture")
    with connect() as conn:
        task_id = kb.create_task(
            conn, title="independent feature", workspace_kind="worktree",
            workspace_path=str(repo),
        )
        checkout = repo / ".worktrees" / task_id
        git(repo, "worktree", "add", "-b", "wt/other-owner", str(checkout))
        set_workspace_path(conn, task_id, checkout)
        task = kb.get_task(conn, task_id)
        before = git(repo, "worktree", "list", "--porcelain", "-z")
        with pytest.raises(ValueError, match="branch.*ownership"):
            resolve_workspace(task)
        assert git(repo, "worktree", "list", "--porcelain", "-z") == before
        assert git(checkout, "branch", "--show-current") == "wt/other-owner"
        assert (checkout / "tracked.txt").read_text() == "source\n"


def test_adopt_checkout_keeps_execution_scratch_separate(tmp_path, monkeypatch):
    from hermes_cli.kanban_db_workspace import adopt_checkout, get_checkout

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "commit", "--allow-empty", "-m", "fixture")
    checkout = tmp_path / "actual checkout"
    git(repo, "worktree", "add", "-b", "wt/feature", str(checkout))
    with connect(tmp_path / "board.db") as conn:
        task_id = kb.create_task(conn, title="feature", workspace_kind="scratch")
        scratch = tmp_path / "scratch"
        set_workspace_path(conn, task_id, scratch)
        record = adopt_checkout(conn, task_id, checkout)
        assert record.path == str(checkout)
        assert record.owner.task_id == task_id
        assert record.owner.db == str(tmp_path / "board.db")
        assert record.branch == "refs/heads/wt/feature"
        assert record.tip == git(repo, "rev-parse", "HEAD")
        assert record.physical == "retain"
        assert record.reason
        assert kb.get_task(conn, task_id).workspace_path == str(scratch)
        assert get_checkout(conn, task_id) == record
        assert adopt_checkout(conn, task_id, checkout) == record
        assert len([e for e in kb.list_events(conn, task_id)
                    if e.kind == "checkout_adopted"]) == 1


def test_adopted_checkout_blocks_legacy_removal(checkout_board):
    from hermes_cli.kanban_db_workspace import adopt_checkout
    from hermes_cli.worktree_retention import removal_blocker

    repo, checkout, conn, task = checkout_board
    adopt_checkout(conn, task, checkout)
    action, reason = removal_blocker(checkout)
    assert action == "keep-lifecycle"
    assert task in reason
    assert "locked hermes lifecycle " in git(repo, "worktree", "list", "--porcelain")


def test_disposition_is_durable_at_completion_and_schedule(checkout_board):
    from hermes_cli.kanban_db_workspace import adopt_checkout, set_checkout_disposition

    _repo, checkout, conn, task = checkout_board
    record = adopt_checkout(conn, task, checkout)
    record = set_checkout_disposition(
        conn, task, expected_revision=record.revision, physical="trash", source="retain",
        reason="Feature complete; exact source branch remains",
    )
    assert kb.schedule_task(conn, task, reason="Park for controller reconciliation")
    event = [e for e in kb.list_events(conn, task) if e.kind == "checkout_disposition"][-1]
    assert event.payload["physical"] == "trash"
    assert event.payload["owner"]["task_id"] == task
    assert checkout.exists()
    assert kb.unblock_task(conn, task)
    assert kb.complete_task(conn, task, result="Fixture accepted", fire_lifecycle_hook=False)
    event = [e for e in kb.list_events(conn, task) if e.kind == "checkout_disposition"][-1]
    assert event.payload["transition"] == "completed"
    assert event.payload["revision"] == record.revision
    assert checkout.exists()


def test_transfer_to_other_board_keeps_feature_and_holds(checkout_board, tmp_path):
    from hermes_cli.kanban_db_workspace import (
        adopt_checkout, get_checkout, set_checkout_disposition, transfer_checkout,
    )

    repo, checkout, conn, task = checkout_board
    record = adopt_checkout(conn, task, checkout)
    record = set_checkout_disposition(
        conn, task, expected_revision=record.revision, physical="retain", source="retain",
        reason="Successor continues feature", source_hold="Keep original source",
        physical_hold="Review evidence still in checkout",
    )
    with connect(tmp_path / "other-board.db") as successor_conn:
        successor = kb.create_task(successor_conn, title="successor")
        moved = transfer_checkout(conn, task, successor_conn, successor,
                                  expected_revision=record.revision, reason="Explicit succession")
        assert moved.feature == record.feature
        assert moved.owner.task_id == successor
        assert moved.owner.db == str(tmp_path / "other-board.db")
        assert moved.source_hold == "Keep original source"
        assert moved.physical_hold == "Review evidence still in checkout"
        assert get_checkout(successor_conn, successor) == moved
        assert get_checkout(conn, task) == moved
        with pytest.raises(ValueError, match="owner"):
            set_checkout_disposition(conn, task, expected_revision=moved.revision,
                                     physical="trash", source="retire", reason="Stale owner")
        assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


def test_native_resolution_records_and_reuses_one_actual_checkout(checkout_board):
    from hermes_cli.kanban_db_workspace import get_checkout, resolve_task_checkout
    repo, _existing, conn, _task = checkout_board
    task = kb.create_task(conn, title="native", workspace_kind="worktree", workspace_path=str(repo))
    claimed = kb.claim_task(conn, task)
    checkout, branch = resolve_task_checkout(conn, claimed)
    assert branch == f"wt/{task}"
    assert get_checkout(conn, task).path == str(checkout)
    assert resolve_task_checkout(conn, claimed) == (checkout, branch)


def test_execution_scratch_cannot_delete_nested_adopted_checkout(checkout_board):
    from hermes_cli.kanban_db_workspace import adopt_checkout
    repo, _existing, conn, task = checkout_board
    scratch = resolve_workspace(kb.get_task(conn, task))
    checkout = scratch / "actual-source"
    git(repo, "worktree", "add", "-b", "wt/nested", str(checkout))
    set_workspace_path(conn, task, scratch)
    adopt_checkout(conn, task, checkout)
    (scratch / "evidence.txt").write_text("task evidence\n")
    assert kb.complete_task(conn, task, result="Accepted", fire_lifecycle_hook=False)
    assert checkout.is_dir()
    assert (scratch / "evidence.txt").read_text() == "task evidence\n"


def test_disposition_does_not_clear_omitted_holds(checkout_board):
    from hermes_cli.kanban_db_workspace import adopt_checkout, set_checkout_disposition
    _repo, checkout, conn, task = checkout_board
    record = adopt_checkout(conn, task, checkout)
    record = set_checkout_disposition(conn, task, expected_revision=record.revision,
                                     physical="retain", source="retain", reason="Review pending",
                                     source_hold="Keep source evidence", physical_hold="Reviewer owns files")
    record = set_checkout_disposition(conn, task, expected_revision=record.revision,
                                     physical="trash", source="retain", reason="Requested after completion")
    assert record.source_hold == "Keep source evidence"
    assert record.physical_hold == "Reviewer owns files"


def test_unmapped_scratch_completion_has_no_checkout_disposition(checkout_board):
    _repo, _checkout, conn, task = checkout_board
    assert kb.complete_task(conn, task, result="Accepted", fire_lifecycle_hook=False)
    assert kb.get_task(conn, task).status == "done"
    assert not any(e.kind == "checkout_disposition" for e in kb.list_events(conn, task))


def test_corrupt_mapped_custody_does_not_rollback_native_completion(checkout_board):
    from hermes_cli.kanban_db_workspace import adopt_checkout
    repo, checkout, conn, task = checkout_board
    record = adopt_checkout(conn, task, checkout)
    (repo / ".git" / "hermes-worktree-lifecycle.json").write_text("{broken")
    assert kb.complete_task(conn, task, result="Accepted", fire_lifecycle_hook=False)
    assert not conn.in_transaction
    with connect(Path(record.owner.db)) as reader:
        assert kb.get_task(reader, task).status == "done"
    event = [e for e in kb.list_events(conn, task) if e.kind == "checkout_disposition"][-1]
    assert event.payload["physical"] == "retain"
    assert event.payload["path"] == str(checkout)
    assert event.payload["error"]


def test_orphan_reaper_skips_only_the_held_branch_of_a_batch(checkout_board):
    """``branch -D`` takes a batch; the custody guard refuses a batch naming a held branch, so the
    reaper drops held branches one by one and still deletes the rest."""
    from dataclasses import replace

    from hermes_cli import worktree_ops
    from hermes_cli.kanban_db_workspace import adopt_checkout
    from hermes_cli.worktree_registry import lifecycle_common, save_checkout_records

    repo, checkout, conn, task = checkout_board
    record = adopt_checkout(conn, task, checkout)
    for name in ("pr-1", "pr-2", "pr-3"):
        git(repo, "branch", name)
    # A trashed checkout whose source branch custody still retains: the branch has no worktree.
    save_checkout_records(lifecycle_common(repo), {record.path: replace(
        record, branch="refs/heads/pr-2", state="trashed", source="retain")})

    worktree_ops._prune_orphaned_branches(str(repo), max_age_hours=0)

    left = set(git(repo, "branch", "--format=%(refname:short)").split())
    assert "pr-2" in left
    assert not {"pr-1", "pr-3"} & left


def _ops_git(repo, args):
    from hermes_cli._subprocess_compat import workspace_git
    from hermes_cli.worktree_ops import _git
    git_bin, env = workspace_git(repo)
    return _git(args, str(repo), env=env, executable=git_bin)


def _gc_git(repo, args):
    from hermes_cli.worktree_gc import _git
    return _git(args, str(repo))


def _board_git(repo, args):
    from hermes_cli.kanban_db_workspace import _git
    return _git(Path(repo), *args, timeout=30)


@pytest.mark.parametrize("run", [_ops_git, _gc_git, _board_git], ids=["worktree_ops", "worktree_gc", "kanban"])
@pytest.mark.parametrize("args", [("worktree", "remove", "--force", "{checkout}"),
                                  ("worktree", "unlock", "{checkout}"),
                                  ("branch", "-D", "wt/feature")], ids=["remove", "unlock", "branch-delete"])
def test_older_cleaners_cannot_mutate_a_held_checkout(checkout_board, run, args):
    from hermes_cli.kanban_db_workspace import adopt_checkout

    repo, checkout, conn, task = checkout_board
    adopt_checkout(conn, task, checkout)
    result = run(repo, [a.replace("{checkout}", str(checkout)) for a in args])
    assert result.returncode != 0
    assert task in result.stderr
    assert checkout.exists()
    assert "locked hermes lifecycle " in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "rev-parse", "--verify", "refs/heads/wt/feature")
