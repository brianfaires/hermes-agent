"""A worker that detaches HEAD in its dispatcher worktree must not strand the card's respawn.

Workers ran ``git checkout --detach`` in ``<repo>/.worktrees/<task>`` to move ``wt/<task>`` into a
second checkout. The branch was later deleted, and every respawn then failed on
``git symbolic-ref HEAD`` until the card gave up (t_bdf2352f: clean tree; t_3bbede0f: tree with
uncommitted edits).
"""

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_db_workspace import resolve_task_checkout


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def detached(checkout) -> bool:
    return subprocess.run(["git", "-C", str(checkout), "symbolic-ref", "-q", "HEAD"],
                          capture_output=True, check=False).returncode == 1


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "boards"))
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: None)  # any assignee is spawnable
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "tracked.txt").write_text("base\n")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "fixture")
    with connect(tmp_path / "board.db") as conn:
        yield repo, conn


def dispatch(conn, spawned):
    return kbd.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(Path(ws)))


def first_run(conn, repo):
    """Dispatch a worktree card once, so custody records its dispatcher checkout."""
    task = kb.create_task(conn, title="feature", assignee="coder", workspace_kind="worktree",
                          workspace_path=str(repo))
    spawned = []
    res = dispatch(conn, spawned)
    assert spawned == [repo / ".worktrees" / task], (res, kb.list_events(conn, task))
    return task, spawned[0], spawned


def claim(conn, task):
    assert kb.reclaim_task(conn, task, reason="worker exited")
    claimed = kb.claim_task(conn, task)
    assert claimed is not None
    return claimed


def respawn(conn, task, spawned):
    assert kb.reclaim_task(conn, task, reason="worker exited")
    dispatch(conn, spawned)


@pytest.mark.parametrize("dirty", [False, True], ids=["t_bdf2352f-clean", "t_3bbede0f-uncommitted-edits"])
def test_respawn_recreates_a_deleted_branch_at_the_detached_head(board, dirty):
    repo, conn = board
    task, checkout, spawned = first_run(conn, repo)
    head = git(checkout, "rev-parse", "HEAD")
    # What the workers did: detach to free wt/<task>, then the moved branch was deleted.
    git(checkout, "checkout", "--detach")
    git(repo, "branch", "-D", f"wt/{task}")
    if dirty:
        (checkout / "tracked.txt").write_text("uncommitted edit\n")
        (checkout / "new.txt").write_text("untracked\n")

    respawn(conn, task, spawned)

    assert spawned == [checkout, checkout]
    row, run = kb.get_task(conn, task), kb.latest_run(conn, task)
    assert row is not None and run is not None
    assert (row.status, run.outcome) == ("running", None)
    assert git(checkout, "branch", "--show-current") == f"wt/{task}"
    assert git(checkout, "rev-parse", "HEAD") == head
    if dirty:
        assert (checkout / "tracked.txt").read_text() == "uncommitted edit\n"
        assert (checkout / "new.txt").read_text() == "untracked\n"
    event = [e for e in kb.list_events(conn, task) if e.kind == "checkout_reattached"][-1]
    assert event.payload == {"path": str(checkout), "branch": f"refs/heads/wt/{task}",
                             "detached_head": head, "repair": "recreated at HEAD"}

    # Attached again: a later respawn changes nothing and records no further repair.
    respawn(conn, task, spawned)
    assert len(spawned) == 3
    assert len([e for e in kb.list_events(conn, task) if e.kind == "checkout_reattached"]) == 1


def test_respawn_reattaches_a_branch_still_at_head(board):
    repo, conn = board
    task, checkout, spawned = first_run(conn, repo)
    git(checkout, "checkout", "--detach")
    (checkout / "tracked.txt").write_text("uncommitted edit\n")

    respawn(conn, task, spawned)

    assert len(spawned) == 2
    assert git(checkout, "branch", "--show-current") == f"wt/{task}"
    assert (checkout / "tracked.txt").read_text() == "uncommitted edit\n"


def test_respawn_switches_a_clean_checkout_to_the_advanced_branch(board, tmp_path):
    repo, conn = board
    task, checkout, spawned = first_run(conn, repo)
    git(checkout, "checkout", "--detach")
    # The worker committed on wt/<task> in its own checkout, then removed that checkout.
    elsewhere = tmp_path / "elsewhere"
    git(repo, "worktree", "add", str(elsewhere), f"wt/{task}")
    (elsewhere / "tracked.txt").write_text("committed elsewhere\n")
    git(elsewhere, "commit", "-am", "work")
    git(repo, "worktree", "remove", str(elsewhere))

    respawn(conn, task, spawned)

    assert len(spawned) == 2
    assert git(checkout, "branch", "--show-current") == f"wt/{task}"
    assert (checkout / "tracked.txt").read_text() == "committed elsewhere\n"


def test_respawn_refuses_a_branch_checked_out_elsewhere(board, tmp_path):
    repo, conn = board
    task, checkout, _spawned = first_run(conn, repo)
    git(checkout, "checkout", "--detach")
    elsewhere = tmp_path / "elsewhere"
    git(repo, "worktree", "add", str(elsewhere), f"wt/{task}")
    claimed = claim(conn, task)

    with pytest.raises(ValueError, match=f"could not return to wt/{task}"):
        resolve_task_checkout(conn, claimed)
    assert detached(checkout)
    assert git(elsewhere, "branch", "--show-current") == f"wt/{task}"


def test_respawn_refuses_to_orphan_commits_made_on_the_detached_head(board):
    repo, conn = board
    task, checkout, _spawned = first_run(conn, repo)
    git(checkout, "checkout", "--detach")
    (checkout / "tracked.txt").write_text("committed while detached\n")
    git(checkout, "commit", "-am", "detached work")
    head = git(checkout, "rev-parse", "HEAD")
    claimed = claim(conn, task)

    with pytest.raises(ValueError, match="commits that are not on"):
        resolve_task_checkout(conn, claimed)
    assert detached(checkout)
    assert git(checkout, "rev-parse", "HEAD") == head


def test_respawn_refuses_to_carry_uncommitted_edits_onto_a_moved_branch(board, tmp_path):
    repo, conn = board
    task, checkout, _spawned = first_run(conn, repo)
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "checkout", "--detach")
    elsewhere = tmp_path / "elsewhere"
    git(repo, "worktree", "add", str(elsewhere), f"wt/{task}")
    (elsewhere / "other.txt").write_text("committed elsewhere\n")
    git(elsewhere, "add", "other.txt")
    git(elsewhere, "commit", "-m", "work")
    git(repo, "worktree", "remove", str(elsewhere))
    (checkout / "tracked.txt").write_text("uncommitted edit\n")
    claimed = claim(conn, task)

    with pytest.raises(ValueError, match="uncommitted changes"):
        resolve_task_checkout(conn, claimed)
    assert detached(checkout)
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (checkout / "tracked.txt").read_text() == "uncommitted edit\n"
