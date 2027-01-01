"""Send the user a Telegram approval request for a staged edit to a locked skill (fork).

When ``skill_manage`` stages a write that changes a user-locked skill, any agent (a Kanban worker,
a cron job, a subagent or an attended session) asks for approval in the owning profile's Telegram
home channel: one message per staged write, a picture of the diff and two buttons, Approve and
Reject. The caption also carries the exact ``/skills approve <id> <hash>`` command. The picture is
a page in GitHub's look (``agent.diff_html``: diff2html's stylesheet, pictured by pm's headless
Chromium): a small edit is one row with the old words struck out and the new ones marked, and lines
added, removed or rewritten are full rows. A change of more than 10 lines (added + removed) also
gets that page as an HTML file, sent right after the request (Telegram puts no buttons on a message
with two files). Without Chromium or diff2html, or when that render fails, ``agent.diff_image``
draws the picture (the same inline edits, long lines and context shortened) and no page is sent.

Nothing here applies or approves anything. Approve and Reject run the native ``/skills approve
<id> <hash>`` / ``/skills reject <id>`` command through the Telegram adapter (its ``sk:`` button
handler), which applies exactly the staged change only when the content hash still matches, and
never through ``approve all``. The lock is never touched.

The picture is what the user approves, so it shows the whole change or no request is sent: a
write whose effect cannot be previewed exactly (a patch that would not apply, an op missing its
arguments) gets none, and a change too big to draw goes as the full unified diff in a text file,
never a cut-off picture. A character that draws nothing or reorders the text around it is replaced
by its code point (``agent.redact_approval_display.reveal_hidden``) in the picture, the page, the
text file and the caption alike.

Delivery is best effort: no private Telegram home channel, an unsaved or unpreviewable write, or a
failed send returns None and the caller keeps its previous behaviour (an attended session's
inline prompt, or the staged result naming ``/skills diff``).
"""

from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from pathlib import Path
from typing import Optional

from agent import diff_media
from agent.redact_approval_display import reveal_hidden
from approval import skill_preview, write_approval as wa
from approval.context import _get_session_platform, _session_env
from gateway.config import Platform, load_gateway_config
from gateway.outbound import senders
from hermes_cli.profiles import current_profile_name
from hermes_cli.skill_write_review import record_hash
from tools.context import run_async
from tools.skill_manager_batch import _op_shape_error

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_S = 60
_CAPTION_TEXT_MAX = 300            # gist / skill list, so the caption stays on the picture (1024)
APPROVE_PREFIX = "sk:a:"
REJECT_PREFIX = "sk:r:"


def _origin() -> str:
    task = _session_env("HERMES_KANBAN_TASK").strip()
    if task:
        return f"Kanban card {task}"
    platform = (_get_session_platform() or "").strip()
    return f"{platform} session" if platform else "local session"


def _clip(text: str) -> str:
    text = reveal_hidden(text)
    return text if len(text) <= _CAPTION_TEXT_MAX else text[:_CAPTION_TEXT_MAX - 1] + "…"


def _caption(profile: str, locked: list[str], gist: str, pid: str, digest: str) -> str:
    def esc(text: str) -> str:
        return html.escape(text, quote=False)
    return (f"🔒 <b>Locked skill edit</b> · {esc(profile)} · {esc(_clip(', '.join(locked)))}\n"
            f"{esc(_clip(gist))}\n"
            f"From: {esc(_origin())}\n\n"
            f"Approve applies exactly this change once; the skill stays locked. Or send:\n"
            f"<code>/skills approve {esc(pid)} {esc(digest)}</code>\n"
            f"Reject: <code>/skills reject {esc(pid)}</code>")


def _write_media(record: dict, changes: list[tuple[str, str, str]], profile: str, locked: list[str],
                 folder: Path) -> tuple[Path, bool, Path | None]:
    """``(file, send it as a document, HTML page to send after it)`` of the staged write
    (``agent.diff_media``)."""
    names = ", ".join(locked)
    title = f"{profile} · {changes[0][0] if len(changes) == 1 else names}"
    return diff_media.write_media(changes, title=title, page_title=f"{profile} · {names}",
                                  stem=f"skill-edit-{record['id']}", folder=folder)


