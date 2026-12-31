"""One-time human approval of an agent edit to a user-locked skill (fork).

A foreground ``skill_manage`` write to a locked skill is staged first (``write_approval.stage_write``,
the pending id is the approval reference). In an attended session this module then asks the human
with the native approval prompt, offering only Approve once / Deny:

- Approve replays exactly that staged payload through ``apply_skill_pending`` (the ``/skills approve``
  route), discards the record and adds the approval to the skill ledger entry. The lock is never
  touched.
- Deny discards the staged write.
- No answer (timeout, withdrawn prompt, failed delivery, unrecognized answer) leaves it staged for
  ``/skills approve <id>``, as before this prompt existed.

The prompt skips every shortcut of the general approval gate: yolo, ``approvals.mode: off``,
session/always allowlists (read or written), smart approval and transport plugins. A ``session`` or
``always`` answer counts as once. It only runs where a person is at a prompt: never in cron, ``-q``,
Kanban workers, delegated children, api_server/webhook turns, a turn Hermes started by itself or the
background review. In a chat only the turn's requester or an admin of that chat may answer (with
``approvals.approvers_only`` pinned, only an admin), never a bot.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from agent.delegation_context import is_delegated_child_process_context
from agent.redact import redact_approval_display
from agent.redact_approval_display import reveal_hidden
from approval import context as ctx
from approval import gate as ap
from approval import write_approval as wa
from approval.gateway_wait import _await_gateway_decision
from approval.prompt import prompt_dangerous_approval
from tools.skill_provenance import is_background_review

logger = logging.getLogger(__name__)

_PATTERN_KEY = "locked_skill_edit"
_EXCERPT_CHARS = 1500
_HOST = "host"  # answered on a host surface (CLI, TUI, Desktop): the local operator

_DENIED = ("BLOCKED: the user denied this edit to locked skill '{name}'. The staged change {pid} was "
           "discarded and the skill is unchanged. The user has NOT consented to this change. Do NOT retry "
           "it, do NOT rephrase it, and do NOT attempt the same outcome via a different path.")
_RACED = ("The staged change {pid} to locked skill '{name}' was already approved or rejected from another "
          "surface while this prompt waited, so this approval applied nothing. Check /skills pending "
          "before proposing it again.")


@dataclass(frozen=True)
class _Surface:
    """Where the human is: a gateway/TUI/Desktop approval card, or the local CLI panel."""

    name: str
    session_key: str
    notify_cb: Any = None
    callback: Any = None


@dataclass(frozen=True)
class _Answer:
    outcome: str  # "approve" | "deny" | "unanswered"
    answered_by: str = ""
    detail: dict = field(default_factory=dict)


def attended_surface() -> Optional[_Surface]:
    """The surface a human can answer on right now, or None for every unattended context."""
    if is_background_review() or is_delegated_child_process_context():
        return None
    if ctx._session_env("HERMES_KANBAN_TASK").strip() or ctx._no_user_can_answer():
        return None
    callback, is_cli, is_gateway, is_ask = ap._presence()
    session_key = ctx.get_current_session_key()
    if is_gateway or is_ask:
        notify_cb = ap._gateway_notify_cb(session_key)
        if notify_cb is not None:
            name = ctx._get_session_platform() or ctx.gateway_approval_surface()
            return _Surface(name, session_key, notify_cb=notify_cb)
    if is_cli and callback is not None:
        return _Surface("cli", session_key, callback=callback)
    return None


def _prompt_text(record: dict, name: str, gist: str) -> tuple[str, str]:
    diff = reveal_hidden(wa.skill_pending_diff(record))
    if len(diff) > _EXCERPT_CHARS:
        diff = diff[:_EXCERPT_CHARS] + "\n… (truncated)"
    command = reveal_hidden(f"Edit locked skill '{name}' once: {gist}") + f"\n\n{diff}"
    description = f"locked skill edit, approve once or deny. Full diff: /skills diff {record['id']}"
    return redact_approval_display(command), redact_approval_display(description)


def _canonical_consent(choice: Any) -> Optional[str]:
    """"approve" for a consent answer, "deny" for a deny, None for anything else (no consent)."""
    choice = ap.canonical_approval_choice(choice)
    if choice in ap.CONSENT_ANSWERS:
        return "approve"
    return "deny" if choice == "deny" else None


def _ask_gateway(surface: _Surface, command: str, description: str, pattern_key: str, request_id: str) -> _Answer:
    # approvers narrowed to [] → only the requester or a chat admin answers (gateway.approval_actor);
    # the entry keeps its pinned approvers_only, which narrows that to admins.
    authority = {**ctx.prompt_authority(), "approvers": [], "human_only": True}
    data = {"command": command, "description": description, "pattern_key": pattern_key,
            "pattern_keys": [pattern_key], "allow_permanent": False, "allow_session": False}
    decision = _await_gateway_decision(surface.session_key, surface.notify_cb, data, surface="gateway",
                                       identity=f"{pattern_key}:{request_id}", authority=authority)
    if decision.get("notify_failed") or decision.get("cancelled") or not decision.get("resolved"):
        return _Answer("unanswered")
    consent = _canonical_consent(decision.get("choice"))
    if consent is None:
        return _Answer("unanswered")
    return _Answer(consent, answered_by=str(decision.get("answered_by") or _HOST),
                   detail={"requester_id": authority.get("requester_id", "")})


def _ask_cli(surface: _Surface, command: str, description: str, pattern_key: str, title: str) -> _Answer:
    hook_kwargs = dict(command=command, description=description, pattern_key=pattern_key,
                       pattern_keys=[pattern_key], session_key=surface.session_key, surface="cli")
    ctx._fire_approval_hook("pre_approval_request", **hook_kwargs)
    choice = prompt_dangerous_approval(command, description, allow_permanent=False, allow_session=False,
                                       approval_callback=surface.callback, title=title)
    ctx._fire_approval_hook("post_approval_response", **hook_kwargs, choice=choice)
    if choice in ("timeout", "cancelled"):
        return _Answer("unanswered")
    consent = _canonical_consent(choice)
    return _Answer(consent, answered_by=_HOST) if consent else _Answer("unanswered")


def ask_once(surface: _Surface, command: str, description: str, *, pattern_key: str, request_id: str,
             title: str) -> _Answer:
    """Ask the human on *surface* to approve *command* once (Approve once / Deny, human answerers
    only). Every non-answer comes back as ``unanswered``."""
    if surface.notify_cb is not None:
        return _ask_gateway(surface, command, description, pattern_key, request_id)
    return _ask_cli(surface, command, description, pattern_key, title)


def _apply(record: dict, name: str, surface: _Surface, answer: _Answer, apply_pending: Callable[..., str]) -> str:
    pid = record["id"]
    # Claim the record first: a concurrent /skills approve or reject of the same id wins, never both.
    if not wa.discard_pending(wa.SKILLS, pid):
        return json.dumps({"success": False, "pending_id": pid, "error": _RACED.format(pid=pid, name=name)},
                          ensure_ascii=False)
    evidence = {"pending_id": pid, "approved_at": time.time(), "surface": surface.name,
                "session_id": ctx._approval_session_id.get() or surface.session_key,
                "requester_id": answer.detail.get("requester_id", ""), "answered_by": answer.answered_by}
    result = json.loads(apply_pending(record.get("payload", {}), origin=record.get("origin", "foreground"),
                                      approval=evidence))
    if result.get("success"):
        logger.info("Locked skill %s: one-time approved edit applied (pending_id=%s, surface=%s)",
                    name, pid, surface.name)
        result["message"] = (f"Applied with the user's one-time approval ({pid}). Skill '{name}' stays locked; "
                             "another change needs a new approval.")
    else:
        logger.info("Locked skill %s: approved edit %s did not apply", name, pid)
        result["error"] = (f"The user approved change {pid} to locked skill '{name}', but it did not apply: "
                           f"{result.get('error', 'unknown error')}. Nothing was written and nothing stays staged.")
    result["pending_id"] = pid
    return json.dumps(result, ensure_ascii=False)


def request_one_time_edit(record: dict, name: str, gist: str, apply_pending: Callable[..., str]) -> Optional[str]:
    """Ask a human to approve the staged locked-skill write *record* once; *apply_pending* is
    ``skill_manager_tool.apply_skill_pending`` (the ``/skills approve`` replay).

    Returns the tool result JSON after an approval or a denial, or None to keep the staged result
    (no attended surface, no answer, or the record never reached disk)."""
    surface = attended_surface()
    if surface is None or wa.get_pending(wa.SKILLS, record["id"]) is None:
        return None
    command, description = _prompt_text(record, name, gist)
    answer = ask_once(surface, command, description, pattern_key=_PATTERN_KEY, request_id=record["id"],
                      title="Edit locked skill?")
    if answer.outcome == "deny":
        wa.discard_pending(wa.SKILLS, record["id"])
        logger.info("Locked skill %s: edit %s denied by the user", name, record["id"])
        return json.dumps({"success": False, "pending_id": record["id"],
                           "error": _DENIED.format(name=name, pid=record["id"])}, ensure_ascii=False)
    if answer.outcome != "approve":
        return None
    return _apply(record, name, surface, answer, apply_pending)
