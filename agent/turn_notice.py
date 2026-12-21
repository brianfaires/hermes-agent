"""The host's per-turn notice (``agent.turn_notice_callback``), delivered on the newest tool result."""

import logging
from typing import Any

logger = logging.getLogger("agent.conversation_loop")


def maybe_inject_turn_notice(agent: Any, messages: Any) -> bool:
    """Append the host's pending turn notice (``agent.turn_notice_callback``, e.g. what a Discord
    call actually heard) to the newest tool result, as a block apart from the tool output. The
    callback is read only when that slot is open (an unpersisted tool result tail, no interrupt), so
    a notice it hands over is delivered exactly once; otherwise it stays with the host."""
    take = getattr(agent, "turn_notice_callback", None)
    if not callable(take) or getattr(agent, "_interrupt_requested", False):
        return False
    from agent.context_compressor import _DB_PERSISTED_MARKER
    message = messages[-1] if messages else None
    if not isinstance(message, dict) or message.get("role") != "tool" or message.get(_DB_PERSISTED_MARKER):
        return False
    content = message.get("content", "")
    if not (isinstance(content, (str, list)) or content is None):
        return False
    try:
        notice = take()
    except Exception as err:  # health: allow BLE001 -- a host notice source must never fail the turn
        logger.debug("turn_notice_callback failed: %s", err)
        return False
    if not notice:
        return False
    if isinstance(content, str):
        message["content"] = content + f"\n\n{notice}"
    else:
        message["content"] = [*(content or []), {"type": "text", "text": notice}]
    return True
