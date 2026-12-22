"""An utterance is dispatched only into the conversation it was captured for.

``_process_voice_input`` awaits WAV conversion and STT, then the gateway callback reads the guild's
binding as it is at that moment. A ``/voice join`` from another text channel during transcription
rewrote the binding, and the old utterance became a turn in the new conversation, with its prompt,
skills and replies. The listen loop transcribes a poll batch serially, so a later utterance of the
same batch must keep the binding of the batch, not one set during an earlier utterance's STT.
Speech the receiver still buffers when the binding moves is dropped too: a poll or leave flush
after the move must not stamp it with the new binding. A programmatic ``join_voice_channel`` while
already connected applies the requested binding the same way, rather than keeping the old one.
An automatic join (``only_if_disconnected=True``) never moves or rebinds a live connection, and a
plugin join it makes is adopted as the chat's voice session the way ``/voice join`` is.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SessionSource
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_voice import GatewayVoiceMixin
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice.receiver import VoiceReceiver

_GUILD, _USER = 1, 42


class _OneBatchReceiver:
    """One check_silence() batch of two utterances, both completed while bound to channel 700."""

    def __init__(self) -> None:
        self._running = True

    def check_silence(self) -> list[tuple[int, bytes]]:
        self._running = False
        return [(_USER, b"\x00" * 9600), (_USER + 1, b"\x00" * 9600)]


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_after,dispatched", [
    (700, 2),    # unchanged binding (also leave + rejoin from the same channel)
    (800, 0),    # /voice join from another text channel during the first utterance's STT
])
async def test_transcribed_utterance_keeps_its_captured_binding(bound_after: int, dispatched: int) -> None:
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._voice_text_channels = {_GUILD: 700}
    adapter._voice_receivers[_GUILD] = cast(VoiceReceiver, _OneBatchReceiver())
    adapter._voice_input_callback = callback = AsyncMock()
    adapter._is_allowed_user = MagicMock(return_value=True)
    adapter._reset_voice_timeout = MagicMock()
    started, release = threading.Event(), threading.Event()

    def transcribe(_path: str) -> dict[str, object]:
        started.set()
        release.wait(5)
        return {"success": True, "transcript": "what broke on the ingest box"}

    with patch("plugins.platforms.discord.voice.receiver.VoiceReceiver.pcm_to_wav"), \
         patch("speech.transcription.transcriber.transcribe_audio", side_effect=transcribe):
        task = asyncio.ensure_future(adapter._voice_listen_loop(_GUILD))
        while not started.is_set():
            await asyncio.sleep(0.01)
        adapter._voice_text_channels[_GUILD] = bound_after
        release.set()
        await task

    assert callback.await_count == dispatched


_SSRC, _BYTES_PER_SECOND = 7, 48000 * 2 * 2


def _speak(receiver: VoiceReceiver, seconds: float) -> None:
    """Decoded PCM arriving for one speaker, as the packet hook appends it."""
    with receiver._lock:
        receiver._buffers[_SSRC].extend(b"\x01\x00" * int(seconds * _BYTES_PER_SECOND / 2))
        receiver._last_packet_time[_SSRC] = time.monotonic()


def _fall_silent(receiver: VoiceReceiver) -> None:
    receiver._last_packet_time[_SSRC] = time.monotonic() - 2 * receiver.SILENCE_THRESHOLD


async def _voice_join_from(adapter: DiscordAdapter, chat_id: str, tmp_path: Path) -> None:
    """``/voice join`` through the gateway handler while the bot is already in the voice channel."""
    runner = GatewayVoiceMixin()
    runner._delivery_adapter_for = MagicMock(return_value=adapter)
    runner._adapter_profile_for_source = MagicMock(return_value=None)
    runner.adapters, runner._voice_mode = {}, {}
    runner._VOICE_MODE_PATH = tmp_path / "gateway_voice_mode.json"
    runner._session_db, runner.session_store = None, MagicMock()
    runner._is_user_authorized = MagicMock(return_value=True)
    runner._session_key_for_source = MagicMock(return_value="agent:main:discord:group:1")
    platform = MagicMock()
    platform.value = "discord"
    source = SessionSource(chat_id=chat_id, user_id="owner", platform=platform)
    source.thread_id = None
    event = MessageEvent(text="/voice join", message_type=MessageType.TEXT, source=source)
    event.raw_message = SimpleNamespace(guild_id=_GUILD, guild=None)
    runner.adapters[platform] = adapter
    adapter.get_user_voice_channel = AsyncMock(return_value=SimpleNamespace(name="General"))
    adapter.join_voice_channel = AsyncMock(return_value=True)
    await runner._handle_voice_channel_join(event)


def _listening_adapter() -> tuple[DiscordAdapter, VoiceReceiver]:
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    receiver = VoiceReceiver(SimpleNamespace())
    receiver._ssrc_to_user[_SSRC] = _USER
    adapter._voice_receivers[_GUILD] = receiver
    adapter._voice_text_channels = {_GUILD: 700}
    adapter._is_allowed_user = MagicMock(return_value=True)
    adapter._reset_voice_timeout = MagicMock()
    return adapter, receiver


async def _transcribed_pcm(adapter: DiscordAdapter, drain: Callable[[], Awaitable[None]]) -> tuple[int, list[int]]:
    """Run *drain* with STT stubbed; return (callback dispatches, PCM length of each converted utterance)."""
    converted: list[int] = []
    adapter._voice_input_callback = callback = AsyncMock()
    with patch("plugins.platforms.discord.voice.receiver.VoiceReceiver.pcm_to_wav",
               side_effect=lambda pcm, path: converted.append(len(pcm))), \
         patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": "what broke on the ingest box"}):
        await drain()
    return callback.await_count, converted


async def _one_poll(adapter: DiscordAdapter, receiver: VoiceReceiver) -> None:
    receiver._running = True
    check = receiver.check_silence

    def once() -> list[tuple[int, bytes]]:
        receiver._running = False
        return check()
    receiver.check_silence = MagicMock(side_effect=once)
    await adapter._voice_listen_loop(_GUILD)


@pytest.mark.asyncio
@pytest.mark.parametrize("join_from,reaching", [
    ("800", []),                                  # another text channel: the buffered speech is dropped
    ("700", [int(0.6 * _BYTES_PER_SECOND)]),     # same channel rejoin keeps it
])
async def test_speech_buffered_across_a_rebind_is_not_stamped_with_the_new_binding(
    join_from: str, reaching: list[int], tmp_path: Path,
) -> None:
    adapter, receiver = _listening_adapter()
    _speak(receiver, 0.6)
    await _voice_join_from(adapter, join_from, tmp_path)
    _fall_silent(receiver)
    assert await _transcribed_pcm(adapter, lambda: _one_poll(adapter, receiver)) == (len(reaching), reaching)


@pytest.mark.asyncio
async def test_speech_spanning_a_rebind_reaches_the_new_channel_without_the_earlier_samples(
    tmp_path: Path,
) -> None:
    adapter, receiver = _listening_adapter()
    _speak(receiver, 0.3)
    await _voice_join_from(adapter, "800", tmp_path)
    _speak(receiver, 0.6)
    _fall_silent(receiver)
    assert await _transcribed_pcm(adapter, lambda: _one_poll(adapter, receiver)) == (1, [int(0.6 * _BYTES_PER_SECOND)])


@pytest.mark.asyncio
@pytest.mark.parametrize("join_from,reaching", [
    ("800", []),
    ("700", [int(0.6 * _BYTES_PER_SECOND)]),
])
async def test_leave_after_a_rebind_does_not_flush_old_speech_into_the_new_channel(
    join_from: str, reaching: list[int], tmp_path: Path,
) -> None:
    adapter, receiver = _listening_adapter()
    _speak(receiver, 0.6)  # still speaking: the leave flush, not silence, emits it
    await _voice_join_from(adapter, join_from, tmp_path)
    assert await _transcribed_pcm(adapter, lambda: adapter.leave_voice_channel(_GUILD)) == (len(reaching), reaching)


class _ConnectedVoiceClient:
    def __init__(self, channel_id: int) -> None:
        self.channel = SimpleNamespace(id=channel_id)
        self.move_to = AsyncMock(side_effect=lambda channel: setattr(self, "channel", channel))

    def is_connected(self) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("voice_channel,text_channel,source,bound_source,reaching", [
    (900, 800, None, None, []),                                   # same voice channel, other text channel
    (901, 800, None, None, []),                                   # move, other text channel
    (901, 800, {"chat_id": "800"}, {"chat_id": "800"}, []),        # move with the new channel's source
    (900, 700, None, {"chat_id": "700"}, [int(0.6 * _BYTES_PER_SECOND)]),  # same text channel keeps all
], ids=["same-voice-channel", "move", "move-with-source", "same-text-channel"])
async def test_a_programmatic_join_while_connected_applies_the_requested_binding(
    voice_channel: int, text_channel: int, source: dict | None, bound_source: dict | None, reaching: list[int],
) -> None:
    adapter, receiver = _listening_adapter()
    adapter._client = MagicMock()
    adapter._voice_clients[_GUILD] = vc = _ConnectedVoiceClient(900)
    adapter._voice_sources[_GUILD] = {"chat_id": "700"}
    _speak(receiver, 0.6)
    target = SimpleNamespace(id=voice_channel, guild=SimpleNamespace(id=_GUILD))
    with patch("plugins.platforms.discord.adapter.DISCORD_AVAILABLE", True):
        assert await adapter.join_voice_channel(target, text_channel_id=text_channel, source=source)
    assert vc.move_to.await_count == (voice_channel != 900)
    assert adapter._voice_text_channels[_GUILD] == text_channel
    assert adapter._voice_sources.get(_GUILD) == bound_source
    _fall_silent(receiver)
    assert await _transcribed_pcm(adapter, lambda: _one_poll(adapter, receiver)) == (len(reaching), reaching)


@pytest.mark.asyncio
@pytest.mark.parametrize("conditional", [True, False], ids=["conditional", "default"])
@pytest.mark.parametrize("target_id", [900, 901], ids=["same-channel", "other-channel"])
async def test_join_waiting_for_manual_connection_preserves_its_binding(conditional, target_id):
    """Manual connect wins the guild lock after the automatic caller saw no connection."""
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._client = MagicMock()
    adapter._voice_fx_cfg = {"enabled": False}
    adapter._reset_voice_timeout = MagicMock()
    adapter._voice_listen_loop = AsyncMock()
    adapter.discard_pending_voice_input = MagicMock()
    started, release = asyncio.Event(), asyncio.Event()
    vc = _ConnectedVoiceClient(900)

    async def connect():
        started.set()
        await release.wait()
        return vc

    manual_channel = SimpleNamespace(id=900, guild=SimpleNamespace(id=_GUILD), connect=AsyncMock(side_effect=connect))
    target = SimpleNamespace(id=target_id, guild=manual_channel.guild, connect=AsyncMock(side_effect=connect))
    with patch("plugins.platforms.discord.adapter.DISCORD_AVAILABLE", True), \
         patch("plugins.platforms.discord.adapter.VoiceReceiver"):
        manual = asyncio.create_task(adapter.join_voice_channel(
            manual_channel, text_channel_id=700, source={"chat_id": "700"}))
        await started.wait()
        assert not adapter.is_in_voice_channel(_GUILD)
        options = {"only_if_disconnected": True} if conditional else {}
        automatic = asyncio.create_task(adapter.join_voice_channel(
            target, text_channel_id=800, source={"chat_id": "800"}, **options))
        try:
            await asyncio.sleep(0)  # allow the second caller to reach the held guild lock
            release.set()
            assert await manual is True
            assert await automatic is (not conditional)
        finally:
            release.set()
            await asyncio.gather(manual, automatic, return_exceptions=True)
            await asyncio.gather(*adapter._voice_listen_tasks.values())
    assert manual_channel.connect.await_count == 1 and target.connect.await_count == 0
    assert vc.move_to.await_count == (not conditional and target_id != 900)
    assert adapter._voice_text_channels[_GUILD] == (700 if conditional else 800)
    assert adapter._voice_sources[_GUILD] == {"chat_id": "700" if conditional else "800"}
    assert adapter._reset_voice_timeout.call_count == (1 if conditional else 2)
    assert adapter.discard_pending_voice_input.call_count == (0 if conditional else 1)


@pytest.mark.asyncio
async def test_conditional_join_when_disconnected_binds_native_receiver():
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._client = MagicMock()
    adapter._voice_fx_cfg = {"enabled": False}
    adapter._reset_voice_timeout = MagicMock()
    adapter._voice_listen_loop = AsyncMock()
    channel = SimpleNamespace(id=900, guild=SimpleNamespace(id=_GUILD),
                              connect=AsyncMock(return_value=_ConnectedVoiceClient(900)))
    with patch("plugins.platforms.discord.adapter.DISCORD_AVAILABLE", True), \
         patch("plugins.platforms.discord.adapter.VoiceReceiver") as receiver:
        assert await adapter.join_voice_channel(
            channel, text_channel_id=700, source={"chat_id": "700"}, only_if_disconnected=True)
        receiver.return_value.start.assert_called_once()
        await asyncio.gather(*adapter._voice_listen_tasks.values())
    assert adapter._voice_text_channels[_GUILD] == 700
    assert adapter._voice_sources[_GUILD] == {"chat_id": "700"}


# -- A plugin auto-join is adopted as the chat's voice session (adapter.acknowledge_voice_join). --

def _bound_call_adapter() -> SimpleNamespace:
    """A Discord bot whose call in guild 1 is bound to text chat 10 with a mixer installed."""
    return SimpleNamespace(
        _voice_text_channels={_GUILD: 10}, voice_mixer_active=lambda guild: True,
        _auto_tts_disabled_chats=set(), _auto_tts_enabled_chats=set(),
        _voice_input_callback=None, _on_voice_disconnect=None, _voice_mode_getter=None)


def _adopting_runner(adapter, tmp_path: Path) -> GatewayVoiceMixin:
    runner = GatewayVoiceMixin()
    runner._delivery_adapter_for = runner._adapter_for_source = MagicMock(return_value=adapter)
    runner._adapter_profile_for_source = MagicMock(return_value="second")
    runner._voice_mode = {}
    runner._VOICE_MODE_PATH = tmp_path / "gateway_voice_mode.json"
    return runner


def _joined_source(chat: str = "10") -> dict:
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="channel", profile="second").to_dict()


def _ack_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "acknowledgement skipped" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted,event", [(False, "join"), (True, "restart_join")])
async def test_auto_join_adopts_voice_session_over_persisted_voice_off(tmp_path, caplog, restarted, event):
    """Regression: a plugin auto-join onto a text channel with a persisted ``/voice off`` (written by
    every ``/voice leave`` and inactivity timeout) was silently mute: no spoken replies to the call."""
    adapter = _bound_call_adapter()
    runner = _adopting_runner(adapter, tmp_path)
    runner._voice_mode["second:discord:10"] = "off"
    adapter._auto_tts_disabled_chats.add("10")
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await runner._acknowledge_voice_join(adapter, _GUILD, _joined_source(), restarted=restarted)
    # Same session state as ``/voice join``: mode persisted, replies spoken, callbacks re-armed
    # (``/voice leave`` clears the transcript callback; timeout cleanup resets the mode to off).
    assert runner._voice_mode["second:discord:10"] == "all"
    assert '"second:discord:10": "all"' in runner._VOICE_MODE_PATH.read_text()
    assert "10" not in adapter._auto_tts_disabled_chats and "10" in adapter._auto_tts_enabled_chats
    assert adapter._voice_input_callback.keywords == {"adapter": adapter}
    assert adapter._on_voice_disconnect.keywords["adapter"] is adapter
    assert adapter._voice_mode_getter("10") == "all"
    # This stand-in bot cannot speak event acks: the skipped acknowledgement is never silent.
    warnings = _ack_warnings(caplog)
    assert len(warnings) == 1 and f"Voice {event} acknowledgement skipped" in warnings[0], warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [
    ("foreign_adapter", "the joining adapter does not deliver for chat 10 (guild=1)"),
    ("moved", "chat 10 is not bound to an active voice call in guild 1"),
    ("no_mixer", "chat 10 is not bound to an active voice call in guild 1"),
])
async def test_rejected_join_changes_no_voice_state_and_warns(tmp_path, caplog, case, reason):
    adapter = _bound_call_adapter()
    runner = _adopting_runner(adapter, tmp_path)
    joining = _bound_call_adapter() if case == "foreign_adapter" else adapter
    if case == "moved":
        adapter._voice_text_channels[_GUILD] = 20
    if case == "no_mixer":
        adapter.voice_mixer_active = lambda guild: False
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        assert not await runner._acknowledge_voice_join(joining, _GUILD, _joined_source(), restarted=False)
    assert runner._voice_mode == {} and joining._voice_input_callback is None
    assert joining._auto_tts_enabled_chats == set()
    warnings = _ack_warnings(caplog)
    assert len(warnings) == 1 and reason in warnings[0], warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_adapter_acknowledge_voice_join_hands_the_admitted_join_to_its_runner(restarted):
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter.gateway_runner = runner = SimpleNamespace(_acknowledge_voice_join=AsyncMock(return_value=True))
    source = _joined_source()
    assert await adapter.acknowledge_voice_join(_GUILD, source=source, restarted=restarted) is True
    runner._acknowledge_voice_join.assert_awaited_once_with(adapter, _GUILD, source, restarted=restarted)


@pytest.mark.asyncio
async def test_adapter_acknowledge_voice_join_without_runner_warns(caplog):
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter.gateway_runner = None
    with caplog.at_level(logging.WARNING):
        assert await adapter.acknowledge_voice_join(_GUILD, source=_joined_source()) is False
    assert "no gateway runner is attached" in caplog.text
