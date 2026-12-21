"""Review rules for staged skill writes behind ``/skills pending|diff|approve`` (fork).

A write to a user-locked skill applies only by id with the content hash ``/skills diff`` showed, and only
while the files it was proposed against are unchanged. A write that fails tells the approver one plain
sentence; the applier's error goes to the log and to the Kanban card that proposed it. The command
handlers are ``hermes_cli/write_approval_commands.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Optional

from approval import skill_preview, write_approval as wa

logger = logging.getLogger(__name__)


def pending_tag(rec: dict) -> str:
    """The ``/skills pending`` marker for a locked-skill or malformed record, else ""."""
    locked, malformed = review_state(rec)
    return " [malformed: reject it]" if malformed else f" [locked: {', '.join(locked)}]" if locked else ""


def record_hash(rec: dict) -> str:
    """Short content hash of what approving *rec* applies (its payload, and its origin, which
    decides whether the replay keeps the background-review scan). ``/skills diff`` shows it."""
    body = json.dumps({"origin": rec.get("origin", "foreground"), "payload": rec.get("payload", {})},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def review_state(rec: dict) -> tuple[list[str], str]:
    """``(locked skills *rec* changes, why it is malformed or "")``. A malformed record has a shape
    the write gate never stages, and never applies."""
    from tools.skill_lock_gate import pending_locked_skills  # its telegram half imports record_hash
    try:
        return pending_locked_skills(rec.get("payload")), ""
    except ValueError as exc:
        return [], str(exc)


def hash_refusal(subsystem: str, rec: dict, rest: list[str]) -> Optional[str]:
    """Why *rec* may not apply now, or None. The pending store is agent-writable, so a write
    to a user-locked skill applies only by id with the content hash ``/skills diff`` showed: never
    through ``approve all``, and never once the record changed after it was reviewed. A record the
    write gate could not have staged never applies."""
    if subsystem != wa.SKILLS:
        return None
    locked, malformed = review_state(rec)
    if malformed:
        return f"is malformed ({malformed}); reject it with /skills reject {rec['id']}"
    if not locked:
        return None
    given = rest[1].strip().lower() if len(rest) > 1 and rest[0].lower() != "all" else ""
    if given == record_hash(rec):
        return None
    why = "its hash does not match" if given else "it needs its content hash"
    return (f"changes locked skill {', '.join(locked)} and {why}; review it with /skills diff {rec['id']} "
            f"and apply it with the command shown there")


_TASK_ID = re.compile(r"t_[0-9a-f]{4,32}")
_COMMENT_ERROR_MAX = 1500


def skill_failure(rec: dict, error: str, moved: list[str]) -> str:
    """Why staged skill write *rec* did not apply, as one plain sentence for the approver.
    The applier's own *error* (a patch's near-miss sections, a scan report) is for the agent that
    proposed the change: it goes to the log and to that agent's Kanban card, never to the chat.
    *moved* lists the files that changed since it was staged: then it can never apply as reviewed,
    so it is dropped; otherwise it stays pending."""
    pid = rec["id"]
    scan_blocked = "Security scan blocked" in error
    moved = [] if scan_blocked else moved  # blocked whatever the file holds: that is the reason
    if moved:
        wa.discard_pending(wa.SKILLS, pid)
        error = f"superseded: {', '.join(moved)} changed after it was staged" + (f"; {error}" if error else "")
    logger.warning("Staged skill write %s (%s) did not apply: %s", pid, rec.get("summary", ""), error)
    where = _report_to_requester(rec, error, dropped=bool(moved))
    if moved:
        return f"the skill was edited after it was proposed, so the proposal was dropped. Nothing changed; {where}."
    why = "the skill security scan blocked it" if scan_blocked else "it failed when applied"
    return f"{why}, and it stays pending. Nothing changed; {where}."


def _report_to_requester(rec: dict, error: str, *, dropped: bool) -> str:
    """Post *error* on the Kanban card that staged *rec*; returns where the details are.
    ``requested_by`` is as agent-writable as the rest of the record (outside ``record_hash``): at
    worst it points this note at another card, which any worker can comment on anyway."""
    req = rec.get("requested_by")
    req = req if isinstance(req, dict) else {}
    task, board = req.get("kanban_task"), req.get("kanban_board")
    if not (isinstance(task, str) and _TASK_ID.fullmatch(task)):
        return "the details are in the log"
    board = board if isinstance(board, str) and board else None
    detail = error if len(error) <= _COMMENT_ERROR_MAX else error[:_COMMENT_ERROR_MAX] + "\n… (truncated; full text in the gateway log)"
    state = ("It was dropped; stage it again against the current skill if it is still wanted." if dropped
             else f"It stays pending as {rec['id']}.")
    body = (f"Staged skill write {rec['id']} ({rec.get('summary', '')}) was approved but did not apply. "
            f"Nothing changed. {state}\n\n```\n{detail}\n```")
    try:
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect_closing
        from hermes_cli.profiles import current_profile_name
        if board and not kb.board_exists(board):
            raise ValueError(f"no board {board!r}")
        with connect_closing(board=board) as conn:
            kb.add_comment(conn, task, current_profile_name("default") or "hermes", body)
    except Exception:
        logger.warning("Could not report skill write %s to Kanban card %s", rec["id"], task, exc_info=True)
        return "the details are in the log"
    return f"the details are on Kanban card {task}"


def diff_notice(rec: dict) -> tuple[str, bool]:
    """``(notice shown before *rec*'s diff, whether the diff follows)``: before, since chat surfaces
    truncate a long diff and this must survive that."""
    locked, malformed = review_state(rec)
    if malformed:
        return f"This record is malformed ({malformed}) and will not apply. Reject it: /skills reject {rec['id']}\n\n", True
    if not locked:
        return "", True
    if moved := skill_preview.skill_record_superseded(rec):
        # approve drops it: what was proposed was reviewed against other files.
        return (f"This changes locked skill {', '.join(locked)}, and {', '.join(moved)} changed after it "
                f"was proposed, so it is out of date and will not apply. Reject it with /skills reject "
                f"{rec['id']} and propose the change again."), False
    # the hash binds the approval to exactly this diff
    return (f"This changes locked skill {', '.join(locked)}. Apply exactly the change below with:\n"
            f"  /skills approve {rec['id']} {record_hash(rec)}\n\n"), True
