"""The "heard you" cue in a Discord call (``discord.voice_fx.heard_cue``, default on): a short tick on
the mixer's cue lane the moment an allowed speaker's utterance ends, so the person knows the call took
their turn before any acknowledgement or reply. The cue lane neither ducks the bed nor delays the next
speech (``voice_mixer.VoiceMixer.play_cue``).

Fork-owned mixin of ``DiscordAdapter`` (through ``DiscordCallSpeechMixin``). The switch is read once
per call, at its first utterance, so a config edit applies from the next join.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from plugins.platforms.discord.voice_acknowledgements import heard_cue_enabled


class DiscordHeardCueMixin:
    if TYPE_CHECKING:  # the adapter's
        config: Any
        _voice_receivers: dict[int, Any]
        _voice_mixers: dict[int, Any]
        _mixer_module: Callable[[], Any]

    def play_heard_cue(self, guild_id: int) -> None:
        """Tick on the call's mixer (none: no cue) unless the call has the cue switched off."""
        mixer, receiver = self._voice_mixers.get(guild_id), self._voice_receivers.get(guild_id)
        if mixer is None or receiver is None:
            return
        calls = self.__dict__.setdefault("_heard_cue_by_call", {})
        known = calls.get(guild_id)
        if known is None or known[0] is not receiver:  # a new call: read the switch now
            known = calls[guild_id] = (receiver, heard_cue_enabled(getattr(self.config, "extra", None) or {}))
        if known[1]:
            mixer.play_cue(self._mixer_module().heard_cue_pcm())
