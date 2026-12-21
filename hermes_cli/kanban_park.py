"""Parked cards after the park (fork): Rook's JSON ``release_at`` deadline, refreshing a park in
place, the fence a CI observer uses to resume exactly the park it watched, and which park is pinged. The park itself and
its timer are ``kanban_db_schedule``'s, and like it this reaches ``kanban_db`` late-bound
(import-cycle breaking).
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from typing import Optional


def json_release_at(reason: Optional[str]) -> Optional[int]:
    """Epoch of a JSON-object reason's ``release_at``, or ``None``.

    An input alias for the deadline: Rook's orphan check writes parks in this
    form and reads them back with the same rule, an ISO-8601 instant with a
    time and a UTC offset. Anything else (naive, date-only, prose) is not a
    timer there, so it arms none here and is not an error; Rook follows those
    parks up itself."""
    try:
        parsed = json.loads(reason or "")
    except ValueError:
        return None
    value = parsed.get("release_at") if isinstance(parsed, dict) else None
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    if stamp.utcoffset() is None:
        return None
    return int(stamp.timestamp())


def record_park(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str], deadline: Optional[int],
    run_id: Optional[int], comment_author: Optional[str],
) -> None:
    """The ``scheduled`` event and, for a CLI park, its ``SCHEDULED:`` comment,
    in the caller's write txn so a failed write leaves no partial park."""
    from hermes_cli import kanban_db as _kb
    extra = {"scheduled_until": deadline} if deadline is not None else {}
    _kb._append_event(conn, task_id, "scheduled", {"reason": reason, **extra}, run_id=run_id)
    if reason and comment_author is not None:
        _kb.add_comment(conn, task_id, comment_author, f"SCHEDULED: {reason}")


def refresh_park(
    conn: sqlite3.Connection, task_id: str, *, reason: Optional[str], deadline: Optional[int],
    expected_run_id: Optional[int], comment_author: Optional[str],
) -> bool:
    """Re-state an already-``scheduled`` task's reason and deadline in place:
    no new attempt, and the new event keeps the parked run id so a fenced
    resume (``scheduled_park_matches``) still finds the park it watched. An
    identical reason and deadline, or a re-park stating neither (a dashboard
    drag), is a no-op success: it must not disarm the park's timer."""
    from hermes_cli import kanban_db as _kb
    row = conn.execute(
        "SELECT current_run_id, claim_lock, claim_expires, worker_pid, scheduled_until "
        "FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    # A park owns no attempt: a worker fence can no longer match, and any claim
    # state is a conflicting live claim a refresh must never reclaim.
    if expected_run_id is not None or any(
            row[col] is not None for col in ("current_run_id", "claim_lock", "claim_expires", "worker_pid")):
        return False
    if not reason and deadline is None:
        return True
    parked = conn.execute(
        "SELECT run_id, payload FROM task_events WHERE task_id = ? AND kind = 'scheduled' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    parked_reason = _kb._json_dict(parked["payload"]).get("reason") if parked is not None else None
    if not reason and parked_reason:
        # A deadline-only refresh (``--until`` alone) keeps the stated reason:
        # Rook's orphan check and kanban-ci-wait read it off the latest park.
        reason, comment_author = parked_reason, None
    if parked is not None and parked_reason == reason and row["scheduled_until"] == deadline:
        return True
    conn.execute("UPDATE tasks SET scheduled_until = ? WHERE id = ?", (deadline, task_id))
    record_park(conn, task_id, reason=reason, deadline=deadline,
                run_id=parked["run_id"] if parked is not None else None, comment_author=comment_author)
    return True


def scheduled_park_matches(conn: sqlite3.Connection, task_id: str, expected_run_id: int) -> bool:
    """Whether an external result watching park ``expected_run_id`` may release ``task_id``: the
    card is still ``scheduled``, carries no operator hold (sticky block), and that park is its
    latest. A stale waiter must never release a re-parked, held, live or completed card."""
    from hermes_cli import kanban_db as _kb
    parked = conn.execute(
        "SELECT run_id FROM task_events WHERE task_id = ? AND kind = 'scheduled' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    return (
        _kb._task_status(conn, task_id) == "scheduled"
        and not _kb._has_sticky_block(conn, task_id)
        and parked is not None and parked[0] == int(expected_run_id)
    )


def park_already_pinged(conn: sqlite3.Connection, sub: dict, events: list) -> bool:
    """True when this subscription was already pinged about an earlier park of the task.

    A card parked over and over (CI or release waits) would otherwise send the same
    "parked" ping each time; only the first is shown. The wake is unaffected.
    """
    last_ping = int(sub.get("last_ping_event_id") or 0)
    if not last_ping or not any(ev.kind == "scheduled" for ev in events):
        return False
    row = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'scheduled' AND id <= ? LIMIT 1",
        (sub["task_id"], last_ping),
    ).fetchone()
    return row is not None
