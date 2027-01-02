"""Fork: only a human can approve a staged skill write from chat (locked-skill approvals)."""
import pytest

from agent.i18n import t
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource


def _event(sub: str, *, is_bot: bool) -> MessageEvent:
    source = SessionSource(platform=Platform.DISCORD, chat_id="c", chat_type="group", user_id="b", is_bot=is_bot)
    return MessageEvent(text=f"/skills {sub} abc123", message_type=MessageType.TEXT, source=source)


@pytest.mark.asyncio
@pytest.mark.parametrize("sub", ["approve", "apply", "APPROVE", "reject", "deny", "drop"])
async def test_bot_sender_cannot_answer(monkeypatch, sub):
    from hermes_cli import write_approval_commands
    monkeypatch.setattr(write_approval_commands, "handle_pending_subcommand",
                        lambda *a, **k: pytest.fail("a bot reached the approval handler"))
    runner = object.__new__(GatewayRunner)
    assert await runner._handle_skills_command(_event(sub, is_bot=True)) == t("gateway.skills.human_only")


@pytest.mark.asyncio
async def test_human_sender_still_approves_and_bot_still_reads(monkeypatch):
    from approval import write_approval as wa
    from hermes_cli import write_approval_commands
    calls = []
    monkeypatch.setattr(wa, "write_approval_enabled", lambda subsystem: True)
    monkeypatch.setattr(write_approval_commands, "handle_pending_subcommand",
                        lambda subsystem, args, **k: calls.append(args) or "handled")
    runner = object.__new__(GatewayRunner)
    runner._write_approval_setter = lambda *a: None
    assert await runner._handle_skills_command(_event("approve", is_bot=False)) == "handled"
    assert await runner._handle_skills_command(_event("diff", is_bot=True)) == "handled"
    assert calls == [["approve", "abc123"], ["diff", "abc123"]]


def _approve_runner():
    from unittest.mock import AsyncMock, MagicMock
    from types import SimpleNamespace
    from gateway.config import GatewayConfig, PlatformConfig
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._background_tasks = set()
    return runner


def _chat_event(text: str, *, is_bot: bool) -> MessageEvent:
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm", user_id="u1",
                           user_name="tester", is_bot=is_bot)
    return MessageEvent(text=text, source=source, message_id="m1")


@pytest.fixture
def queued(monkeypatch):
    """One pending approval in the runner's session, requested by u1; ``human_only`` per param."""
    from approval import gate
    from approval.gateway_wait import _ApprovalEntry
    gate._gateway_queues.clear()
    runner = _approve_runner()

    def make(human_only: bool):
        entry = _ApprovalEntry({"command": "Edit locked skill 'x' once"})
        entry.authority = {"requester_id": "u1", "requester_name": "tester", "chat_type": "dm",
                           "approvers": [] if human_only else ["*"], **({"human_only": True} if human_only else {})}
        key = runner._session_key_for_source(_chat_event("", is_bot=False).source)
        gate._gateway_queues[key] = [entry]
        return runner, entry

    yield make
    gate._gateway_queues.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/approve", "/deny"])
async def test_bot_sender_cannot_answer_a_human_only_prompt(queued, command):
    runner, entry = queued(human_only=True)
    handler = runner._handle_approve_command if command == "/approve" else runner._handle_deny_command
    await handler(_chat_event(command, is_bot=True))
    assert not entry.event.is_set() and entry.result is None


@pytest.mark.asyncio
async def test_human_requester_approves_a_human_only_prompt_and_is_recorded(queued):
    runner, entry = queued(human_only=True)
    await runner._handle_approve_command(_chat_event("/approve", is_bot=False))
    assert entry.result == "once" and entry.answered_by == "u1"


@pytest.mark.asyncio
async def test_bot_sender_still_answers_an_ordinary_prompt(queued):
    """Only the human-only prompt changes who may answer; upstream's other approvals are untouched."""
    runner, entry = queued(human_only=False)
    await runner._handle_approve_command(_chat_event("/approve", is_bot=True))
    assert entry.result == "once"
