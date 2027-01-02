"""The user's answer to a staged skill write reaches the Kanban cards waiting on it (fork).

``/skills approve`` and ``/skills reject`` (the buttons of a locked-skill request run them) record the
answer as a comment on the card that staged the write. A card that waits only on such answers says so
in its block reason, on a line of its own: ``Resumes on tap: <id>[, <id>...]``. Once every id on that
line is answered it continues by itself. A blocked card without the line also waits on something else,
so it keeps the comment and stays blocked.

Resuming a card approves nothing: the lock and the content hash decide what is applied, before this
runs. So a wrong ``requested_by`` (the pending store is agent-writable) at worst puts a comment on
another card, and only a card that named the id itself is resumed.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, NamedTuple, Optional

logger = logging.getLogger(__name__)

WAIT_LINE = "Resumes on tap:"
_WAIT_RE = re.compile(r"resumes on tap:(.*)", re.IGNORECASE)
_ID_RE = re.compile(r"(?<![0-9a-z_])[0-9a-f]{8}(?![0-9a-z_])")
_TASK_ID = re.compile(r"t_[0-9a-f]{4,32}")
_AUTHOR = "system"
_DETAIL_MAX = 1500


class Told(NamedTuple):
    """Where an answer went: the card that staged the write (None: no card did), whether the board
    took it, and how many waiting cards it resumed."""
    card: Optional[str]
    saved: bool = False
    resumed: int = 0


def waited_ids(reason: Any) -> list[str]:
    """The skill requests a block *reason* says its card waits on, and on nothing else."""
    return sorted({pid for line in _WAIT_RE.findall(str(reason or "")) for pid in _ID_RE.findall(line)})


def _answered(conn, pid: str) -> bool:
    return conn.execute("SELECT 1 FROM task_comments WHERE author = ? AND substr(body, 1, ?) = ? LIMIT 1",
                        (_AUTHOR, len(head := f"Skill request {pid} answered:"), head)).fetchone() is not None


def _waiting_on(conn, task_id: str) -> list[str]:
    """``waited_ids`` of *task_id*'s current block; [] when it is not blocked on the user."""
    from hermes_cli import kanban_db as kb
    task = kb.get_task(conn, task_id)
    if task is None or task.status != "blocked" or task.block_kind != "needs_input":
        return []
    event = kb._latest_event(conn, task_id, "blocked")
    return waited_ids(json.loads(event["payload"] or "{}").get("reason")) if event else []


def _forget_block_loop(conn, task_id: str) -> None:
    """A new request, or the user's answer to one, is progress: the next block is not a loop."""
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET block_recurrences = 0 WHERE id = ?", (task_id,))


def _resume(conn, task_id: str, ids: list[str]) -> bool:
    from hermes_cli import kanban_db as kb
    return kb.unblock_task(conn, task_id, note=(
        f"Resumed: every skill request this card waited on is answered ({', '.join(ids)}). Check what is live "
        "and continue; don't ask the user to confirm an answer."))


def before_block(conn, task_id: str, reason: str) -> None:
    """Waiting on a request the user has not answered yet is never a block loop, so it reaches them
    instead of triage. Asking again about answered ones still counts as one."""
    if any(not _answered(conn, pid) for pid in waited_ids(reason)):
        _forget_block_loop(conn, task_id)


def after_block(conn, task_id: str) -> bool:
    """Resume a card whose requests were all answered before it finished blocking."""
    ids = _waiting_on(conn, task_id)
    return bool(ids) and all(_answered(conn, pid) for pid in ids) and _resume(conn, task_id, ids)


def record_answer(rec: dict, answer: str, *, detail: str = "", pending: bool = False) -> Told:
    """Comment *answer* on the card that staged *rec* and resume the cards that waited only on it.
    *pending*: the write was approved but failed and is still staged, so it is the agent's turn; its
    card resumes now, but a later block on the same id waits again."""
    req = rec.get("requested_by")
    req = req if isinstance(req, dict) else {}
    task, board = req.get("kanban_task"), req.get("kanban_board")
    if not (isinstance(task, str) and _TASK_ID.fullmatch(task)):
        return Told(None)
    board = board if isinstance(board, str) and board else None
    pid = rec["id"]
    if len(detail) > _DETAIL_MAX:
        detail = detail[:_DETAIL_MAX] + "\n… (truncated; full text in the gateway log)"
    body = (f"Skill request {pid} {'not applied' if pending else 'answered'}: {answer}\n\n{rec.get('summary', '')}"
            + (f"\n\n```\n{detail}\n```" if detail else ""))
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        if board and not kb.board_exists(board):
            raise ValueError(f"no board {board!r}")
        with connect_closing(board=board) as conn:
            kb.add_comment(conn, task, _AUTHOR, body)
            resumed = 0
            blocked = conn.execute("SELECT id FROM tasks WHERE status = 'blocked' AND block_kind = 'needs_input'")
            for card in [row["id"] for row in blocked.fetchall()]:
                ids = _waiting_on(conn, card)
                if pid in ids and all(other == pid or _answered(conn, other) for other in ids):
                    _forget_block_loop(conn, card)
                    resumed += _resume(conn, card, ids)
        return Told(task, True, resumed)
    except Exception:
        logger.warning("Could not report skill request %s to Kanban card %s", pid, task, exc_info=True)
        return Told(task)
