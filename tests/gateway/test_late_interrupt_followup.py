"""A message that arrives after a turn's loop ended, while its reply is still being delivered (a
streamed reply still playing in a call), interrupts the now idle agent and is queued. Nothing clears
that interrupt, so the queued follow-up, which is that very message, used to stop before it started:
"Stopped before this turn started. Your message was not processed." was spoken and posted and the
message was lost (Discord call, 2026-12-21 22:01). The follow-up runs; a Stop still stops it."""

import importlib
from collections import OrderedDict
import sys
import threading
import types
from types import SimpleNamespace

import pytest

from agent.turn_facade_lease import STOPPED_BEFORE_START
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.session import SessionSource

SESSION_KEY = "agent:main:telegram:dm:4242"


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        return SendResult(success=True, message_id="sent-1")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


class _Agent:
    """Keeps the interrupt flags as AIAgent does; its turn admission refuses to start while one is
    pending (``agent/turn_facade_lease.py``). The first turn's loop ends, then the queued message
    interrupts it (``hard`` for a Stop)."""

    instances: list = []
    calls: list = []
    hard_late_interrupt = False

    def __init__(self, **kwargs):
        self.tools = []
        self._interrupt_requested = False
        self._hard_interrupt_requested = threading.Event()
        type(self).instances.append(self)

    def interrupt(self, message=None, **_kw):
        self._interrupt_requested = True

    def clear_interrupt(self, **_kw):
        self._interrupt_requested = False
        self._hard_interrupt_requested.clear()

    def run_conversation(self, message, conversation_history=None, task_id=None, **_kwargs):
        if self._interrupt_requested:
            self.clear_interrupt()
            return {"final_response": STOPPED_BEFORE_START, "messages": [], "api_calls": 0, "interrupted": True}
        type(self).calls.append(message)
        if len(type(self).calls) == 1:  # the loop is done; the next message lands on the idle agent
            self._interrupt_requested = True
            if type(self).hard_late_interrupt:
                self._hard_interrupt_requested.set()
        return {"final_response": f"answer to {message}", "messages": [], "api_calls": 1}


def _runner(monkeypatch, tmp_path, adapter):
    fake_dotenv = types.ModuleType("dotenv")
    fake_dotenv.load_dotenv = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)
    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = _Agent
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.adapters = {adapter.platform: adapter}
    runner._voice_mode, runner._prefill_messages, runner._ephemeral_system_prompt = {}, [], ""
    runner._reasoning_config, runner._provider_routing, runner._fallback_model = None, {}, None
    runner._session_db, runner._running_agents = None, {}
    runner._agent_cache, runner._agent_cache_lock = OrderedDict(), threading.Lock()  # the turns share one agent
    runner.hooks = SimpleNamespace(loaded_hooks=False)
    runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False, stt_enabled=False)
    runner._model, runner._base_url = "openai/gpt-4.1-mini", None
    return runner


def _source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="4242", chat_type="dm")


async def _two_turns(monkeypatch, tmp_path):
    _Agent.instances, _Agent.calls = [], []
    adapter = _Adapter()
    runner = _runner(monkeypatch, tmp_path, adapter)
    adapter._pending_messages[SESSION_KEY] = MessageEvent(
        text="cancel it", message_type=MessageType.TEXT, source=_source(), message_id="late-1")
    return await runner._run_agent(message="antelope", context_prompt="", history=[], source=_source(),
                                   session_id="sess-late", session_key=SESSION_KEY)


@pytest.mark.asyncio
async def test_a_message_that_lands_after_the_turn_ended_runs_as_the_next_turn(monkeypatch, tmp_path):
    result = await _two_turns(monkeypatch, tmp_path)

    assert _Agent.calls == ["antelope", "cancel it"]
    assert result["final_response"] == "answer to cancel it"


@pytest.mark.asyncio
async def test_a_stop_that_lands_after_the_turn_ended_still_stops_the_next_turn(monkeypatch, tmp_path):
    monkeypatch.setattr(_Agent, "hard_late_interrupt", True)
    result = await _two_turns(monkeypatch, tmp_path)

    assert _Agent.calls == ["antelope"]
    assert result["final_response"] == STOPPED_BEFORE_START
