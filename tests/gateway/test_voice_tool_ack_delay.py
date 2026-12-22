"""The tool-call acknowledgement ("On it.") in a Discord call waits a moment and is skipped when it
is moot: "What's running?" ran ``delegate_task`` ``list``, the ack played, and the answer came two
seconds later (2026-12-21 22:00:37). Bookkeeping calls never arm it; any other tool's ack waits
``voice_fx.ack_delay_seconds`` and plays only while that tool is still running and the turn has no
answer yet. A tool that finished first leaves the ack for a later, slower tool call."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run_turn_progress import GatewayTurnProgressMixin
from gateway.session import SessionSource

_GUILD = 111


class _Agent:
    def __init__(self):
        self.current_tool = None

    def get_activity_summary(self):
        return {"current_tool": self.current_tool}


class _Turn(GatewayTurnProgressMixin):
    """The turn runner's ack callback, its coroutine captured instead of hopped to the loop."""

    def __init__(self, adapter, agent):
        self.scheduled = []
        self._runner = SimpleNamespace(_delivery_adapter_for=lambda _source: adapter)
        self._ctx = SimpleNamespace(
            _voice_ack_guild=[_GUILD], _voice_ack_fired=[False], _voice_ack_loop=None,
            _run_still_current=lambda: True, voice_consult_turn=False, agent_holder=[agent],
            result_holder=[None], source=SessionSource(platform=Platform.DISCORD, chat_id="555", user_id="7"))

    def _schedule(self, call, log_message, loop=None):
        self.scheduled.append(call)


def _turn():
    adapter = SimpleNamespace(play_ack_in_voice=lambda guild_id, **kwargs: kwargs)  # the call's arguments
    agent = _Agent()
    return _Turn(adapter, agent), agent


@pytest.mark.parametrize("tool, args", [
    ("delegate_task", {"action": "list"}), ("delegate_task", {"action": "stop", "subagent_id": "sa-1"}),
    ("delegate_task", {"action": "steer", "subagent_id": "sa-1", "message": "faster"}),
    ("tool_describe", {"names": ["web_search"]}),
])
def test_a_bookkeeping_call_arms_no_ack(tool, args):
    turn, _agent = _turn()
    turn.voice_ack_callback("c1", tool, args)
    assert turn.scheduled == []
    turn.voice_ack_callback("c2", "web_search", {"query": "niners"})  # the turn's real tool still gets one
    assert len(turn.scheduled) == 1


def test_the_ack_is_wanted_only_while_the_tool_runs_and_the_turn_has_no_answer():
    turn, agent = _turn()
    agent.current_tool = "web_search"
    turn.voice_ack_callback("c1", "web_search", {"query": "niners"})
    turn.voice_ack_callback("c2", "web_search", {"query": "chiefs"})
    (call,) = turn.scheduled  # once per turn
    wanted = call["still_wanted"]
    assert wanted() is True
    agent.current_tool = None  # the tool finished first: no ack, and a later tool may still get one
    assert wanted() is False
    agent.current_tool = "terminal"
    turn.voice_ack_callback("c3", "terminal", {"command": "make"})
    assert len(turn.scheduled) == 2
    turn._ctx.result_holder[0] = {"final_response": "done"}  # the answer is ready
    assert turn.scheduled[1]["still_wanted"]() is False


def _adapter(delay):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.ack_audio import AckAudio
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._voice_text_channels, adapter._voice_mixers = {_GUILD: 555}, {_GUILD: SimpleNamespace(speech_active=False)}
    adapter._voice_fx_cfg = {"enabled": True, "ack_enabled": True, "ack_delay_seconds": delay}
    adapter._reset_voice_timeout = MagicMock()
    clip = AsyncMock(return_value=(b"\x00" * 1920, ""))
    adapter._voice_ack_audio = AckAudio(clip, clip)
    adapter.voice_progress_lines = SimpleNamespace(line_playing=lambda _gid: False)
    adapter._speak_on_mixer = AsyncMock(return_value=None)
    return adapter


@pytest.mark.asyncio
async def test_the_adapter_waits_the_delay_then_asks_whether_the_ack_is_still_wanted():
    adapter = _adapter(0.3)
    asked = []

    def wanted():
        asked.append(asyncio.get_running_loop().time())
        return True

    started = asyncio.get_running_loop().time()
    assert await adapter.play_ack_in_voice(_GUILD, "On it.", still_wanted=wanted) is True
    assert asked and asked[0] - started >= 0.29
    adapter._speak_on_mixer.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_ack_no_longer_wanted_after_the_delay_is_not_played():
    adapter = _adapter(0.05)
    assert await adapter.play_ack_in_voice(_GUILD, "On it.", still_wanted=lambda: False) is False
    adapter._speak_on_mixer.assert_not_awaited()
    # Event acks (no ``still_wanted``) play at once, as before.
    assert await adapter.play_ack_in_voice(_GUILD, "Okay.", event="cancellation") is True
