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
@pytest.mark.parametrize("sub", ["approve", "apply", "APPROVE"])
async def test_bot_sender_cannot_approve(monkeypatch, sub):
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
