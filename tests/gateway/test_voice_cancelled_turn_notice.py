"""A spoken turn that its speaker's next utterance cancels before it replied says nothing: the next
utterance re-runs the request joined to it, so "Your message was interrupted before processing
started ... Please send it again" is neither spoken nor posted (2026-12-21, 20:45:24). That holds
while the model is still writing a streamed reply nobody has heard yet. A typed turn, a turn
another speaker cancelled and a turn that ran a tool keep their notice."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gateway.run as gateway_run
from agent.i18n import t
from gateway.config import Platform
from gateway.platforms.base import StreamingTTSHandle
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.waiting import async_wait_until

_GUILD, _KEY = 1, "agent:main:discord:group:700"


class _Bot:
    """What the voice callback and a streamed reply read from a Discord adapter (weakref-able)."""

    def __init__(self) -> None:
        self._owner_profile = None
        self._voice_text_channels, self._voice_sources = {_GUILD: 700}, {}
        self._client = SimpleNamespace(get_channel=lambda _id: None, get_guild=lambda _id: None)
        self.handle_message = AsyncMock()
        self.gateway_runner = None

    def build_source(self, **fields) -> SessionSource:
        return SessionSource(platform=Platform.DISCORD, **fields)

    def _should_auto_tts_for_chat(self, _chat_id) -> bool:
        return True

    def supports_streaming_tts(self, _chat_id, _audio_format) -> bool:
        return True

    async def begin_streaming_tts(self, chat_id, audio_format, metadata=None):
        return StreamingTTSHandle(chat_id=chat_id, audio_format=audio_format)

    async def write_streaming_tts(self, handle, chunk) -> None:
        handle.audible = True

    async def finish_streaming_tts(self, handle, *, interrupted: bool = False) -> None:
        return None


class _Voice:
    """A streaming TTS provider: a few PCM chunks per sentence."""

    sample_rate, channels, sample_width = 24000, 1, 2

    def stream(self, _text):
        yield from (b"\x01\x00" * 240 for _ in range(3))


def _call():
    """A runner bound to one call. Each utterance's turn claims the session as ``_handle_message``
    does (running agent, its event, a fresh run generation)."""
    bot = _Bot()
    runner = object.__new__(gateway_run.GatewayRunner)
    bot.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: bot}
    runner._voice_mode, runner._session_db, runner.session_store = {}, None, MagicMock()
    runner._canonicalize = lambda source, **_kw: object()
    runner._is_user_authorized = lambda source: True
    runner._session_key_for_source = lambda source: _KEY
    runner._effective_busy_input_mode = lambda source: "interrupt"
    runner._delivery_adapter_for = lambda source: bot
    runner._should_send_voice_reply = lambda *_a, **_kw: False

    async def say(text: str, user: int = 42) -> tuple[MessageEvent, int]:
        await runner._handle_voice_channel_input(_GUILD, user, text, adapter=bot)
        event = bot.handle_message.await_args.args[0]
        state = runner._session_state(_KEY)
        state.turn.agent, state.turn.event = object(), event
        return event, runner._begin_session_run_generation(_KEY)

    async def turn_ends(event: MessageEvent, generation: int, result: dict):
        """What the turn's reply sender is handed (falsy: nothing is spoken or posted)."""
        return await runner._hmwa_deliver_turn_response(
            event, event.source, SimpleNamespace(session_id="s1"), _KEY, generation, result, [],
            result["final_response"], "", False)

    return runner, say, turn_ends


def _cancelled(**extra) -> dict:
    notice = t("gateway.errors.interrupted_before_start")
    return {"interrupted": True, "api_calls": 0, "final_response": notice, "messages": [], **extra}


@pytest.mark.asyncio
async def test_a_turn_cancelled_by_the_speakers_next_utterance_sends_no_notice():
    _runner, say, turn_ends = _call()
    first, generation = await say("check the weather")
    second, _ = await say("in Paris for tomorrow")
    assert second.text == "check the weather in Paris for tomorrow"  # nothing said is lost
    assert not await turn_ends(first, generation, _cancelled())


@pytest.mark.asyncio
async def test_typed_other_speaker_and_tool_turns_keep_their_notice():
    runner, say, turn_ends = _call()
    notice = _cancelled()["final_response"]
    typed = MessageEvent(text="check the weather", message_type=MessageType.TEXT,
                         source=SessionSource(platform=Platform.DISCORD, chat_id="700", user_id="42"))
    assert await turn_ends(typed, runner._begin_session_run_generation(_KEY), _cancelled()) == notice

    first, generation = await say("check the weather")
    await say("and the traffic", user=77)  # another speaker: not this request's continuation
    assert await turn_ends(first, generation, _cancelled()) == notice

    first, generation = await say("restart the build")
    await say("on main")
    ran_a_tool = [{"role": "user", "content": "restart the build"},
                  {"role": "assistant", "tool_calls": [{"id": "c1"}]}, {"role": "tool", "tool_call_id": "c1"}]
    result = _cancelled(api_calls=1, messages=ran_a_tool, current_turn_user_idx=0)
    assert await turn_ends(first, generation, result) == notice


@pytest.mark.asyncio
async def test_a_request_continued_while_its_reply_is_still_unheard_runs_as_one_turn(monkeypatch):
    monkeypatch.setattr("speech.synthesis.streaming.resolve_streaming_provider", lambda cfg, preferred=None: _Voice())
    monkeypatch.setattr("tools.tts_tool._load_tts_config", dict)
    runner, say, _turn_ends = _call()
    runner._gateway_loop = None
    first, _generation = await say("check the weather")
    holder = [None]
    runner._run_agent_start_streaming_tts(first.source, MessageType.VOICE, None, holder)  # the turn starts writing
    assert holder[0] is not None

    second, _ = await say("in Paris")
    assert second.text == "check the weather in Paris"

    holder[0].on_delta("It is sunny in Paris today. ")
    holder[0].finish()
    await async_wait_until(lambda: holder[0].audible, what="the streamed reply became audible")
    third, _ = await say("thanks")  # the reply is playing: the request is answered
    assert third.text == "thanks"
