"""Fork: a human's reaction to this bot's Discord message becomes the reactor's turn, as on Telegram."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import plugins.platforms.discord.adapter as discord_platform
from gateway.config import PlatformConfig
from gateway.session import build_session_key
from plugins.platforms.discord.adapter import DiscordAdapter

BOT_ID, HUMAN_ID, TARGET = 999, 42, 472
HUMAN = SimpleNamespace(id=HUMAN_ID, display_name="Alice", name="alice", bot=False)


class _Channel:
    def __init__(self, channel_id: int, text: str = "Deploy v2 now?") -> None:
        self.id, self.name, self.topic = channel_id, "ops", None
        self.fetch_message = AsyncMock(return_value=SimpleNamespace(content=text))


class _DM(_Channel):
    pass


class _Text(_Channel):
    guild = SimpleNamespace(id=1, name="Server")


class _Thread(_Text):
    def __init__(self, channel_id: int, parent: _Text) -> None:
        super().__init__(channel_id)
        self.parent, self.parent_id = parent, parent.id


CHANNELS = {500: _DM, 700: _Text, 701: _Text}


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(discord_platform.discord, "DMChannel", _DM, raising=False)
    monkeypatch.setattr(discord_platform.discord, "Thread", _Thread, raising=False)
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", str(HUMAN_ID))
    instance = DiscordAdapter(PlatformConfig(enabled=True, token="fake", extra={
        "allowed_channels": "700", "channel_prompts": {"700": "Answer in haiku."}, "thread_require_mention": True}))
    instance._derive_connect_gates()
    channels: dict[int, Any] = {cid: cls(cid) for cid, cls in CHANNELS.items()}
    channels[800] = _Thread(800, channels[700])
    instance._client = SimpleNamespace(
        user=SimpleNamespace(id=BOT_ID), get_channel=channels.get, get_guild=lambda _id: None,
        get_user=lambda _id: None, fetch_user=AsyncMock(return_value=HUMAN))
    instance._text_batch_delay_seconds = 0
    instance._discord_history_backfill = lambda: False
    instance.handle_message = AsyncMock()
    return instance


def reaction(channel_id: int = 700, emoji: str = "👍", unicode: bool = True, **changes) -> SimpleNamespace:
    in_dm = channel_id == 500
    fields = dict(
        message_id=TARGET, channel_id=channel_id, guild_id=None if in_dm else 1, user_id=HUMAN_ID,
        member=None if in_dm else HUMAN, message_author_id=BOT_ID,
        emoji=SimpleNamespace(name=emoji, is_unicode_emoji=lambda: unicode))
    return SimpleNamespace(**{**fields, **changes})


@pytest.mark.asyncio
@pytest.mark.parametrize("emoji", ["👍", "👎"])
@pytest.mark.parametrize("channel_id", [500, 700, 800], ids=["dm", "channel", "thread"])
async def test_reaction_joins_the_conversation_a_typed_message_there_joins(adapter, channel_id, emoji):
    await adapter.on_raw_reaction_add(reaction(channel_id, emoji))
    event = adapter.handle_message.await_args.args[0]
    assert event.text == f"[Reacted {emoji} to message {TARGET}]"
    assert (event.reply_to_message_id, event.reply_to_text, event.reply_to_is_own_message) == (
        str(TARGET), "Deploy v2 now?", True)
    assert event.reply_anchor_override == str(TARGET)
    # Conversation only: no command, approval or prompt answer, and still externally authorized.
    assert (event.allow_gateway_control, event.internal, event.prompt_response) == (False, False, None)
    assert event.raw_message is None

    channel = adapter._client.get_channel(channel_id)
    bot = adapter._client.user
    await adapter._handle_message(SimpleNamespace(
        id=1, content="yes", mentions=[bot], attachments=[], created_at=None, channel=channel, author=HUMAN,
        reference=SimpleNamespace(message_id=TARGET, resolved=None), type=discord_platform.discord.MessageType.reply,
        guild=getattr(channel, "guild", None)))
    typed = adapter.handle_message.await_args.args[0]
    assert typed is not event
    assert build_session_key(event.source) == build_session_key(typed.source)
    assert event.channel_prompt == typed.channel_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"message_author_id": 43},  # a human's or another bot's message
    {"message_author_id": None},
    {"user_id": BOT_ID},
    {"member": SimpleNamespace(id=HUMAN_ID, display_name="Bot", name="bot", bot=True)},
    {"member": None},  # unknown member: cannot tell a human from a bot
    {"user_id": 77, "member": SimpleNamespace(id=77, display_name="Guest", name="guest", bot=False)},
    {"channel_id": 701},  # not an allowed channel
])
async def test_reaction_that_is_not_an_authorized_humans_to_this_bot_is_dropped(adapter, changes):
    await adapter.on_raw_reaction_add(reaction(**changes))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_dm_reaction_from_a_stranger_is_dropped(adapter):
    adapter._client.fetch_user.return_value = SimpleNamespace(id=77, display_name="Guest", name="guest", bot=False)
    await adapter.on_raw_reaction_add(reaction(500, user_id=77))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreadable_target_and_custom_emoji_still_name_the_message(adapter):
    adapter._client.get_channel(700).fetch_message.side_effect = RuntimeError("gone")
    await adapter.on_raw_reaction_add(reaction(emoji="shipit", unicode=False))
    event = adapter.handle_message.await_args.args[0]
    assert event.text == f"[Reacted a custom emoji to message {TARGET}]"
    assert event.reply_to_text is None
