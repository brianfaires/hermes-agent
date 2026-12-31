"""Live transcription in a Discord call: the wait after someone stops talking follows how their live
transcript ends, the live transcript is what reaches the gateway, and an utterance whose session
cannot open or fails is uploaded as before. The STT session is a fake: no network."""

from __future__ import annotations

import logging
import re
import struct
import sys
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy
from gateway.config import PlatformConfig
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice.live_listen import CallListening
from plugins.platforms.discord.voice.receiver import VoiceReceiver

_GUILD, _SSRC, _USER, _BOT = 1, 100, 42, 9999
_SECOND_48K_STEREO = VoiceReceiver.SAMPLE_RATE * VoiceReceiver.CHANNELS * 2
_SECOND_48K_MONO = VoiceReceiver.SAMPLE_RATE * 2


@pytest.fixture(autouse=True)
def _transport_decrypt(monkeypatch):
    """Route the receiver's in-function ``import nacl.secret`` to a pass-through Aead."""
    secret = types.ModuleType("nacl.secret")
    secret.Aead = lambda key: SimpleNamespace(decrypt=lambda data, aad, nonce: b"\xf8\xff\xfe")
    nacl = types.ModuleType("nacl")
    nacl.secret = secret
    monkeypatch.setitem(sys.modules, "nacl", nacl)
    monkeypatch.setitem(sys.modules, "nacl.secret", secret)


class _Session:
    """A live STT session: what it has heard so far, and what finalize returns."""

    def __init__(self, heard: str, final: dict | None = None) -> None:
        self.heard, self.audio, self.cancelled, self.rate = heard, bytearray(), False, 16000
        self.final = final or {"success": True, "transcript": heard, "provider": "fake"}

    def set_input_rate(self, rate: int) -> None:
        self.rate = rate

    def partial_transcript(self) -> str:
        return self.heard

    def push_audio(self, pcm: bytes) -> None:
        self.audio.extend(pcm)

    def finalize(self, timeout: float = 20.0) -> dict:
        return self.final

    def cancel(self) -> None:
        self.cancelled = True


async def _call_with_speech(session: _Session | None):
    """A call wired with live transcription, after one second of speech from an allowed user."""
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._voice_input_callback = AsyncMock()
    adapter._voice_text_channels = {_GUILD: 700}
    adapter._is_allowed_user = MagicMock(return_value=True)

    async def open_stream():
        return session

    adapter._voice_listen_policy = AsyncMock(return_value=ListenPolicy(EndpointWaits(), open_stream))
    conn = SimpleNamespace(secret_key=bytes(32), dave_session=None, dave_protocol_version=0,
                           dave_downgraded=False, dave_pending_transitions={}, ssrc=_BOT, hook=None, ws=None,
                           add_socket_listener=lambda cb: None, remove_socket_listener=lambda cb: None)
    receiver = VoiceReceiver(SimpleNamespace(_connection=conn, channel=None, user=None))
    receiver.start()
    receiver.map_ssrc(_SSRC, _USER)
    adapter._voice_receivers[_GUILD] = receiver
    listening = CallListening(adapter, _GUILD, receiver)
    await listening.tick()  # the call starts: its listening policy is read
    decoder = MagicMock()
    decoder.decode.return_value = bytes(_SECOND_48K_STEREO)
    receiver._decoders[_SSRC] = decoder
    receiver._on_packet(struct.pack(">BBHII", 0x80, 0x78, 1, 960, _SSRC) + bytes(20) + b"\x00\x00\x00\x01")
    await listening.tick()  # the speech reaches the listener, which opens the session
    return adapter, receiver, listening


def _ended_after(receiver: VoiceReceiver, silence_s: float) -> list[tuple[int, bytes]]:
    receiver._last_packet_time[_SSRC] = time.monotonic() - silence_s
    return receiver.check_silence()


async def _deliver(adapter: DiscordAdapter, utterances, upload: str = "uploaded words") -> MagicMock:
    with patch("plugins.platforms.discord.voice.receiver.VoiceReceiver.pcm_to_wav"), \
         patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": upload}) as uploaded:
        for user_id, pcm in utterances:
            await adapter._process_voice_input(_GUILD, user_id, pcm, 700)
    return uploaded


