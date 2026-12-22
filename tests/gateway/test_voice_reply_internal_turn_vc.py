"""Spoken replies to internal turns (background delegation results, process notices) in a chat
bound to a live Discord voice call must play in the call, not post as a voice-message attachment.

An internal synthetic event carries no Discord ``raw_message``; the voice-call binding on the
delivering adapter (``_voice_call_guild_for``: the call bound to this chat or to this thread's parent)
supplies the guild instead.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource

GUILD = 767
BOUND_CHAT = "1517"


def _event(chat_id=BOUND_CHAT, raw_message=None, internal=True, parent_chat_id=None):
    source = SessionSource(platform=Platform.DISCORD, chat_id=chat_id, user_id="u1", chat_type="group",
                           parent_chat_id=parent_chat_id)
    return MessageEvent(text="[IMPORTANT: background delegation completed]", message_type=MessageType.TEXT,
                        source=source, internal=internal, raw_message=raw_message)


def _runner(*, in_vc=True, mixer_active=True):
    adapter = SimpleNamespace(
        _voice_text_channels={GUILD: int(BOUND_CHAT)},
        voice_mixer_active=lambda gid: mixer_active,
        is_in_voice_channel=lambda gid: in_vc,
        play_in_voice_channel=AsyncMock(return_value=True),
        send_voice=AsyncMock(),
    )
    runner = object.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    return runner, adapter


@pytest.mark.asyncio
async def test_internal_turn_in_bound_chat_plays_in_voice_call():
    runner, adapter = _runner()
    await runner._deliver_voice_reply(_event(), ["/tmp/a.ogg"])
    adapter.play_in_voice_channel.assert_awaited_once_with(GUILD, "/tmp/a.ogg")
    adapter.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_internal_turn_in_unbound_chat_still_sends_voice_message():
    runner, adapter = _runner()
    await runner._deliver_voice_reply(_event(chat_id="9999"), ["/tmp/a.ogg"])
    adapter.play_in_voice_channel.assert_not_awaited()
    adapter.send_voice.assert_awaited_once()


@pytest.mark.asyncio
async def test_internal_turn_whose_call_is_ending_stays_text_only():
    """Still bound, no longer live: the bot is leaving. Speech made for the call is no voice message."""
    runner, adapter = _runner(in_vc=False, mixer_active=False)
    await runner._deliver_voice_reply(_event(), ["/tmp/a.ogg"])
    adapter.play_in_voice_channel.assert_not_awaited()
    adapter.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_typed_message_guild_still_wins():
    runner, adapter = _runner()
    raw = SimpleNamespace(guild_id=None, guild=SimpleNamespace(id=GUILD))
    await runner._deliver_voice_reply(_event(raw_message=raw, internal=False), ["/tmp/a.ogg"])
    adapter.play_in_voice_channel.assert_awaited_once_with(GUILD, "/tmp/a.ogg")


@pytest.mark.asyncio
async def test_internal_turn_in_thread_of_bound_chat_plays_in_voice_call():
    runner, adapter = _runner()
    await runner._deliver_voice_reply(_event(chat_id="4242", parent_chat_id=BOUND_CHAT), ["/tmp/a.ogg"])
    adapter.play_in_voice_channel.assert_awaited_once_with(GUILD, "/tmp/a.ogg")
    adapter.send_voice.assert_not_awaited()
