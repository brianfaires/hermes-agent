"""Fork: only a human can approve a staged skill write from chat (locked-skill approvals)."""
import pytest

from agent.i18n import t
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource


@pytest.mark.asyncio
@pytest.mark.parametrize("sub", ["approve", "apply"])
async def test_bot_sender_cannot_approve(monkeypatch, sub):
    from hermes_cli import write_approval_commands
    monkeypatch.setattr(write_approval_commands, "handle_pending_subcommand",
                        lambda *a, **k: pytest.fail("a bot reached the approval handler"))
    runner = object.__new__(GatewayRunner)
    source = SessionSource(platform=Platform.DISCORD, chat_id="c", chat_type="group", user_id="b", is_bot=True)
    event = MessageEvent(text=f"/skills {sub} abc123", message_type=MessageType.TEXT, source=source)
    assert await runner._handle_skills_command(event) == t("gateway.skills.human_only")
