"""While the bot is in a call, turns in the call's text chat post no tool-progress messages.

Brian's live call (2026-12-21): with ``display.tool_progress: all`` each turn's first tool call, and
each round after interim text, posted a progress message in the call's chat, and Discord dinged for
every one. The call's spoken acknowledgement and progress lines already say the bot is working, so
``discord.voice_quiet_progress`` (default true, read at join) keeps them out of that chat only.
"""

import importlib
import sys
import time
import types
from types import SimpleNamespace

import pytest

import hermes_yaml as yaml
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageType
from gateway.session import SessionSource
from hermes_constants import get_hermes_home
from tests.gateway.discord_voice_call_fakes import CHAT, call

OTHER_CHAT = 777


class _ToolAgent:
    """Two tool calls a turn, through the callback the gateway installs after construction."""

    def __init__(self, **kwargs):
        self.tool_progress_callback = kwargs.get("tool_progress_callback")
        self.tools = []

    def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
        for name, preview in (("terminal", "pwd"), ("web_search", "led strips")):
            if self.tool_progress_callback is not None:
                self.tool_progress_callback("tool.started", name, preview, {})
                time.sleep(0.35)  # health: allow HX013 -- lets the progress sender drain between tools
        return {"final_response": "done", "messages": [], "api_calls": 1}


def _runner(adapter):
    runner = object.__new__(importlib.import_module("gateway.run").GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    runner._voice_mode, runner._prefill_messages, runner._ephemeral_system_prompt = {}, [], ""
    runner._reasoning_config, runner._provider_routing, runner._fallback_model = None, {}, None
    runner._session_db, runner._running_agents = None, {}
    runner.session_store = SimpleNamespace(_entries={}, _save=lambda: None)
    runner.hooks = SimpleNamespace(loaded_hooks=False)
    runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False, stt_enabled=False)
    return runner


@pytest.fixture
def live_call(monkeypatch):
    """A real Discord adapter in a live call bound to ``CHAT``, its posts captured; joining reads
    the switch from ``config.yaml``."""
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", get_hermes_home())
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=_ToolAgent))
    adapter, _receiver, _mixer = call()
    BasePlatformAdapter.__init__(adapter, adapter.config, Platform.DISCORD)  # the turn's delivery state
    posts = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        posts.append((str(chat_id), content))
        return SendResult(success=True, message_id=f"m{len(posts)}")

    async def edit_message(chat_id, message_id, content, **kwargs):
        return SendResult(success=True, message_id=message_id)

    async def typing(*args, **kwargs):
        return None

    adapter.send, adapter.edit_message = send, edit_message
    adapter.send_typing = adapter.stop_typing = typing

    async def join(quiet=None):
        discord_cfg = {"voice_ack_cache": False}
        if quiet is not None:
            discord_cfg["voice_quiet_progress"] = quiet
        (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
            "display": {"platforms": {"discord": {"tool_progress": "all"}}}, "discord": discord_cfg,
        }), encoding="utf-8")
        await adapter._voice_call_joined(next(iter(adapter._voice_text_channels)))

    async def turn(chat_id, message_type):
        source = SessionSource(platform=Platform.DISCORD, chat_id=str(chat_id), chat_type="group", user_id="42")
        result = await _runner(adapter)._run_agent(
            message="find led strips", context_prompt="", history=[], source=source,
            session_id=f"s-{chat_id}", session_key=f"agent:main:discord:group:{chat_id}",
            message_type=message_type)
        assert result["final_response"] == "done"
        return [content for chat, content in posts if chat == str(chat_id)]

    return adapter, join, turn


@pytest.mark.asyncio
async def test_a_spoken_turn_in_a_live_call_posts_no_progress_while_another_chat_still_does(live_call):
    _adapter, join, turn = live_call
    await join()  # the switch's default
    assert await turn(CHAT, MessageType.VOICE) == []
    assert await turn(OTHER_CHAT, MessageType.TEXT), "a typed turn in another chat keeps its progress"


@pytest.mark.asyncio
async def test_with_the_switch_off_a_spoken_turn_posts_its_progress_as_before(live_call):
    _adapter, join, turn = live_call
    await join(quiet=False)
    assert await turn(CHAT, MessageType.VOICE)


@pytest.mark.asyncio
async def test_once_the_call_ends_the_chat_posts_its_progress_again(live_call):
    adapter, join, turn = live_call
    await join()
    (guild_id,) = adapter._voice_text_channels
    adapter._voice_text_channels.pop(guild_id)  # what leaving the call does
    adapter._forget_voice_call(guild_id)
    assert await turn(CHAT, MessageType.VOICE)