def _previewable_changes(record: dict) -> list[tuple[str, str, str]]:
    """The record's file changes when it is saved and the picture can show exactly what approving
    it applies; raises ``ValueError`` otherwise."""
    if wa.get_pending(wa.SKILLS, record.get("id", "")) is None:
        raise ValueError("the staged write was not saved")
    payload = record.get("payload") or {}
    for op in (payload.get("operations") or []) if payload.get("action") == "batch" else [payload]:
        if isinstance(op, dict) and (shape := _op_shape_error(op.get("action", ""), op)):
            raise ValueError(f"an operation would fail: {shape}")
    if not (changes := skill_preview.skill_pending_file_changes(record)):
        raise ValueError("it changes nothing")
    return changes


def _send_page(sender, pconfig, home, page: Path, pid: str) -> None:
    """The diff page, captionless, after the request it belongs to (its file name carries *pid*).
    Best effort: the request stands alone."""
    try:
        result = run_async(asyncio.wait_for(
            sender(pconfig, home.chat_id, "", thread_id=home.thread_id, media_files=[(str(page), False)],
                   force_document=True), _SEND_TIMEOUT_S))
    except Exception:
        logger.warning("locked skill approval: the diff page for %s was not sent", pid, exc_info=True)
        return
    if not (isinstance(result, dict) and result.get("success")):
        logger.warning("locked skill approval: the diff page for %s not delivered: %s", pid,
                       (result or {}).get("error") if isinstance(result, dict) else result)
        return
    logger.info("locked skill approval: diff page for %s sent as message %s", pid, result.get("message_id"))


def _private_chat(chat_id: object) -> bool:
    return str(chat_id).strip().isdigit()  # a user's private chat; groups and channels are negative


def request_on_telegram(record: dict, locked: list[str], gist: str) -> Optional[str]:
    """Send the approval request for staged write *record* (changing *locked*) to this profile's
    Telegram home channel. Returns the chat id it went to, or None when nothing was sent."""
    try:
        config = load_gateway_config()
        pconfig = config.platforms.get(Platform.TELEGRAM)
        home = config.get_home_channel(Platform.TELEGRAM)
        if pconfig is None or not pconfig.enabled or home is None or not _private_chat(home.chat_id):
            return None
        try:
            changes = _previewable_changes(record)
        except ValueError as exc:
            logger.info("locked skill approval: no request for %s: %s", record.get("id"), exc)
            return None
        sender, err = senders._plugin_standalone_sender("telegram")
        if err:
            logger.info("locked skill approval: no Telegram sender (%s)", err.get("error"))
            return None
        profile = current_profile_name("default") or "default"
        pid, digest = record["id"], record_hash(record)
        buttons = [[("✅ Approve", f"{APPROVE_PREFIX}{pid}:{digest}"), ("✖️ Reject", f"{REJECT_PREFIX}{pid}")]]
        with tempfile.TemporaryDirectory(prefix="skill-approval-") as tmp:
            media, as_document, page = _write_media(record, changes, profile, locked, Path(tmp))
            send = sender(pconfig, home.chat_id, _caption(profile, locked, gist, pid, digest),
                          thread_id=home.thread_id, media_files=[(str(media), False)],
                          force_document=as_document, **senders._optional_sender_kwargs(sender, buttons=buttons))
            result = run_async(asyncio.wait_for(send, _SEND_TIMEOUT_S))
            if page is not None and isinstance(result, dict) and result.get("success"):
                _send_page(sender, pconfig, home, page, pid)
    except Exception:
        logger.warning("locked skill approval: Telegram request for %s failed", record.get("id"), exc_info=True)
        return None
    if not (isinstance(result, dict) and result.get("success")):
        logger.warning("locked skill approval: Telegram request for %s not delivered: %s", record.get("id"),
                       (result or {}).get("error") if isinstance(result, dict) else result)
        return None
    logger.info("locked skill approval: request for %s (%s) sent to Telegram as message %s", pid, ", ".join(locked),
                result.get("message_id"))
    return str(home.chat_id)
