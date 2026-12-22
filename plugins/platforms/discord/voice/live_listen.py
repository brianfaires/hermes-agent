"""How a Discord call listens: when silence ends a speaker's utterance.

The gateway hands the adapter ``_voice_listen_policy`` when it wires a call: an async callable that
reads the call's listening policy (``gateway/call_policy``) in the bot owner's profile scope. Each
listen loop builds one :class:`CallListening` and ticks it on every poll; the first tick after the
gateway has wired the call reads the policy (a join the gateway adopts after it connected is wired
late), and the receiver then ends utterances on the policy's wait instead of its built-in default.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class CallListening:
    """One call's listening state, on the gateway loop."""

    def __init__(self, adapter: Any, guild_id: int, receiver: Any) -> None:
        self._adapter, self._guild_id, self._receiver = adapter, guild_id, receiver
        self._policy: Any = None

    async def tick(self) -> None:
        """One listen-loop poll: read the policy once the gateway has wired the call."""
        if self._policy is None and callable(load := getattr(self._adapter, "_voice_listen_policy", None)):
            self._policy = await self._load(load)

    async def _load(self, load) -> Any:
        try:
            policy = await load()
        except Exception:  # health: allow BLE001 -- an unreadable policy keeps the built-in wait, never ends the call
            logger.warning("Voice listening settings unreadable (guild=%d); keeping the default wait",
                           self._guild_id, exc_info=True)
            return False  # not None: read once per call
        self._receiver.silence_threshold = policy.wait_seconds()
        logger.info("Voice call listening (guild=%d): an utterance ends after %.2fs of silence",
                    self._guild_id, self._receiver.silence_threshold)
        return policy


__all__ = ["CallListening"]
