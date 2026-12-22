"""A Discord call's trace (the gateway's ``CallTrace``, handed over at join): the receiver stamps the
end of each utterance and ends the trace when it stops (the call ended), the mixer stamps the first
speech the call hears, and the delivery ledger stamps the end of each reply.

Fork-owned mixin of ``DiscordAdapter`` (through ``DiscordCallSpeechMixin``). The trace is duck-typed:
this plugin never imports the gateway's call policy. The receiver owns the call's trace, so it goes
with the receiver when the call ends.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any, Optional


class DiscordCallTraceMixin:
    if TYPE_CHECKING:  # the adapter's
        _voice_receivers: dict[int, Any]
        _voice_mixers: dict[int, Any]
        _voice_text_channels: dict[int, int]

    def attach_voice_call_trace(self, guild_id: int, trace: Any) -> bool:
        """Hand the live call in ``guild_id`` its trace. False when there is no call, or it already
        has one (a rejoin of a live call)."""
        receiver = self._voice_receivers.get(guild_id)
        if receiver is None or getattr(receiver, "call_trace", None) is not None:
            return False
        receiver.call_trace = trace
        if (mixer := self._voice_mixers.get(guild_id)) is not None:
            mixer.on_speech_heard = functools.partial(trace.mark, "first_audio")
        return True

    def voice_call_trace(self, guild_id: Optional[int]) -> Any:
        """The trace of the live call in ``guild_id``, or None."""
        return getattr(self._voice_receivers.get(guild_id), "call_trace", None)

    def voice_call_trace_for_chat(self, chat_id: Any) -> Any:
        """The trace of the live call bound to text channel ``chat_id``, or None."""
        for guild_id, text_ch_id in list(self._voice_text_channels.items()):
            if str(text_ch_id) == str(chat_id):
                return self.voice_call_trace(guild_id)
        return None


def reply_ended(adapter: Any, guild_id: int, heard_seconds: Optional[float]) -> None:
    """A reply in ``guild_id``'s call finished playing or was cut, after ``heard_seconds`` heard."""
    get = getattr(adapter, "voice_call_trace", None)
    trace = get(guild_id) if callable(get) else None
    if trace is not None:
        trace.reply_heard(heard_seconds or 0.0)
        trace.mark("reply_end")
