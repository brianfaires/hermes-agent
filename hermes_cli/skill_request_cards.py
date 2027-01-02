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
_MARKUP_RE = re.compile(r"[*_`]|^[\s#•-]*(?:\d+[.)]\s)?")
_WAIT_RE = re.compile(r"resumes on tap\s*:\s*([0-9a-f]{8}(?:(?:\s*,\s*|\s+)(?:and\s+)?[0-9a-f]{8})*)\.?", re.IGNORECASE)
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
    found = (_WAIT_RE.fullmatch(line) for line in _lines(reason))
    return sorted({pid for m in found if m for pid in re.findall(r"[0-9a-f]{8}", m[1].lower())})


def _lines(reason: Any) -> list[str]:
    return [_MARKUP_RE.sub("", line).strip() for line in str(reason or "").splitlines()]


def unreadable_line(reason: Any) -> str:
    """Why *reason* mentions the wait line without being one, or "": ignored, it would leave the card
    stuck after the tap; obeyed, it could resume a card that needs more than the tap."""
    bad = [x for x in _lines(reason) if re.search(r"resumes on tap\s*:", x, re.IGNORECASE) and not _WAIT_RE.fullmatch(x)]
    return (f"can't tell what this card waits on from {bad[0]!r}. If the tap is all it waits on, put '{WAIT_LINE} <id>' "
            "on a line of its own, with only the 8-character request ids, comma-separated. If it needs anything else "
            "from the user, leave those words out.") if bad else ""


def _answer(conn, pid: str, card: Optional[str] = None) -> Optional[str]:
    """The comment that records *pid*'s answer, on *card* or on any card; None while it is unanswered."""
    head = f"Skill request {pid} answered:"
    row = conn.execute("SELECT body FROM task_comments WHERE author = ? AND substr(body, 1, ?) = ? "
                       "AND (? IS NULL OR task_id = ?) LIMIT 1", (_AUTHOR, len(head), head, card, card)).fetchone()
    return row["body"] if row else None


def _waiting_on(conn, task_id: str) -> list[str]:
    """``waited_ids`` of *task_id*'s current block; [] when it is not blocked on the user."""
    from hermes_cli import kanban_db as kb
    task = kb.get_task(conn, task_id)
    if task is None or task.status != "blocked" or task.block_kind != "needs_input":
        return []
    # A card parked some other way since (the failure breaker) keeps block_kind and its old reason.
    event = conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN "
                         "('blocked', 'unblocked', 'claimed') ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    return waited_ids(_reason(event)) if event and event["kind"] == "blocked" else []


def _reason(event) -> Any:
    return json.loads(event["payload"] or "{}").get("reason")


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


def before_block(conn, task_id: str, reason: str) -> bool:
    """Whether *reason* waits on a request this card has not blocked on before. That is never a block
    loop, so it reaches the user instead of triage; blocking again on the same ones still counts."""
    events = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind IN "
                          "('blocked', 'block_loop_detected')", (task_id,)).fetchall()
    new = bool(set(waited_ids(reason)).difference(*(waited_ids(_reason(event)) for event in events)))
    if new:
        _forget_block_loop(conn, task_id)
    return new


def after_block(conn, task_id: str, *, new: bool) -> bool:
    """Bring the card the answers that came before it finished blocking, and resume it when that is
    all of them. *new*: ``before_block``'s result. The block itself stands whatever fails here."""
    try:
        return _resume_if_answered(conn, task_id, new=new)
    except Exception:
        logger.warning("Could not check %s for answers that came before its block", task_id, exc_info=True)
        return False


def _resume_if_answered(conn, task_id: str, *, new: bool) -> bool:
    from hermes_cli import kanban_db as kb
    ids = _waiting_on(conn, task_id)
    answers = {pid: body for pid in ids if (body := _answer(conn, pid))}
    for pid, body in answers.items():
        if not _answer(conn, pid, task_id):
            kb.add_comment(conn, task_id, _AUTHOR, body)
    if not ids or len(answers) < len(ids):
        return False
    if new:
        _forget_block_loop(conn, task_id)
    return _resume(conn, task_id, ids)


def record_answer(rec: dict, answer: str, *, detail: str = "", pending: bool = False) -> Told:
    """Comment *answer* on the card that staged *rec* and on every card whose block names it, and
    resume those that now wait on nothing else.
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
    body = (f"Skill request {pid} {'not applied' if pending else 'answered'}: {answer}\n\n"
            f"Proposed change: {rec.get('summary', '')}"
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
                if pid in ids and card != task:
                    kb.add_comment(conn, card, _AUTHOR, body)
                if pid in ids and all(other == pid or _answer(conn, other) for other in ids):
                    _forget_block_loop(conn, card)
                    resumed += _resume(conn, card, ids)
        return Told(task, True, resumed)
    except Exception:
        logger.warning("Could not report skill request %s to Kanban card %s", pid, task, exc_info=True)
        return Told(task)
