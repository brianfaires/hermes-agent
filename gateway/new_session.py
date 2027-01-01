"""Messaging ``/new`` beyond the reset (fork): ``/new <prompt>``, and a fresh thread per ``/new``.

``/new <prompt>`` runs the prompt as the new session's first turn, without the confirmation a bare ``/new``
asks for. In a channel listed in the adapter's ``new_session_thread_channels`` (Discord), ``/new`` opens a
thread for the fresh session. ``/reset`` keeps upstream's behaviour throughout. The reset itself is
``slash_commands_session.py::_handle_reset_command``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from gateway.platforms.base import EphemeralReply
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_common import _csv_or_list_to_set
from gateway.session import SessionSource
from gateway.session_ingress_context import carry_callback
from gateway.slash_commands_branch_thread import branch_dest_source, branch_thread_parent

logger = logging.getLogger("gateway.run")

# Thread a Discord ``/new`` opens for the fresh session (strftime, local time); matches the voice
# session threads ("Voice - ...") the discord-auto-voice plugin opens under the same channel.
NEW_SESSION_THREAD_NAME = "Chat - %Y-%m-%d %H:%M"


def new_session_prompt(event: MessageEvent) -> str:
    """The first turn ``/new <prompt>`` asks for; empty for a bare ``/new`` and any ``/reset``, whose
    argument is upstream's session title."""
    return event.get_command_args().strip() if event.get_command() == "new" else ""


async def run_prompted_new(runner: Any, event: MessageEvent) -> Optional[tuple[bool, Optional[str]]]:
    """Run ``/new <prompt>`` now -> ``(True, reply)``, the reply None when the first turn streamed it; None
    for a bare ``/new`` or any ``/reset``, which ask first. A typed first prompt is the confirmation, so
    held input is dropped as a confirmed ``/new`` drops it."""
    if not new_session_prompt(event):
        return None
    runner._hm_drop_held_input(event)
    return True, await runner._handle_reset_command(event)


async def start_new_session(runner: Any, event: MessageEvent, banner: EphemeralReply, prompt: str):
    """Finish a reset: *banner* is the reply, unless ``/new`` moves to a thread or carries a *prompt*."""
    if (thread := await _open_thread(runner, event)) is not None:
        return await _start_in_thread(runner, event, thread, banner, prompt)
    if prompt:
        return await _run_prompt(runner, event, banner, prompt)
    return banner


async def _open_thread(runner: Any, event: MessageEvent) -> Optional[SessionSource]:
    """A new thread for the fresh session when the chat's channel opted in and the adapter can open one;
    None keeps it in this chat. A message that just auto-created its thread is already in a new one."""
    source = event.source
    if event.get_command() != "new" or source.auto_thread_created:
        return None
    opted_in = _csv_or_list_to_set(runner._adapter_extra_for_source(source).get("new_session_thread_channels"))
    parent_id = branch_thread_parent(source)
    if parent_id is None or parent_id not in opted_in:
        return None
    adapter = runner._delivery_adapter_for(source)
    # Its own opener: the handoff opener's seed-message fallback would post in the channel.
    create = getattr(adapter, "create_session_thread", None)
    if create is None:
        return None
    name = datetime.now().astimezone().strftime(NEW_SESSION_THREAD_NAME)
    try:
        thread_id = await create(parent_id, name)
    except Exception:  # health: allow BLE001 -- the reset already happened; the session stays in this chat
        logger.warning("Opening a /new thread failed on %s; staying in this chat", source.platform.value, exc_info=True)
        return None
    if not thread_id:
        return None
    # Discord only answers un-mentioned follow-ups in threads it has participated in.
    if (threads := getattr(adapter, "_threads", None)) is not None:
        await threads.mark_async(str(thread_id))
    return branch_dest_source(source, parent_id=parent_id, thread_id=str(thread_id), title=name)


async def _start_in_thread(runner: Any, event: MessageEvent, thread: SessionSource, banner: str,
                           prompt: str) -> None:
    """Banner first in the thread, then ``/new <prompt>`` runs there as if typed in it, so its reply lands
    in the thread; the first message there opens the thread's own fresh session. The chat ``/new`` came
    from gets no reply: Discord already shows "started a thread" there."""
    await runner._send_command_ack(thread, banner, "/new")
    if prompt:
        turn = MessageEvent(text=prompt, message_type=MessageType.TEXT, source=thread,
                            channel_prompt=event.channel_prompt)
        await runner._delivery_adapter_for(thread).handle_message(turn)


async def _run_prompt(runner: Any, event: MessageEvent, banner: EphemeralReply, prompt: str):
    """Send the reset banner, then run *prompt* as the first turn of the new session. Like the /retry
    re-send, the turn is the command event's own, on its authenticated source and callback."""
    await runner._send_command_ack(event.source, banner, "/new")
    turn = MessageEvent(
        text=prompt, message_type=MessageType.TEXT, source=event.source,
        raw_message=event.raw_message, channel_prompt=event.channel_prompt)
    carry_callback(event, turn)
    # The adapter sends the answer against *event*, and the delivery ledger skips a command's reply: left
    # as "/new ...", an answer refused during a Telegram outage had no row to resend it from.
    event.text = prompt
    return await runner._handle_message(turn)
