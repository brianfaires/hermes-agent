"""Results that finish as the bot leaves a Discord call reach the chat as text, promptly, never as audio.

A background result waiting for a pause when the bot leaves is let go at once (its text posts).
A reply synthesized for the call that is delivered after it ended (voice is off for the chat once
the bot leaves) sends no voice-message attachment, from the runner's voice-reply path or the
adapter's auto-TTS path.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.discord_voice_call_fakes import CHAT, GID, call, talk


def _leaving(adapter, mixer):
    """The adapter state ``leave_voice_channel`` tears down, for a call with no Discord connection."""
    adapter._voice_locks, adapter._voice_listen_tasks, adapter._voice_clients = {}, {}, {}
    adapter._voice_sources, adapter._voice_live_calls = {}, None
    adapter._client = MagicMock(get_guild=lambda gid: None)
    adapter.is_in_voice_channel = lambda gid: gid in adapter._voice_mixers and not adapter._voice_mixers[gid].closed
    adapter._auto_tts_enabled_chats, adapter._auto_tts_disabled_chats = set(), set()
    adapter.send_voice = AsyncMock()


def _runner(adapter):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    return runner


def _event(internal=True):
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), user_id="u1", chat_type="group")
    return MessageEvent(text="[background task finished]", message_type=MessageType.TEXT, source=source,
                        internal=internal)


@pytest.mark.asyncio
async def test_results_finishing_around_a_leave_post_as_text_promptly_with_no_audio():
    adapter, receiver, mixer = call()
    _leaving(adapter, mixer)
    runner = _runner(adapter)
    talking = asyncio.ensure_future(talk(receiver, 10.0))  # nobody pauses: the result keeps waiting
    waiting = asyncio.ensure_future(runner._deliver_voice_reply(_event(), ["0.4"]))
    await asyncio.sleep(0.3)  # health: allow HX013 -- the result is queued behind the talking
    assert not waiting.done()

    left = time.monotonic()
    await adapter.leave_voice_channel(GID)
    adapter._auto_tts_disabled_chats.add(str(CHAT))  # the runner's disconnect cleanup: voice off
    await asyncio.wait_for(waiting, 1)  # let go now: its text posts without waiting out the call
    assert time.monotonic() - left < 1 and not mixer.children
    talking.cancel()

    # Finishing after the leave: the runner's path and the adapter's auto-TTS path stay text only.
    await asyncio.wait_for(runner._deliver_voice_reply(_event(), ["0.4"]), 1)
    await asyncio.wait_for(runner._deliver_voice_reply(_event(internal=False), ["0.4"]), 1)
    receipt = await asyncio.wait_for(adapter.play_tts(chat_id=str(CHAT), audio_path="0.4"), 1)
    assert not receipt.success
    adapter.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_chat_with_voice_on_and_no_call_still_gets_voice_messages():
    adapter, _receiver, mixer = call()
    _leaving(adapter, mixer)
    adapter._voice_text_channels.clear()  # no call bound to this chat
    await _runner(adapter)._deliver_voice_reply(_event(internal=False), ["0.4"])
    await adapter.play_tts(chat_id=str(CHAT), audio_path="0.4")
    assert adapter.send_voice.await_count == 2
