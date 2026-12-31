"""A Discord call's memory lookup starts when the speaker stops talking, not when their turn starts,
and the turn waits for it no longer than the call's limit."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from agent.memory_manager import MemoryManager
from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy
from gateway.config import Platform, PlatformConfig
from gateway.session import SessionSource
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice.live_listen import CallListening, _Stream
from tests.waiting import async_wait_until

_GUILD, _SSRC, _USER, _KEY = 1, 100, 42, "agent:main:discord:group:700"


# -- the call notices the pause -------------------------------------------------------------------


class _Hearing:
    """One allowed speaker's live utterance in a call: what they have said, and how long ago."""

    def __init__(self, **aliases: str) -> None:
        self.adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
        self.adapter._stt_aliases = aliases
        self.adapter._voice_speaker_paused = AsyncMock()
        self.receiver = MagicMock(_last_packet_time={}, _ssrc_to_user={_SSRC: _USER}, _capture_speaker={})
        self.listening = CallListening(self.adapter, _GUILD, self.receiver)
        self.listening._policy = ListenPolicy(EndpointWaits())
        self.stream = self.listening._streams[_SSRC] = _Stream()
        self.stream.session, self.stream.fed_at = MagicMock(), time.monotonic()

    async def poll(self, said: str, *, quiet: float) -> list[str]:
        """One listen-loop poll; the transcripts the gateway has been told of so far."""
        self.stream.session.partial_transcript.return_value = said
        self.receiver._last_packet_time[_SSRC] = time.monotonic() - quiet
        await self.listening.tick()
        await asyncio.gather(*self.listening._pause_tasks)
        return [call.args[2] for call in self.adapter._voice_speaker_paused.await_args_list]


@pytest.mark.asyncio
async def test_a_pause_is_told_once_before_the_utterance_ends_and_again_only_if_the_words_change():
    call = _Hearing()
    assert await call.poll("What's the weather", quiet=0.05) == []  # still talking
    assert await call.poll("What's the weather", quiet=0.35) == ["What's the weather"]  # the wait is 0.7 s
    assert await call.poll("What's the weather", quiet=0.55) == ["What's the weather"]
    assert await call.poll("What's the weather in Paris?", quiet=0.35) == [
        "What's the weather", "What's the weather in Paris?"]
    assert call.adapter._voice_speaker_paused.await_args.args[:2] == (_GUILD, _USER)


@pytest.mark.asyncio
async def test_someone_trailing_off_gets_half_their_long_wait_first():
    call = _Hearing()
    assert await call.poll("check the logs and", quiet=2.4) == []
    assert await call.poll("check the logs and", quiet=2.6) == ["check the logs and"]


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["", "Mm-hmm.", "Load Sonnet."], ids=["nothing", "backchannel", "command"])
async def test_no_words_a_backchannel_or_a_spoken_command_starts_nothing(said):
    assert await _Hearing(**{"load sonnet": "/model sonnet"}).poll(said, quiet=0.6) == []


# -- the gateway hands it to the session's memory --------------------------------------------------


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


def _call(memory):
    """A runner bound to one call whose session's agent has *memory* (None: no agent yet)."""
    bot = _Bot()
    runner = object.__new__(gateway_run.GatewayRunner)
    bot.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: bot}
    runner._voice_mode, runner._session_db, runner.session_store = {}, None, MagicMock()
    runner._canonicalize = lambda source, **_kw: object()
    runner._is_user_authorized = lambda source: True
    runner._session_key_for_source = lambda source: _KEY
    runner._effective_busy_input_mode = lambda source: "interrupt"
    runner._is_session_running = lambda key: False
    agent = None if memory is None else SimpleNamespace(_memory_manager=memory, session_id="s1")
    runner._resident_agent_for = lambda key: agent if key == _KEY else None
    return runner, bot


@pytest.mark.asyncio
async def test_the_words_at_the_pause_and_then_the_admitted_request_reach_the_sessions_memory():
    memory = MagicMock()
    runner, bot = _call(memory)
    await runner._voice_speaker_paused(_GUILD, _USER, "who is my dentist", adapter=bot)
    memory.recall_ahead.assert_called_once_with("who is my dentist", session_id="s1")
    await runner._handle_voice_channel_input(_GUILD, _USER, "Who is my dentist now?", adapter=bot)
    bot.handle_message.assert_awaited_once()
    await async_wait_until(lambda: memory.recall_ahead.call_count == 2)
    memory.recall_ahead.assert_called_with("Who is my dentist now?", session_id="s1")


@pytest.mark.asyncio
async def test_no_lookup_for_small_talk_an_approval_answer_a_refused_route_or_a_session_without_an_agent(monkeypatch):
    memory = MagicMock()
    runner, bot = _call(memory)
    await runner._voice_speaker_paused(_GUILD, _USER, "Thanks!", adapter=bot)
    monkeypatch.setattr("gateway.voice_call.prompt_waits_for_speech", lambda key: True)
    await runner._voice_speaker_paused(_GUILD, _USER, "yes run that one", adapter=bot)
    monkeypatch.setattr("gateway.voice_call.prompt_waits_for_speech", lambda key: False)
    runner._canonicalize = lambda source, **_kw: setattr(source, "profile_route_rejected", True)
    await runner._voice_speaker_paused(_GUILD, _USER, "who is my dentist", adapter=bot)
    memory.recall_ahead.assert_not_called()
    runner, bot = _call(None)
    await runner._voice_speaker_paused(_GUILD, _USER, "who is my dentist", adapter=bot)


@pytest.mark.asyncio
async def test_a_failing_head_start_never_costs_the_turn():
    memory = MagicMock()
    memory.recall_ahead.side_effect = RuntimeError("memory is down")
    runner, bot = _call(memory)
    await runner._voice_speaker_paused(_GUILD, _USER, "who is my dentist", adapter=bot)
    await runner._handle_voice_channel_input(_GUILD, _USER, "who is my dentist", adapter=bot)
    await async_wait_until(lambda: memory.recall_ahead.call_count == 2)
    bot.handle_message.assert_awaited_once()


# -- the turn's own limit --------------------------------------------------------------------------


@pytest.mark.parametrize(("platform", "live", "limit"), [
    ("discord", True, {"timeout": 2.0}), ("discord", False, {}), ("desktop", True, {})])
def test_only_a_live_discord_call_shortens_the_wait(platform, live, limit):
    from agent.turn_context import _memory_turn_start_and_prefetch
    memory = MagicMock(spec=MemoryManager)
    memory.prefetch_all.return_value = "memories"
    memory.describe_recall.return_value = ""
    agent = SimpleNamespace(_memory_manager=memory, _user_turn_count=1, session_id="s1", platform=platform,
                            _live_voice_turn=live)
    assert _memory_turn_start_and_prefetch(agent, "who is my dentist", None, "") == "memories"
    memory.prefetch_all.assert_called_once_with("who is my dentist", session_id="s1", **limit)
