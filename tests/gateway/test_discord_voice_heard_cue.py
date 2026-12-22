"""The "heard you" cue in a mixed Discord call (plugins/platforms/discord/voice/heard_cue.py, the mixer's
cue lane in voice_mixer.py): a short tick plays when the call takes an utterance, is mixed without
ducking, and never holds back the next spoken item (the ``speech_gap_seconds`` gap counts from the
last speech, not from the cue). ``discord.voice_fx.heard_cue: false`` turns it off for the next call.

No numpy (the optional "voice" extra CI does not install): with nothing else playing, the cue's frames
go out as they are, and played-out speech is simulated as in test_discord_voice_speech_gap.py.
"""

import os
import sys
from types import SimpleNamespace

from hermes_constants import get_hermes_home

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm

from plugins.platforms.discord.voice.heard_cue import DiscordHeardCueMixin

GUILD = 111
BPS = vm.BYTES_PER_MS * 1000


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def _voice(seconds):
    return b"\x01\x00" * (int(seconds * BPS) // 2)


def _lead_silence(pcm: bytes) -> float:
    return (len(pcm) - len(pcm.lstrip(b"\x00"))) / BPS


def test_the_cue_is_mixed_without_ducking_or_counting_as_speech():
    mixer = vm.VoiceMixer(speech_gap_seconds=1.0)
    cue = vm.heard_cue_pcm()
    assert len(cue) == vm.BYTES_PER_MS * vm.HEARD_CUE_MS and cue.strip(b"\x00")

    mixer.play_cue(cue)
    played = b"".join(mixer.read() for _ in range(len(cue) // vm.FRAME_SIZE))

    assert played == cue
    assert not mixer.speech_active  # no duck, no "speech playing" for acks to wait on
    assert mixer.read() == vm.SILENCE_FRAME


def test_speech_after_the_cue_is_not_held_back():
    clock = Clock()
    mixer = vm.VoiceMixer(speech_gap_seconds=1.0, clock=clock)
    reply = mixer.play_speech(_voice(0.2))
    reply._pos = len(reply._pcm)
    mixer.read()  # the reply played out at t=100.0: the 1 s gap counts from here

    clock.now = 100.5
    mixer.play_cue(vm.heard_cue_pcm())  # the person spoke again; the call ticks
    mixer.read()
    clock.now = 101.0
    nxt = mixer.play_speech(_voice(0.2))

    assert _lead_silence(nxt._pcm) == 0.0  # a full second since the reply: nothing added for the cue


class _Adapter(DiscordHeardCueMixin):
    def __init__(self):
        self.config = SimpleNamespace(extra={})
        self.mixer = vm.VoiceMixer()
        self.receiver = object()
        self._voice_mixers = {GUILD: self.mixer}
        self._voice_receivers = {GUILD: self.receiver}

    def _mixer_module(self):
        return vm


def _cue_queued(adapter) -> bool:
    return adapter.mixer.read() != vm.SILENCE_FRAME


def test_the_cue_plays_on_a_taken_utterance_until_switched_off_for_the_next_call():
    adapter = _Adapter()
    adapter.play_heard_cue(GUILD)
    assert _cue_queued(adapter)

    (get_hermes_home() / "config.yaml").write_text("discord:\n  voice_fx:\n    heard_cue: false\n", encoding="utf-8")
    adapter.mixer = adapter._voice_mixers[GUILD] = vm.VoiceMixer()
    adapter.play_heard_cue(GUILD)
    assert _cue_queued(adapter)  # the switch is read once per call: this call keeps its cue

    adapter._voice_receivers[GUILD] = object()  # the next call
    adapter.mixer = adapter._voice_mixers[GUILD] = vm.VoiceMixer()
    adapter.play_heard_cue(GUILD)
    assert not _cue_queued(adapter)
