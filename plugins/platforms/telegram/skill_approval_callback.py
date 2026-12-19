"""Approve / Reject buttons of a locked-skill approval request (fork).

``tools.skill_lock_telegram`` sends the request into the profile's Telegram home channel with
``sk:a:<id>:<hash>`` (Approve) and ``sk:r:<id>`` (Reject) buttons. A tap runs exactly the command
the request's caption shows, ``/skills approve <id> <hash>`` or ``/skills reject <id>``, as a
command from the tapping user through the adapter's normal inbound path, so the gateway's own
authorization, profile scope, bot refusal and hash binding decide it, as if it were typed.

Before that, a tap must come from a human (never a bot), pass the chat's callback allowlist, and
be made in this bot's Telegram home channel, a private chat, by that chat's own user: the request
goes only to the owner's DM, so nobody else's tap (another allowlisted user in their own DM with
the bot, a group member) approves it.
"""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from typing import Any

from gateway.platforms.event import MessageEvent, MessageType
from plugins.platforms.telegram.callback_answer import answer_callback

logger = logging.getLogger(__name__)

PREFIX = "sk:"
_DATA_RE = re.compile(r"sk:(?:a:(?P<aid>[0-9a-f]{8}):(?P<hash>[0-9a-f]{12})|r:(?P<rid>[0-9a-f]{8}))")


def command_for(data: str) -> str | None:
    """The slash command button *data* stands for, or None when it is not a well-formed one."""
    match = _DATA_RE.fullmatch(data or "")
    if match is None:
        return None
    if match["aid"]:
        return f"/skills approve {match['aid']} {match['hash']}"
    return f"/skills reject {match['rid']}"


async def handle(adapter: Any, query: Any, data: str, cb: dict[str, Any], unauthorized: str) -> None:
    """Resolve one tap on a request's Approve or Reject button; *unauthorized* is the refusal toast."""
    command = command_for(data)
    user = query.from_user
    if command is None or getattr(user, "is_bot", False):
        await answer_callback(query, unauthorized, show_alert=True)
        return
    if not await adapter._callback_authorized(query, cb, unauthorized):
        return
    chat = getattr(query.message, "chat", None)
    home = getattr(getattr(adapter, "config", None), "home_channel", None)
    if (chat is None or home is None or adapter._gateway_chat_type(chat, is_forum=False) != "dm"
            or not str(chat.id) == str(user.id) == str(home.chat_id).strip()):
        await answer_callback(query, unauthorized, show_alert=True)
        return
    await answer_callback(query)
    with suppress(Exception):  # one tap per request: the caption keeps the typed command
        await query.edit_message_reply_markup(reply_markup=None)
    message = query.message
    thread_id = adapter._effective_message_thread_id(message)
    user_name = getattr(user, "full_name", None) or getattr(user, "first_name", None)
    source = adapter.build_source(chat_id=str(chat.id), chat_type="dm", user_id=str(user.id), user_name=user_name,
                                  thread_id=thread_id, message_id=str(message.message_id), is_bot=False)
    logger.info("[%s] locked-skill request button: %s on message %s by user %s", adapter.name, command.split()[1],
                message.message_id, user.id)
    await adapter.handle_message(MessageEvent(
        text=command, message_type=MessageType.COMMAND, source=source, message_id=str(message.message_id),
        user_id=source.user_id, user_name=user_name))
