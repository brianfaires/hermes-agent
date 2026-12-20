#!/usr/bin/env python3
"""Shared handlers for the /memory and /skills write-approval subcommands."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import List, Optional

from approval import write_approval as wa

logger = logging.getLogger(__name__)


def _fmt_state(subsystem: str) -> str:
    on = wa.write_approval_enabled(subsystem)
    return f"{subsystem}.write_approval = {'on' if on else 'off'}"


def _fmt_pending_list(subsystem: str) -> str:
    records = wa.list_pending(subsystem)
    if not records:
        return f"No pending {subsystem} writes."
    lines = [f"Pending {subsystem} writes ({len(records)}):"]
    for r in records:
        origin = r.get("origin", "foreground")
        tag = " [auto]" if origin == "background_review" else ""
        if subsystem == wa.SKILLS:
            locked, malformed = _review_state(r)
            tag += " [malformed: reject it]" if malformed else f" [locked: {', '.join(locked)}]" if locked else ""
        lines.append(f"  {r['id']}{tag}  {r.get('summary', '')}")
        if subsystem == wa.MEMORY:
            lines.extend(f"      {line}" for line in _matched_entries(r["payload"]))
    lines.append("")
    lines.append(f"Apply: /{subsystem} approve <id>   Reject: /{subsystem} reject <id>")
    if subsystem == wa.SKILLS:
        lines.append("Review full diff: /skills diff <id> (a [locked] write is applied only with the "
                     "command it shows)")
    return "\n".join(lines)


def handle_pending_subcommand(
    subsystem: str, args: list[str], *, memory_store=None, set_mode_fn=None) -> Optional[str]:
    """Dispatch a /memory or /skills write-approval subcommand.

    ``memory_store`` applies approved memory writes (CLI passes its live store; gateway a freshly
    loaded one); ``set_mode_fn`` persists the write_approval boolean. Returns text for the user,
    or None when the args are not a write-approval subcommand so the caller falls through to its
    other handling (e.g. /skills search).
    """
    if not args:
        return f"{_fmt_state(subsystem)}\n\n" + _fmt_pending_list(subsystem)
    sub, rest = args[0].lower(), args[1:]
    if sub == "pending":
        return _fmt_pending_list(subsystem)
    if sub in {"approve", "apply"}:
        return _approve(subsystem, rest, memory_store)
    if sub in {"reject", "deny", "drop"}:
        return _reject(subsystem, rest)
    if sub == "diff" and subsystem == wa.SKILLS:
        return _diff(rest)
    if sub in {"approval", "mode"}:  # 'mode' kept as a back-compat alias
        return _set_approval(subsystem, rest, set_mode_fn)
    return None  # not ours — caller handles


def _usage(subsystem: str) -> str:
    return f"Usage: /{subsystem} approve|reject <id>  (or 'all')"


def record_hash(rec: dict) -> str:
    """Fork: short content hash of what approving *rec* applies (its payload, and its origin, which
    decides whether the replay keeps the background-review scan). ``/skills diff`` shows it."""
    body = json.dumps({"origin": rec.get("origin", "foreground"), "payload": rec.get("payload", {})},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _review_state(rec: dict) -> tuple[list[str], str]:
    """``(locked skills *rec* changes, why it is malformed or "")``. A malformed record has a shape
    the write gate never stages, and never applies."""
    from tools.skill_manager_tool import pending_locked_skills
    try:
        return pending_locked_skills(rec.get("payload")), ""
    except ValueError as exc:
        return [], str(exc)


def _hash_refusal(subsystem: str, rec: dict, rest: list[str]) -> Optional[str]:
    """Fork: why *rec* may not apply now, or None. The pending store is agent-writable, so a write
    to a user-locked skill applies only by id with the content hash ``/skills diff`` showed: never
    through ``approve all``, and never once the record changed after it was reviewed. A record the
    write gate could not have staged never applies."""
    if subsystem != wa.SKILLS:
        return None
    locked, malformed = _review_state(rec)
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


def _approve(subsystem: str, rest: list[str], memory_store) -> str:
    if not rest:
        return _usage(subsystem)
    target = rest[0]
    records = wa.list_pending(subsystem)
    if not records:
        return f"No pending {subsystem} writes."
    if target.lower() == "all":
        targets = list(records)
    else:
        rec = wa.get_pending(subsystem, target)
        if not rec:
            return f"No pending {subsystem} write with id '{target}'."
        targets = [rec]

    applied, failed, overwritten, patched, removed = 0, [], [], [], []
    plain = []  # fork: skill writes that did not apply, as (id, the approver's one-line reason)
    for rec in targets:
        if (refused := _hash_refusal(subsystem, rec, rest)) is not None:
            failed.append(f"{rec['id']}: {refused}")
            continue
        moved = wa.skill_record_superseded(rec) if subsystem == wa.SKILLS else []
        if moved and _review_state(rec)[0]:
            # Fork: a locked-skill approval is of a picture of the change against the files as
            # they were; once one changed, what was approved is no longer what would apply.
            plain.append((rec["id"], _skill_failure(rec, "", moved)))
            continue
        ok, msg, result = _apply_one(subsystem, rec, memory_store)
        if ok:
            wa.discard_pending(subsystem, rec["id"])
            applied += 1
            overwritten.extend(f"  {rec['id']}: {text}" for text in _changed_entries(result, "replaced"))
            patched.extend(f"  {rec['id']}: {text}" for text in _changed_entries(result, "patched"))
            removed.extend(f"  {rec['id']}: {text}" for text in _changed_entries(result, "removed"))
        elif subsystem == wa.SKILLS:
            plain.append((rec["id"], _skill_failure(rec, msg, moved)))
        else:
            failed.append(f"{rec['id']}: {msg}")

    if len(targets) == 1 and plain:  # fork: the approver of one change gets one plain line
        return f"Couldn't apply that change: {plain[0][1]}"
    failed.extend(f"{pid}: couldn't apply it: {why}" for pid, why in plain)
    out = [f"Approved {applied} {subsystem} write(s)."]
    if overwritten:
        # A memory 'replace' overwrites the WHOLE matched entry (#117952); the approver
        # is the last person who can notice a clause went missing, so show what was lost.
        out.append("Overwrote entire entry (re-add anything you still need):")
        out.extend(overwritten)
    if patched:
        # A patch keeps the rest of the entry, so show it as it was, not as lost text.
        out.append("Patched entry (as it was before the edit):")
        out.extend(patched)
    if removed:
        out.append("Removed entry (re-add anything you still need):")
        out.extend(removed)
    if failed:
        out.append("Failed:")
        out.extend(f"  {f}" for f in failed)
    return "\n".join(out)


_TASK_ID = re.compile(r"t_[0-9a-f]{4,32}")
_COMMENT_ERROR_MAX = 1500


def _skill_failure(rec: dict, error: str, moved: list[str]) -> str:
    """Fork: why staged skill write *rec* did not apply, as one plain sentence for the approver.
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
    """Fork: post *error* on the Kanban card that staged *rec*; returns where the details are.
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


def _changed_entries(result: dict, kind: str) -> list[str]:
    """Full text of every entry a memory write changed, single-op or batch shape."""
    single = result.get(f"{kind}_entry")
    if kind == "patched" and single is None:
        single = result.get("patched_entry_before")
    batch = result.get(f"{kind}_entries") or {}
    return ([single] if single else []) + [batch[k] for k in sorted(batch, key=int)]


def _matched_entries(payload) -> list[str]:
    """The full entry each staged memory replace/remove is pinned to: the summary shows only
    the old_text search string, and approval applies to this entry, not to that search."""
    from tools.memory_tool import destructive_ops
    return [f"{op['action']}s entry: {op['matched_entry']}" if op.get("matched_entry")
            else f"{op['action']}: unpinned legacy target \u2014 reject and recreate before approving"
            for op in destructive_ops(payload)]


def _apply_one(subsystem: str, rec, memory_store):
    """``(ok, error, result)`` — *result* is the applier's full payload (empty on exceptions)."""
    payload = rec.get("payload", {})
    try:
        if subsystem == wa.MEMORY:
            if memory_store is None:
                return False, "memory store unavailable", {}
            from tools.memory_tool import apply_memory_pending
            result = apply_memory_pending(payload, memory_store)
        else:
            from tools.skill_manager_tool import apply_skill_pending
            result = json.loads(apply_skill_pending(payload, origin=rec.get("origin", "foreground")))
        return bool(result.get("success")), result.get("error", ""), result
    except Exception as e:
        return False, str(e), {}


