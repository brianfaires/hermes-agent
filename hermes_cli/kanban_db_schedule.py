"""Atomic scheduling and in-place parked-reason refreshes."""
from __future__ import annotations

import json
import sqlite3


def schedule_task(
    conn: sqlite3.Connection, task_id: str, *, reason: str | None = None,
    expected_run_id: int | None = None, comment_author: str | None = None,
) -> bool:
    """Refreshes preserve the parked attempt; identical reasons are no-ops."""
    from hermes_cli import kanban_db as kb

    with kb.write_txn(conn):
        task = kb.get_task(conn, task_id)
        if task is None or (expected_run_id is not None
                            and task.current_run_id != int(expected_run_id)):
            return False
        if task.status == "scheduled":
            # Refreshing a reason must never reclaim a conflicting live claim.
            if any((task.current_run_id, task.claim_lock, task.claim_expires, task.worker_pid)):
                return False
            parked = conn.execute(
                "SELECT run_id, payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' "
                "ORDER BY id DESC LIMIT 1", (task_id,),
            ).fetchone()
            if parked and json.loads(parked["payload"] or "{}").get("reason") == reason:
                return True
            run_id = parked["run_id"] if parked else None
        else:
            if task.status not in ("todo", "ready", "running", "blocked"):
                return False
            conn.execute(
                "UPDATE tasks SET status = 'scheduled', claim_lock = NULL, "
                "claim_expires = NULL, worker_pid = NULL WHERE id = ?", (task_id,),
            )
            run_id = kb._end_or_synthesize_run(
                conn, task_id, outcome="scheduled", status="scheduled", summary=reason,
                synthesize=bool(reason),
            )
        kb._append_event(conn, task_id, "scheduled", {"reason": reason}, run_id=run_id)
        if reason and comment_author is not None:
            kb.add_comment(conn, task_id, comment_author, f"SCHEDULED: {reason}")
        return True


def _release_at(reason: str | None) -> float | None:
    """Epoch release time from a parked reason, or ``None``.

    Two forms: a JSON object reason with an ISO-8601 ``release_at`` (the form
    Rook's orphan check reads) or a ``SCHEDULED_UNTIL=<ISO-8601>`` token
    (the ``kanban_schedule`` schema's documented marker). Timestamps without
    a UTC offset are ignored rather than guessed.
    """
    from datetime import datetime

    if not reason:
        return None
    value = None
    try:
        parsed = json.loads(reason)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        value = parsed.get("release_at")
    else:
        for token in reason.split():
            if token.startswith("SCHEDULED_UNTIL="):
                value = token.split("=", 1)[1]
                break
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    return at.timestamp() if at.utcoffset() is not None else None


def release_due_scheduled(conn: sqlite3.Connection, *, now: float | None = None) -> list[str]:
    """Return ``scheduled`` cards whose stated release time has passed to work.

    Fenced on the parked run, so a card re-parked or held since is left alone.
    """
    import time

    from hermes_cli import kanban_db as kb

    now = time.time() if now is None else now
    released: list[str] = []
    rows = conn.execute(
        "SELECT t.id, e.run_id, e.payload FROM tasks t "
        "JOIN task_events e ON e.id = (SELECT MAX(id) FROM task_events "
        "WHERE task_id = t.id AND kind = 'scheduled') "
        "WHERE t.status = 'scheduled'"
    ).fetchall()
    for row in rows:
        if row["run_id"] is None:
            continue
        reason = json.loads(row["payload"] or "{}").get("reason")
        at = _release_at(reason)
        if at is None or at > now:
            continue
        if kb.unblock_task(
            conn, row["id"], expected_scheduled_run_id=int(row["run_id"]),
            note="Released: its scheduled release time passed.",
        ):
            released.append(row["id"])
    return released
