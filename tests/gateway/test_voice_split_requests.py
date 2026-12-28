"""A request said in two breaths runs as one turn: an utterance that arrives while the speaker's
previous one is still unanswered (its turn running, no reply playing yet) restarts the turn on both
texts joined, instead of the second fragment being answered on its own."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.voice_reply import reply_speaker_scope

_GUILD = 1


class _Bot:
    """What the voice callback reads from a Discord adapter (weakref-able)."""

    def __init__(self) -> None:
        self._owner_profile = None
        self._voice_text_channels, self._voice_sources = {_GUILD: 700}, {}
        self._client = SimpleNamespace(get_channel=lambda _id: None, get_guild=lambda _id: None)
        self.handle_message = AsyncMock()
        self.gateway_runner = None

    def build_source(self, **fields) -> SessionSource:
        return SessionSource(platform=Platform.DISCORD, **fields)


def _call(*, busy_mode: str = "interrupt"):
    """A runner bound to one call; ``turn_running`` stands in for the session's running turn."""
    bot = _Bot()
    runner = object.__new__(gateway_run.GatewayRunner)
    bot.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: bot}
    runner._voice_mode, runner._session_db, runner.session_store = {}, None, MagicMock()
    runner._canonicalize = lambda source, **_kw: object()
    runner._is_user_authorized = lambda source: True
    runner._session_key_for_source = lambda source: "agent:main:discord:group:700"
    runner._effective_busy_input_mode = lambda source: busy_mode
    turn_running = {"value": False}
    runner._is_session_running = lambda key: turn_running["value"]

    async def say(text: str, user: int = 42) -> str:
        await runner._handle_voice_channel_input(_GUILD, user, text, adapter=bot)
        turn_running["value"] = True  # the utterance started (or interrupted into) a turn
        return bot.handle_message.await_args.args[0].text

    return bot, say, turn_running


@pytest.mark.asyncio
async def test_two_fragments_produce_one_turn_with_the_combined_text():
    bot, say, _turn = _call()
    assert await say("check the weather") == "check the weather"
    assert await say("in Paris for tomorrow") == "check the weather in Paris for tomorrow"
    # The reply starts playing: the request is answered, the next utterance stands alone.
    with reply_speaker_scope(bot, bot.handle_message.await_args.args[0].source):
        pass
    assert await say("thanks") == "thanks"


@pytest.mark.asyncio
async def test_an_utterance_said_while_an_approval_waits_stands_alone():
    from approval import gate
    from approval.gateway_wait import _ApprovalEntry
    _bot, say, _turn = _call()
    await say("update the agents file")
    gate._gateway_queues["agent:main:discord:group:700"] = [_ApprovalEntry({"command": "x"})]
    try:
        assert await say("I approve") == "I approve"
    finally:
        gate._gateway_queues.pop("agent:main:discord:group:700")


@pytest.mark.asyncio
async def test_an_utterance_stands_alone_after_the_turn_ended_from_someone_else_or_in_queue_mode():
    _bot, say, turn = _call()
    await say("check the weather")
    assert await say("and the traffic", user=77) == "and the traffic"  # another speaker
    turn["value"] = False  # the first turn finished without a spoken reply
    assert await say("in Paris") == "in Paris"
    assert await say("/stop") == "/stop"  # a spoken command is never joined
    assert await say("never mind") == "never mind"
    _bot, say, _turn = _call(busy_mode="queue")  # the new utterance waits its turn: nothing restarts
    await say("check the weather")
    assert await say("in Paris") == "in Paris"