@pytest.mark.asyncio
async def test_a_finished_sentence_ends_at_the_short_wait_on_its_live_transcript():
    session = _Session("What's the weather in Paris?")
    adapter, receiver, listening = await _call_with_speech(session)
    # That speaker's second of audio, one channel at Discord's rate, which the session downsamples.
    assert (session.rate, len(session.audio)) == (VoiceReceiver.SAMPLE_RATE, _SECOND_48K_MONO)
    listening._streams[_SSRC].fed_at -= 1.0  # a second of Discord silence since
    await listening.tick()
    assert 2 * _SECOND_48K_MONO <= len(session.audio) < 2.1 * _SECOND_48K_MONO  # ...is fed as silence
    assert _ended_after(receiver, 0.6) == []
    utterances = _ended_after(receiver, 0.75)  # finished_ms = 700
    uploaded = await _deliver(adapter, utterances)
    uploaded.assert_not_called()
    adapter._voice_input_callback.assert_awaited_once_with(
        guild_id=_GUILD, user_id=_USER, transcript="What's the weather in Paris?")


@pytest.mark.asyncio
async def test_a_sentence_ending_in_and_waits_the_long_wait():
    adapter, receiver, _listening = await _call_with_speech(_Session("I want to check the logs and"))
    assert _ended_after(receiver, 1.6) == []  # longer than the flat 1.5 s
    assert _ended_after(receiver, 4.9) == []
    utterances = _ended_after(receiver, 5.1)  # unfinished_ms = 5000
    assert [user for user, _pcm in utterances] == [_USER]
    await _deliver(adapter, utterances)
    adapter._voice_input_callback.assert_awaited_once_with(
        guild_id=_GUILD, user_id=_USER, transcript="I want to check the logs and")


@pytest.mark.asyncio
@pytest.mark.parametrize("session", [
    None,                                                                   # the session cannot open
    _Session("check the logs", {"success": False, "transcript": "", "error": "socket closed"}),
    _Session("check the logs", {"success": True, "transcript": ""}),        # heard nothing
], ids=["no-session", "failed", "empty"])
async def test_an_utterance_whose_live_session_fails_is_uploaded(session):
    adapter, receiver, _listening = await _call_with_speech(session)
    utterances = _ended_after(receiver, 1.6 if session is None else 0.75)  # no session: the flat 1.5 s
    assert [user for user, _pcm in utterances] == [_USER]
    uploaded = await _deliver(adapter, utterances)
    uploaded.assert_called_once()
    adapter._voice_input_callback.assert_awaited_once_with(
        guild_id=_GUILD, user_id=_USER, transcript="uploaded words")


def _level(seconds: float, amplitude: int) -> bytes:
    """48 kHz stereo at a constant level: ``amplitude`` with alternating sign, both channels."""
    return struct.pack("<4h", *[amplitude] * 2, *[-amplitude] * 2) * int(seconds * VoiceReceiver.SAMPLE_RATE / 2)


async def _loudness_line(caplog, pcm: bytes) -> str:
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._voice_input_callback = AsyncMock()
    adapter._voice_text_channels = {_GUILD: 700}
    with caplog.at_level(logging.INFO, logger="plugins.platforms.discord.voice.live_listen"):
        await _deliver(adapter, [(_USER, pcm)])
    adapter._voice_input_callback.assert_awaited_once()  # measuring never costs the utterance
    [line] = [r.getMessage() for r in caplog.records if "loudness" in r.getMessage()]
    return line


@pytest.mark.asyncio
async def test_the_log_shows_how_loud_an_utterance_started_against_the_rest(caplog):
    line = await _loudness_line(caplog, _level(0.4, 100) + _level(0.4, 1000) + _level(2.0, 10000))
    first, second, rest = map(float, re.search(r"0\.4s (\S+), next 0\.4s (\S+), rest (\S+) dBFS", line).groups())
    assert "audio 2.80s" in line and f"user={_USER}" in line
    assert rest - first == pytest.approx(40, abs=0.2) and rest - second == pytest.approx(20, abs=0.2)
    assert rest == pytest.approx(-10.3, abs=0.1)


@pytest.mark.asyncio
async def test_a_silent_or_very_short_utterance_is_measured_too(caplog):
    line = await _loudness_line(caplog, bytes(_SECOND_48K_STEREO // 2))
    assert "audio 0.50s; first 0.4s -90.3, next 0.4s -90.3, rest n/a dBFS" in line
