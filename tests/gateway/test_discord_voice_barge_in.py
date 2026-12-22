"""Talking over the bot in a Discord call (barge-in, ``voice/mic_guard.py``).

With barge-in on (the default, read when the bot joins), the mic stays open while the bot talks:
continuous speech stops the reply and the delivery ledger records the cut; a short backchannel
("mm-hmm") only ducks it and its audio is dropped; a progress line is cut the same way. In speaker
mode (``/voice speakers on``) the receiver is paused while the bot talks, so the call's speakers
never feed the bot its own voice.

The adapter runs against a timed fake of the mixer's speech-stream API (no numpy: CI does not
install the voice extra) and the real ``VoiceReceiver``, whose buffers the test fills the way
Discord's 20 ms packets would.
"""

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from tests.waiting import async_wait_until

GID, CHAT, SPEAKER = 111, 555, "42"
_BYTES_PER_SECOND = 48000 * 2 * 2


def _pcm(seconds: float) -> bytes:
    return b"\x01" + b"\x00" * (int(_BYTES_PER_SECOND * seconds) // 4 * 4 - 1)


class _Child:
    """The mixer speech-stream surface, 'playing' in real time once attached."""

    def __init__(self, name, *, gain=1.0, fade_in_ms=40, hold_gaps=False):
        self.queued, self.ended, self.detached, self.start = 0.0, False, False, None

    def feed(self, pcm):
        if not self.ended:
            self.queued += len(pcm) / _BYTES_PER_SECOND

    def end(self):
        self.ended = True

    def clear(self):
        self.queued = 0.0 if self.start is None else time.monotonic() - self.start

    @property
    def buffered_bytes(self):
        left = self.queued if self.start is None else self.start + self.queued - time.monotonic()
        return int(max(0.0, left) * _BYTES_PER_SECOND)

    @property
    def starved(self):
        return not self.ended and self.buffered_bytes == 0


class _Mixer:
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


_MODULE = SimpleNamespace(decode_to_pcm=lambda path: _pcm(float(path)), BYTES_PER_MS=192, StreamSpeechChild=_Child)


def _call(speakers=False, barge_in=True):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    from plugins.platforms.discord.voice.receiver import VoiceReceiver
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform, adapter.config = Platform.DISCORD, PlatformConfig(enabled=True, extra={})
    adapter._client, adapter.gateway_runner = MagicMock(), None
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0}
    adapter._voice_text_channels, adapter._voice_timeout_tasks = {GID: CHAT}, {}
    adapter._reset_voice_timeout = adapter._cancel_voice_timeout = MagicMock()
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: _MODULE)
    receiver, mixer = VoiceReceiver(MagicMock()), _Mixer()
    adapter._voice_receivers, adapter._voice_mixers = {GID: receiver}, {GID: mixer}
    adapter.voice_mic_guard.join(GID, {"voice_barge_in": barge_in})  # what joining reads from config
    if speakers:
        assert adapter.set_voice_speaker_mode(GID, True)
    return adapter, receiver, mixer


async def _talk(receiver, seconds, ssrc=7):
    """Someone speaking for ``seconds``: a 20 ms PCM frame lands in the receiver every 20 ms."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with receiver._lock:
            receiver._buffers[ssrc].extend(b"\x00" * (_BYTES_PER_SECOND // 50))
            receiver._last_packet_time[ssrc] = time.monotonic()
        await asyncio.sleep(0.02)  # health: allow HX013 -- Discord's packet cadence is what is simulated


async def _reply(adapter, mixer, seconds):
    from plugins.platforms.discord.voice import delivery
    from plugins.platforms.discord.voice.streamed_reply import play_clips

    async def clips():
        yield str(seconds)

    with delivery.reply_speaker(SPEAKER):
        return await play_clips(adapter, _MODULE, GID, mixer, clips())


@pytest.mark.asyncio
async def test_talking_over_a_reply_stops_it_and_the_ledger_shows_the_cut():
    adapter, receiver, mixer = _call()
    reply = asyncio.ensure_future(_reply(adapter, mixer, 20.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    talking = asyncio.ensure_future(_talk(receiver, 1.5))
    assert await asyncio.wait_for(reply, 5) is True  # stopped long before its 20 s ran out
    assert not receiver._paused and mixer.levels[0] == 0.3  # mic open; ducked before it stopped
    notice = adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert "CUT OFF" in notice and "someone started talking over it" in notice
    await talking
    assert receiver.check_silence() == [] and receiver._buffers[7]  # their words stay, to become a turn


@pytest.mark.asyncio
async def test_a_backchannel_only_ducks_the_reply_and_is_dropped():
    adapter, receiver, mixer = _call()
    reply = asyncio.ensure_future(_reply(adapter, mixer, 3.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await _talk(receiver, 0.3)  # "mm-hmm"
    assert await asyncio.wait_for(reply, 5) is True
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert 0.3 in mixer.levels and mixer.levels[-1] == 1.0  # ducked, then back to full volume
    assert not any(receiver._buffers.values())  # never becomes a turn


@pytest.mark.asyncio
async def test_speaker_mode_drops_mic_audio_while_the_bot_talks():
    adapter, receiver, mixer = _call(speakers=True)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 1.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    assert receiver._paused  # VoiceReceiver._on_packet drops every packet while paused
    receiver._running = True
    receiver._on_packet(b"\x80\x78" + b"\x00" * 30)
    assert not receiver._buffers and receiver._packet_debug_count == 0
    assert await asyncio.wait_for(reply, 5) is True
    assert not receiver._paused  # open again once the bot stops talking
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert adapter.set_voice_speaker_mode(GID, False) and not adapter.set_voice_speaker_mode(999, True)


@pytest.mark.asyncio
async def test_a_progress_line_is_cut_when_someone_talks(caplog):
    adapter, receiver, mixer = _call()
    lines = adapter.voice_progress_lines
    ticket = lines.reserve(GID)
    line = asyncio.ensure_future(lines.play(ticket, "20.0"))
    await async_wait_until(lambda: mixer.speech_active, what="line playing")
    with caplog.at_level(logging.INFO):
        talking = asyncio.ensure_future(_talk(receiver, 1.0))
        assert await asyncio.wait_for(line, 5) is True
    assert ticket.cut_reason == "someone started talking over it" and ticket.delivery[0]
    assert "Voice progress line cut: someone started talking" in caplog.text
    await talking


@pytest.mark.asyncio
async def test_barge_in_off_keeps_the_mic_closed_as_before():
    adapter, receiver, mixer = _call(barge_in=False)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 0.5))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    assert receiver._paused
    assert await asyncio.wait_for(reply, 5) is True and not receiver._paused


def test_voice_speakers_command_sets_speaker_mode_for_the_bound_call():
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    calls = []
    adapter = SimpleNamespace(set_voice_speaker_mode=lambda gid, on: calls.append((gid, on)) or gid == GID)
    runner = object.__new__(GatewayRunner)
    runner._delivery_adapter_for = lambda source: adapter
    event = SimpleNamespace(source=SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), chat_type="group"))
    runner._voice_ack_guild_for = lambda source: GID
    assert "Speaker mode on" in runner._voice_speakers_command(event, ["on"])
    assert "Speaker mode off" in runner._voice_speakers_command(event, ["off"])
    assert "Usage" in runner._voice_speakers_command(event, [])
    runner._voice_ack_guild_for = lambda source: None  # no call bound to this chat
    assert runner._voice_speakers_command(event, ["on"]) == "Not in a voice channel."
    assert calls == [(GID, True), (GID, False)]
