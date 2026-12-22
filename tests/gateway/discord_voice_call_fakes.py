"""A Discord voice call for adapter tests: a timed fake of the mixer's speech-stream API (no
numpy: CI does not install the voice extra) and the real ``VoiceReceiver``, whose buffers
:func:`talk` fills the way Discord's 20 ms packets would."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from gateway.config import Platform, PlatformConfig

GID, CHAT, SPEAKER = 111, 555, "42"
BYTES_PER_SECOND = 48000 * 2 * 2


def pcm_seconds(seconds: float) -> bytes:
    return b"\x01" + b"\x00" * (int(BYTES_PER_SECOND * seconds) // 4 * 4 - 1)


class Child:
    """The mixer speech-stream surface, 'playing' in real time once attached."""

    def __init__(self, name, *, gain=1.0, fade_in_ms=40, hold_gaps=False):
        self.name = name
        self.queued, self.ended, self.detached, self.start = 0.0, False, False, None

    def feed(self, pcm):
        if not self.ended:
            self.queued += len(pcm) / BYTES_PER_SECOND

    def end(self):
        self.ended = True

    def clear(self):
        self.queued = 0.0 if self.start is None else time.monotonic() - self.start

    @property
    def buffered_bytes(self):
        left = self.queued if self.start is None else self.start + self.queued - time.monotonic()
        return int(max(0.0, left) * BYTES_PER_SECOND)

    @property
    def starved(self):
        return not self.ended and self.buffered_bytes == 0


class Mixer:
    def __init__(self):
        self.closed, self.children, self.levels = False, [], []

    def _live(self, c):
        return not (self.closed or c.detached or (c.ended and c.buffered_bytes == 0))

    @property
    def speech_active(self):
        return any(self._live(c) for c in self.children)

    def attach_speech_stream(self, child):
        child.start = time.monotonic()
        self.children.append(child)

    def speech_attached(self, child):
        return child in self.children and self._live(child)

    def detach_speech_stream(self, child):
        child.clear()
        child.end()
        child.detached = True

    def stop_speech(self):
        for child in self.children:
            self.detach_speech_stream(child)

    def set_speech_level(self, level):
        self.levels.append(level)

    def cleanup(self):
        self.stop_speech()
        self.closed = True


MODULE = SimpleNamespace(decode_to_pcm=lambda path: pcm_seconds(float(path)), BYTES_PER_MS=192, StreamSpeechChild=Child)


def call(speakers=False, barge_in=True, announcements=True, streamed=True):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    from plugins.platforms.discord.voice.receiver import VoiceReceiver
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform, adapter.config = Platform.DISCORD, PlatformConfig(enabled=True, extra={})
    adapter._client, adapter.gateway_runner = MagicMock(), None
    adapter._allowed_user_ids, adapter._allowed_role_ids = {SPEAKER}, set()  # who may talk to the bot
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0}
    adapter._voice_text_channels, adapter._voice_timeout_tasks = {GID: CHAT}, {}
    adapter._reset_voice_timeout = adapter._cancel_voice_timeout = MagicMock()
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: MODULE)
    receiver, mixer = VoiceReceiver(MagicMock()), Mixer()
    adapter._voice_receivers, adapter._voice_mixers = {GID: receiver}, {GID: mixer}
    adapter._mixer_module = lambda: MODULE
    adapter.is_in_voice_channel = lambda gid: gid in adapter._voice_mixers
    adapter.voice_mic_guard.join(GID, {"voice_barge_in": barge_in})  # what joining reads from config
    adapter.voice_announcer.join(GID, announcements)
    adapter.voice_streamed_speech.join(GID, {"voice_streamed_speech": streamed})
    if speakers:
        assert adapter.set_voice_speaker_mode(GID, True)
    return adapter, receiver, mixer


async def talk(receiver, seconds, ssrc=7, user=int(SPEAKER)):
    """``user`` speaking for ``seconds``: a 20 ms PCM frame lands in the receiver every 20 ms."""
    receiver.map_ssrc(ssrc, user)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with receiver._lock:
            receiver._buffers[ssrc].extend(b"\x00" * (BYTES_PER_SECOND // 50))
            receiver._last_packet_time[ssrc] = time.monotonic()
        await asyncio.sleep(0.02)  # health: allow HX013 -- Discord's packet cadence is what is simulated
