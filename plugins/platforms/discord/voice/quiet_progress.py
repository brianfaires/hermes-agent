"""Tool progress in a live call's text chat: none while the call is the interface.

With ``display.tool_progress`` on, each turn's first tool call (and each round after interim text)
posted a progress message in the chat bound to the call, and Discord sounded a new-message ding for
every one of them. In a call the spoken acknowledgement, progress lines and check-ins already say
the bot is working, so while a call joined with ``discord.voice_quiet_progress`` (default true, read
at join) is live, turns in its bound chat post no tool progress. Replies, attachments and
background results still post; the chat with no live call keeps its progress.
"""

from __future__ import annotations

from typing import Any, Callable


class QuietProgress:
    """Which live calls keep tool progress out of their bound chat."""

    def __init__(self, bindings: Callable[[], dict[int, Any]], live: Callable[[int], bool]):
        self._bindings, self._live = bindings, live
        self._quiet: set[int] = set()

    def join(self, guild_id: int, discord_cfg: dict[str, Any]) -> None:
        """The call in ``guild_id`` joined: take its ``discord.voice_quiet_progress`` switch."""
        if discord_cfg.get("voice_quiet_progress", True) is False:
            self._quiet.discard(guild_id)
        else:
            self._quiet.add(guild_id)

    def forget(self, guild_id: int) -> None:
        self._quiet.discard(guild_id)

    def quiets(self, chat_id: Any) -> bool:
        """True while a call bound to ``chat_id`` is live and was joined with the switch on."""
        return any(str(text_ch_id) == str(chat_id) and gid in self._quiet and self._live(gid)
                   for gid, text_ch_id in list(self._bindings().items()))
