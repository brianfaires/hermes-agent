"""Regression tests for #21582 — per-profile concurrency cap in dispatcher.

When ``kanban.max_in_progress_per_profile`` is set, no single profile
gets more than N workers running at once even if the global
``max_in_progress`` cap would allow it. Prevents one profile's local
model / API quota / browser pool from being overwhelmed by a fan-out.
"""
from __future__ import annotations

import os
import tempfile
import time

import pytest


@pytest.fixture()
def isolated_kanban_home_with_profiles(monkeypatch):
    """Spin up a fresh HERMES_HOME with kanban DB + alpha/beta profiles."""
    test_home = tempfile.mkdtemp(prefix="kanban_per_profile_cap_test_")
    for prof in ("alpha", "beta", "default"):
        os.makedirs(os.path.join(test_home, "profiles", prof), exist_ok=True)
        with open(os.path.join(test_home, "profiles", prof, "config.yaml"), "w") as fh:
            fh.write("{}\n")  # identity marker: a bare dir is not a profile
    monkeypatch.setenv("HERMES_HOME", test_home)
    from hermes_cli import kanban_db
    yield kanban_db


def _fake_spawn(*args, **kwargs):
    return 12345




def test_cap_2_balances_two_profiles(isolated_kanban_home_with_profiles):
    """With cap=2: 2 alpha + 2 beta dispatched; remaining 3 alpha + 1 beta
    deferred to skipped_per_profile_capped."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(5):
            kb.create_task(conn, title=f"a{i}", assignee="alpha")
        for i in range(3):
            kb.create_task(conn, title=f"b{i}", assignee="beta")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=True,
            max_in_progress_per_profile=2,
        )
    spawn_assignees = [s[1] for s in res.spawned]
    capped_assignees = [c[1] for c in res.skipped_per_profile_capped]
    assert spawn_assignees.count("alpha") == 2
    assert spawn_assignees.count("beta") == 2
    assert capped_assignees.count("alpha") == 3
    assert capped_assignees.count("beta") == 1




def test_capped_tasks_dispatched_on_subsequent_tick(isolated_kanban_home_with_profiles):
    """A task deferred this tick because its profile was at cap should be
    eligible for dispatch on the next tick (after running tasks complete).
    This verifies the cap is per-tick state, not a permanent block."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        [kb.create_task(conn, title=f"a{i}", assignee="alpha") for i in range(3)]

    # First tick: cap=1, only 1 alpha dispatched
    with kbc.connect_closing() as conn:
        res1 = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    assert len(res1.spawned) == 1
    assert len(res1.skipped_per_profile_capped) == 2

    # Simulate the running task completing — set it back to done so the
    # 'running' count drops
    spawned_id = res1.spawned[0][0]
    with kbc.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status = 'done', claim_lock = NULL WHERE id = ?",
                (spawned_id,),
            )

    # Second tick: 1 more alpha should now dispatch
    with kbc.connect_closing() as conn:
        res2 = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    assert len(res2.spawned) == 1
    assert len(res2.skipped_per_profile_capped) == 1
    assert res2.spawned[0][0] != spawned_id  # different task this time


# ---------------------------------------------------------------------------
# One profile's Ready and Review cards share its free slots by priority
# ---------------------------------------------------------------------------


def _dispatch_ready_against_review(kb, *, ready: int, review: int, spawn_fn=_fake_spawn, prepare=None):
    """Cap 2, one alpha worker running: one free slot, one card in each lane.

    Returns ``(names of the cards spawned, dispatch result)``."""
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        busy = kb.create_task(conn, title="busy", assignee="alpha")
        assert kb.claim_task(conn, busy) is not None
        ids = {
            kb.create_task(conn, title="ready", assignee="alpha", priority=ready): "ready",
            kb.create_task(conn, title="review", assignee="alpha", priority=review): "review",
        }
        review_id = next(tid for tid, name in ids.items() if name == "review")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review_id,))
        if prepare is not None:
            prepare(kb, conn, review_id)
        res = kbd.dispatch_once(conn, spawn_fn=spawn_fn, max_in_progress_per_profile=2)
    return [ids[s[0]] for s in res.spawned], res


@pytest.mark.parametrize(
    ("ready", "review", "winner"),
    [(40, 150, "review"), (50, 50, "review"), (150, 40, "ready")],
)
def test_free_slot_goes_to_the_higher_priority_lane(
    isolated_kanban_home_with_profiles, ready, review, winner,
):
    spawned, res = _dispatch_ready_against_review(
        isolated_kanban_home_with_profiles, ready=ready, review=review)
    assert spawned == [winner]
    assert [(assignee, running) for _, assignee, running in res.skipped_per_profile_capped] == [("alpha", 2)]


def _rate_limit(kb, conn, review_id):
    """Latest run rate-limited just now: the respawn guard refuses the card."""
    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, started_at, ended_at) "
            "VALUES (?, 'alpha', 'rate_limited', 'rate_limited', ?, ?)", (review_id, now, now))


def test_guarded_review_leaves_the_slot_to_ready(isolated_kanban_home_with_profiles):
    spawned, _ = _dispatch_ready_against_review(
        isolated_kanban_home_with_profiles, ready=40, review=150, prepare=_rate_limit)
    assert spawned == ["ready"]


def test_review_that_fails_to_spawn_gives_the_slot_back_to_ready(isolated_kanban_home_with_profiles):
    attempts = []

    def spawn(task, workspace, board=None):
        attempts.append(task.title)
        if task.title == "review":
            raise RuntimeError("no worker for you")
        return 12345

    spawned, _ = _dispatch_ready_against_review(
        isolated_kanban_home_with_profiles, ready=40, review=150, spawn_fn=spawn)
    assert attempts == ["review", "ready"]
    assert spawned == ["ready"]


def test_lower_priority_ready_still_runs_when_slots_cover_both(isolated_kanban_home_with_profiles):
    """Two free slots, one review: the review holds one of them, not both."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        ready = [kb.create_task(conn, title=f"r{i}", assignee="alpha", priority=40 - i) for i in range(2)]
        review = kb.create_task(conn, title="review", assignee="alpha", priority=150)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review,))
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn, max_in_progress_per_profile=2)
    assert {s[0] for s in res.spawned} == {ready[0], review}
