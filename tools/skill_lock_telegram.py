"""Send the user a Telegram approval request for a staged edit to a locked skill (fork).

When ``skill_manage`` stages a write that changes a user-locked skill, any agent (a Kanban worker,
a cron job, a subagent or an attended session) asks for approval in the owning profile's Telegram
home channel: one message per staged write, a picture of the diff (``agent.diff_image``: inline
word changes, collapsed context) and two buttons, Approve and Reject. The caption also carries the
exact ``/skills approve <id> <hash>`` command.

Nothing here applies or approves anything. Approve and Reject run the native ``/skills approve
<id> <hash>`` / ``/skills reject <id>`` command through the Telegram adapter (its ``sk:`` button
handler), which applies exactly the staged change only when the content hash still matches, and
never through ``approve all``. The lock is never touched.

Delivery is best effort: no Telegram home channel, a failed render or a failed send returns None
and the caller keeps its previous behaviour (an attended session's inline prompt, or the staged
result naming ``/skills diff``).
"""

from __future__ import annotations

import asyncio
import html
import logging
import tempfile
from pathlib import Path
from typing import Optional

from agent.diff_image import render_png
from approval import write_approval as wa
from approval.context import _get_session_platform, _session_env
from gateway.config import Platform, load_gateway_config
from gateway.outbound import senders
from hermes_cli.profiles import current_profile_name
from hermes_cli.write_approval_commands import record_hash
from tools.context import run_async

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_S = 60
_MAX_ROWS = 120  # keeps the picture readable on a phone
# Telegram downscales a photo to 2560 px on its long side and refuses one past a 20:1 aspect ratio;
# a taller picture goes as a document, uncompressed.
_PHOTO_MAX_HEIGHT = 2560
APPROVE_PREFIX = "sk:a:"
REJECT_PREFIX = "sk:r:"


def _origin() -> str:
    task = _session_env("HERMES_KANBAN_TASK").strip()
    if task:
        return f"Kanban card {task}"
    platform = (_get_session_platform() or "").strip()
    return f"{platform} session" if platform else "local session"


def _caption(profile: str, locked: list[str], gist: str, pid: str, digest: str) -> str:
    def esc(text: str) -> str:
        return html.escape(text, quote=False)
    return (f"🔒 <b>Locked skill edit</b> · {esc(profile)} · {esc(', '.join(locked))}\n"
            f"{esc(gist)}\n"
            f"From: {esc(_origin())}\n\n"
            f"Approve applies exactly this change once; the skill stays locked. Or send:\n"
            f"<code>/skills approve {esc(pid)} {esc(digest)}</code>\n"
            f"Reject: <code>/skills reject {esc(pid)}</code>")


def _png_height(png: bytes) -> int:
    return int.from_bytes(png[20:24], "big") if png[12:16] == b"IHDR" else 0


def _write_picture(record: dict, profile: str, locked: list[str], folder: Path) -> tuple[Path, bool]:
    """``(file, send it as a document)``: the diff picture, or the unified diff as a text file
    when it cannot be drawn."""
    changes = wa.skill_pending_file_changes(record)
    title = f"{profile} · {changes[0][0] if len(changes) == 1 else ', '.join(locked)}"
    try:
        rendered = render_png(changes, title=title, max_rows=_MAX_ROWS)
    except Exception:  # no Pillow or no DejaVu font: fall back to text, never lose the request
        logger.warning("locked skill approval: diff picture failed; sending the diff as text", exc_info=True)
        rendered = None
    if rendered is not None:
        path = folder / f"skill-edit-{record['id']}.png"
        path.write_bytes(rendered.png)
        return path, _png_height(rendered.png) > _PHOTO_MAX_HEIGHT
    path = folder / f"skill-edit-{record['id']}.txt"
    path.write_text(wa.skill_pending_diff(record), encoding="utf-8")
    return path, True


def request_on_telegram(record: dict, locked: list[str], gist: str) -> Optional[str]:
    """Send the approval request for staged write *record* (changing *locked*) to this profile's
    Telegram home channel. Returns the chat id it went to, or None when nothing was sent."""
    try:
        config = load_gateway_config()
        pconfig = config.platforms.get(Platform.TELEGRAM)
        home = config.get_home_channel(Platform.TELEGRAM)
        if pconfig is None or not pconfig.enabled or home is None:
            return None
        sender, err = senders._plugin_standalone_sender("telegram")
        if err:
            logger.info("locked skill approval: no Telegram sender (%s)", err.get("error"))
            return None
        profile = current_profile_name("default") or "default"
        pid, digest = record["id"], record_hash(record)
        buttons = [[("✅ Approve", f"{APPROVE_PREFIX}{pid}:{digest}"), ("✖️ Reject", f"{REJECT_PREFIX}{pid}")]]
        with tempfile.TemporaryDirectory(prefix="skill-approval-") as tmp:
            media, as_document = _write_picture(record, profile, locked, Path(tmp))
            send = sender(pconfig, home.chat_id, _caption(profile, locked, gist, pid, digest),
                          thread_id=home.thread_id, media_files=[(str(media), False)],
                          force_document=as_document, **senders._optional_sender_kwargs(sender, buttons=buttons))
            result = run_async(asyncio.wait_for(send, _SEND_TIMEOUT_S))
    except Exception:
        logger.warning("locked skill approval: Telegram request for %s failed", record.get("id"), exc_info=True)
        return None
    if not (isinstance(result, dict) and result.get("success")):
        logger.warning("locked skill approval: Telegram request for %s not delivered: %s", record.get("id"),
                       (result or {}).get("error") if isinstance(result, dict) else result)
        return None
    logger.info("locked skill approval: request for %s (%s) sent to Telegram", pid, ", ".join(locked))
    return str(home.chat_id)
