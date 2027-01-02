"""The write gate's locked-skill branch: which writes it stages and how it asks for approval (fork).

A foreground ``skill_manage`` write to a user-locked skill is staged even with the approval gate off, then
offered to the user on Telegram (``skill_lock_telegram``) or, where that request could not be sent, inline
in an attended session (``skill_lock_approval``). A write that would fail once approved never gets here:
``skill_write_rehearsal`` refuses it first.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Sequence

from hermes_cli.skill_request_cards import WAIT_LINE
from tools import skill_usage
from tools.skill_lock_approval import request_one_time_edit
from tools.skill_lock_telegram import request_on_telegram
from tools.skill_manager_guards import _is_background_review, _locked_guard

logger = logging.getLogger(__name__)


def locked_targets(targets) -> list[str]:
    """the user-locked skills among *targets* (``(action, name)`` pairs) that a foreground write
    stages for the user's exact approval instead of being refused. The background review keeps the
    lock's refusal."""
    if _is_background_review():
        return []
    return sorted({name for action, name in targets if _locked_guard(name, action) is not None})


def pending_locked_skills(payload: Any) -> list[str]:
    """the user-locked skills a staged write *payload* would change, read at approval time;
    ``/skills approve`` applies such a record only with its content hash. Raises ValueError for a
    payload whose replay (``_skill_manage_from``: any ``operations`` key takes the batch path) could
    differ from what ``/skills diff`` renders; the write gate never stages one. A lock that cannot
    be read counts as locked."""
    if not isinstance(payload, dict):
        raise ValueError("payload is not an object")
    if payload.get("operations") is None:
        ops = [payload]
    elif payload.get("action") == "batch" and isinstance(payload["operations"], list) and payload["operations"]:
        ops = payload["operations"]
    else:
        raise ValueError("operations outside a batch payload")
    for op in ops:
        if not (isinstance(op, dict) and isinstance(op.get("action"), str) and isinstance(op.get("name"), str)
                and op["name"]):
            raise ValueError("an operation without its own action and name")
    return sorted({op["name"] for op in ops if op["action"] != "create" and _locked_for_approval(op["name"])})


def _locked_for_approval(name: str) -> bool:
    """``_locked_guard``'s lookup without its replay bypass, failing closed on an unreadable sidecar."""
    from tools import skill_manager_tool as _smt  # health: allow PLC0415 -- it imports this module
    try:
        candidates = {name, Path(name).name}
        if existing := _smt._find_skill(name):
            candidates.add(existing["path"].name)
        return any(skill_usage.is_locked(c) for c in candidates)
    except Exception:
        logger.warning("locked skill lookup failed for %s; treating it as locked", name, exc_info=True)
        return True


def request_locked_write(record: dict, locked: Sequence[str], gist: str, decision: Any,
                         apply_pending: Callable[..., str]) -> str:
    """Ask the user about staged *record* on the profile's Telegram (diff picture + Approve), from any
    agent; only where that request could not be sent does an attended session ask inline."""
    requested = request_on_telegram(record, list(locked), gist)
    if requested is None and decision.allow and len(locked) == 1:
        # Only the lock stops this write, so an attended human may approve it once.
        if (answered := request_one_time_edit(record, locked[0], gist, apply_pending)) is not None:
            return answered
    if requested is not None:
        message = (f"Locked skill {', '.join(locked)}: this change is staged as {record['id']}, not applied. An "
                   "approval request with a picture of the diff went to the user on Telegram; the change "
                   "applies only if they approve it there. Don't retry it or try another way around the lock.")
    elif not decision.allow:
        message = decision.message
    else:
        message = (f"Locked skill {', '.join(locked)}: this change is staged, not applied. Ask the user to "
                   f"review it with /skills diff {record['id']}, which shows the /skills approve command (with "
                   f"the change's content hash) that applies it.")
    if record.get("requested_by"):
        message += (f" Your card is told the answer, approve or reject. When nothing else is left, kanban_block it "
                    f"(kind needs_input) with this line in the reason: '{WAIT_LINE} {record['id']}' (several ids: "
                    "comma-separated). It then continues by itself after the tap, so never ask the user to also "
                    "reply, confirm or unblock. Leave the line out while the card needs anything else from them."
                    + ("" if requested is not None else " No request reached them, so the reason must also give the "
                       f"command to start with: /skills diff {record['id']}"))
    return json.dumps({"success": True, "staged": True, "pending_id": record["id"], "gist": gist,
                       **({"approval_requested": "telegram"} if requested is not None else {}),
                       "message": message}, ensure_ascii=False)
