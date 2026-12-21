"""Releasing a ``triage`` card as-is (fork): the exit that ``specify``, which rewrites the card, is
not. Reached from ``hermes kanban unblock --reason`` and the ``kanban_unblock`` tool.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Callable, Optional


def release_triage_task(
    conn: sqlite3.Connection, task_id: str, *, actor: str, reason: str,
) -> Optional[str]:
    """Operator release ``triage`` -> ``ready`` (``review`` for a reviewer-lane
    card, ``todo`` while a parent is open) with title/body/assignee untouched.
    ``reason`` is required: it lands on the event and
    as an ``actor``-authored comment the next worker sees. Returns the landing
    status, or None when the task is not in triage.

    Records an ``unblocked`` event (``from_status: 'triage'``) so every consumer
    of deliberate re-queues — the respawn guard's one-continuation grant, the
    sticky-block check in ``recompute_ready``, notifiers — treats it as one.
    Like ``unblock_task``, ``block_kind``/``block_recurrences`` survive: a
    same-cause re-block returns the card straight to triage. Entry into triage
    (block-loop routing, ``create --triage``) is unchanged.
    """
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a reason is required to release a task from triage")
    actor = (actor or "").strip() or "operator"
    now = int(time.time())
    with _kb.write_txn(conn):
        _kb._reclaim_dangling_run(
            conn, task_id, statuses=("triage",), now=now,
            note="invariant recovery on triage release",
        )
        # Same landing rule as unblock_task: a reviewer-lane card that looped into
        # triage (block_loop_detected.source_status == 'review') returns to review,
        # never to 'ready' where its reviewer assignee would run as implementer.
        resume_status = _kb._resume_status_from_events(conn, task_id)
        landing_status = _kb._landing_status_after_parents(conn, task_id)
        new_status = (
            "review" if landing_status == "ready" and resume_status == "review" else landing_status
        )
        cur = conn.execute(
            "UPDATE tasks SET status = ?, current_run_id = NULL, "
            "claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, worker_started_at = NULL, "
            "consecutive_failures = 0, last_failure_error = NULL "
            "WHERE id = ? AND status = 'triage'", (new_status, task_id),
        )
        if cur.rowcount != 1:
            return None
        # Comment (+ its ``commented`` event) precedes ``unblocked``: the respawn
        # guard bounds a same-second PR link in the reason by that event id.
        body = f"RELEASED FROM TRIAGE ({new_status}): {reason}"
        _kb._insert_comment(conn, task_id, actor, body, now)
        _kb._append_event(conn, task_id, "commented", {"author": actor, "len": len(body)})
        _kb._append_event(
            conn, task_id, "unblocked",
            {"from_status": "triage", "status": new_status, "resume_status": resume_status,
             "actor": actor, "reason": reason},
        )
    return new_status


def releasing_triage(
    conn: sqlite3.Connection, unblock: Callable[[str], bool], *, actor: Optional[str], reason: Optional[str],
) -> tuple[Callable[[str], bool], dict[str, str]]:
    """``hermes kanban unblock``'s per-card op with triage cards released as-is instead of refused,
    only with a reason, since triage exists to make a human look first. Returns the op and the
    result line it noted for each triage card."""
    said: dict[str, str] = {}

    def op(tid: str) -> bool:
        task = _kb.get_task(conn, tid)
        if task is None or task.status != "triage":
            return unblock(tid)
        if not reason:
            said[tid] = (f"cannot unblock {tid}: it is in triage; pass --reason to release it "
                         f"as-is (or `kanban specify` to rewrite it first)")
            return False
        landed = release_triage_task(conn, tid, actor=actor or "", reason=reason)
        if landed:
            said[tid] = f"Released {tid} from triage → {landed}: {reason}"
        return bool(landed)

    return op, said


from hermes_cli import kanban_db as _kb
