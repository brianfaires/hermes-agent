"""Gateway side of spoken commands: a spoken /approve or /deny acts only when exactly one
approval is pending, and ``/voice repeat`` returns the session's last assistant reply."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1",
                         user_name="tester", chat_type="dm")


def _event(text: str, kind: MessageType) -> MessageEvent:
    return MessageEvent(text=text, source=_source(), message_id="m1", message_type=kind)


def _runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._background_tasks = set()
    runner._session_db = None
    runner._is_user_authorized = lambda _source: True
    return runner


@pytest.fixture
def approvals():
    from tools import approval as mod
    from tools.approval_gateway_wait import _ApprovalEntry

    def queue(runner, *commands):
        entries = [_ApprovalEntry({"command": c}) for c in commands]
        mod._gateway_queues[runner._session_key_for_source(_source())] = list(entries)
        return entries

    mod._gateway_queues.clear()
    yield queue
    mod._gateway_queues.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,handler", [("/approve", "_handle_approve_command"),
                                             ("/deny", "_handle_deny_command")])
async def test_spoken_answer_with_several_pending_resolves_nothing(approvals, command, handler):
    runner = _runner()
    first, second = approvals(runner, "rm -rf build", "git push --force")

    reply = await getattr(runner, handler)(_event(command, MessageType.VOICE))

    assert "2" in reply and "/approve" in reply
    assert not first.event.is_set() and not second.event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,handler,result", [("/approve", "_handle_approve_command", "once"),
                                                    ("/deny", "_handle_deny_command", "deny")])
async def test_spoken_answer_with_one_pending_resolves_it(approvals, command, handler, result):
    runner = _runner()
    (only,) = approvals(runner, "rm -rf build")

    await getattr(runner, handler)(_event(command, MessageType.VOICE))

    assert only.event.is_set() and only.result == result


@pytest.mark.asyncio
async def test_typed_answer_with_several_pending_still_takes_the_oldest(approvals):
    runner = _runner()
    first, second = approvals(runner, "rm -rf build", "git push --force")

    await runner._handle_approve_command(_event("/approve", MessageType.TEXT))

    assert first.event.is_set() and not second.event.is_set()


def _repeat_runner(history):
    runner = _runner()
    runner.session_store.get_or_create_session.return_value = SimpleNamespace(session_id="s1")
    runner.session_store.load_transcript.return_value = history
    return runner


@pytest.mark.asyncio
async def test_voice_repeat_returns_the_last_assistant_reply():
    runner = _repeat_runner([
        {"role": "user", "content": "what's the weather"},
        {"role": "assistant", "content": "Sunny and 70."},
        {"role": "user", "content": "and tomorrow"},
        {"role": "assistant", "content": [{"type": "text", "text": "Rain tomorrow."}]},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "assistant", "content": "Background task finished.", "display_kind": "notification"},
    ])

    assert await runner._handle_voice_command(_event("/voice repeat", MessageType.VOICE)) == "Rain tomorrow."


@pytest.mark.asyncio
async def test_voice_repeat_without_a_reply_says_so():
    from agent.i18n import t

    runner = _repeat_runner([{"role": "user", "content": "hello"}])

    assert await runner._handle_voice_command(_event("/voice repeat", MessageType.VOICE)) == t(
        "gateway.voice.repeat_none")