def _reject(subsystem: str, rest: list[str]) -> str:
    if not rest:
        return _usage(subsystem)
    target = rest[0]
    if target.lower() == "all":
        n = sum(1 for rec in wa.list_pending(subsystem) if wa.discard_pending(subsystem, rec["id"]))
        return f"Rejected {n} pending {subsystem} write(s)."
    if wa.discard_pending(subsystem, target):
        return f"Rejected pending {subsystem} write '{target}'."
    return f"No pending {subsystem} write with id '{target}'."


def _diff(rest: list[str]) -> str:
    if not rest:
        return "Usage: /skills diff <id>"
    rec = wa.get_pending(wa.SKILLS, rest[0])
    if not rec:
        return f"No pending skill write with id '{rest[0]}'."
    out = f"# Pending skill write {rec['id']}: {rec.get('summary', '')}\n\n"
    # Fork: before the diff, since chat surfaces truncate a long diff and this must survive that.
    locked, malformed = _review_state(rec)
    if malformed:
        out += f"This record is malformed ({malformed}) and will not apply. Reject it: /skills reject {rec['id']}\n\n"
    elif locked and (moved := wa.skill_record_superseded(rec)):
        # Fork: approve drops it (_approve): what was proposed was reviewed against other files.
        return out + (f"This changes locked skill {', '.join(locked)}, and {', '.join(moved)} changed after it "
                      f"was proposed, so it is out of date and will not apply. Reject it with /skills reject "
                      f"{rec['id']} and propose the change again.")
    elif locked:  # the hash binds the approval to exactly this diff
        out += (f"This changes locked skill {', '.join(locked)}. Apply exactly the change below with:\n"
                f"  /skills approve {rec['id']} {record_hash(rec)}\n\n")
    return out + wa.skill_pending_diff(rec)


_APPROVAL_VALUES = {
    **dict.fromkeys(("on", "true", "yes", "1", "enable", "enabled"), True),
    **dict.fromkeys(("off", "false", "no", "0", "disable", "disabled"), False)}


def _set_approval(subsystem: str, rest: list[str], set_mode_fn) -> str:
    """Turn the approval gate on/off for a subsystem."""
    if not rest:
        return (f"{_fmt_state(subsystem)}\n"
                f"Set with: /{subsystem} approval <on|off>")
    arg = rest[0].strip().lower()
    enabled = _APPROVAL_VALUES.get(arg)
    if enabled is None:
        return f"Invalid value '{arg}'. Use: on or off."
    if set_mode_fn is None:
        val = "true" if enabled else "false"
        return (f"To change the {subsystem} approval gate, run:\n"
                f"  hermes config set {subsystem}.write_approval {val}")
    try:
        if set_mode_fn(enabled) is False:  # the setter already said why
            return f"{subsystem}.write_approval was not changed."
    except Exception as e:
        return f"Failed to set {subsystem}.write_approval: {e}"
    return f"{subsystem}.write_approval set to '{'on' if enabled else 'off'}'."
