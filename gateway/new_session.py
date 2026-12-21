"""Messaging ``/new <prompt>`` (fork): the reset plus the new session's first turn.

``/new <prompt>`` runs the prompt as the new session's first turn, without the confirmation a bare ``/new``
asks for. ``/reset`` keeps upstream's behaviour throughout. The reset itself is
``slash_commands_session.py::_handle_reset_command``.
"""

from __future__ import annotations

from typing import Any, Optional

from gateway.platforms.base import EphemeralReply
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session_ingress_context import carry_callback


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
    """Finish a reset: *banner* is the reply, unless ``/new`` carries a *prompt*."""
    if prompt:
        return await _run_prompt(runner, event, banner, prompt)
    return banner


async def _run_prompt(runner: Any, event: MessageEvent, banner: EphemeralReply, prompt: str):
    """Send the reset banner, then run *prompt* as the first turn of the new session. Like the /retry
    re-send, the turn is the command event's own, on its authenticated source and callback."""
    await runner._send_command_ack(event.source, banner, "/new")
    turn = MessageEvent(
        text=prompt, message_type=MessageType.TEXT, source=event.source,
        raw_message=event.raw_message, channel_prompt=event.channel_prompt)
    carry_callback(event, turn)
    return await runner._handle_message(turn)
