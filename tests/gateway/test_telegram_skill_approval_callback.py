"""Approve / Reject buttons of a locked-skill approval request (fork, card t_94c60fed).

A tap runs the request's own ``/skills approve <id> <hash>`` (or ``/skills reject <id>``) as a command
from the tapping user, through the adapter's inbound path; only the DM owner, a human the callback
allowlist admits, gets that far. The last test chains a tap into the gateway's real ``/skills``
handler against a staged write.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import HomeChannel, Platform, PlatformConfig
from plugins.platforms.telegram.adapter import TelegramAdapter

OWNER, OTHER = 12345, 55555
PID, DIGEST = "0a1b2c3d", "0123456789ab"


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{OWNER},{OTHER}")
    a = TelegramAdapter(PlatformConfig(enabled=True, token="t", extra={},
                                       home_channel=HomeChannel(Platform.TELEGRAM, str(OWNER), "Brian")))
    a._bot = AsyncMock()
    a._app = MagicMock()
    a.handle_message = AsyncMock()
    return a


def _tap(data, *, user=OWNER, chat=OWNER, chat_type="private", is_bot=False):
    card = SimpleNamespace(chat_id=chat, message_id=901, message_thread_id=None, text=None,
                           chat=SimpleNamespace(id=chat, type=chat_type))
    query = AsyncMock(data=data, message=card, inline_message_id=None,
                      from_user=SimpleNamespace(id=user, first_name="Brian", full_name="Brian F", is_bot=is_bot))
    return SimpleNamespace(callback_query=query)


@pytest.mark.asyncio
@pytest.mark.parametrize("data, command", [
    (f"sk:a:{PID}:{DIGEST}", f"/skills approve {PID} {DIGEST}"),
    (f"sk:r:{PID}", f"/skills reject {PID}"),
])
async def test_owner_tap_runs_exactly_the_requests_command(adapter, data, command):
    tap = _tap(data)
    await adapter._handle_callback_query(tap, MagicMock())
    (event,), _ = adapter.handle_message.await_args
    assert event.text == command and event.get_command() == "skills"
    assert event.source.user_id == str(OWNER) and event.source.chat_type == "dm" and not event.source.is_bot
    tap.callback_query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("tap", [
    _tap(f"sk:a:{PID}:{DIGEST}", is_bot=True),                        # a bot
    _tap(f"sk:a:{PID}:{DIGEST}", user=OTHER),                         # someone else, in the owner's DM
    _tap(f"sk:a:{PID}:{DIGEST}", user=OTHER, chat=OTHER),             # an allowlisted user, own DM with the bot
    _tap(f"sk:a:{PID}:{DIGEST}", user=999, chat=999),                 # nobody the allowlist admits
    _tap(f"sk:a:{PID}:{DIGEST}", chat=-100777, chat_type="supergroup"),  # a group
    _tap(f"sk:a:{PID}:{DIGEST} all"),                                 # malformed / smuggled args
    _tap("sk:a:all"),
    _tap(f"sk:a:{PID}"),                                              # approve without its hash
], ids=["bot", "other-user", "other-users-dm", "unadmitted", "group", "smuggled", "all", "no-hash"])
async def test_refused_taps_never_reach_the_command(adapter, tap):
    await adapter._handle_callback_query(tap, MagicMock())
    adapter.handle_message.assert_not_awaited()
    tap.callback_query.answer.assert_awaited()  # refused with a toast, never left spinning


@pytest.mark.asyncio
async def test_no_home_channel_refuses_every_tap(adapter):
    adapter.config.home_channel = None
    tap = _tap(f"sk:a:{PID}:{DIGEST}")
    await adapter._handle_callback_query(tap, MagicMock())
    adapter.handle_message.assert_not_awaited()


def test_skills_runs_mid_turn_so_a_tap_during_the_staging_turn_is_not_refused():
    from gateway.run import GatewayRunner
    from hermes_cli.commands import resolve_command
    runner = object.__new__(GatewayRunner)
    kind, target = runner._busy_slash_route(resolve_command("skills"))
    assert kind == "plain" and target.__name__ == "_handle_skills_command"


@pytest.mark.asyncio
async def test_a_tap_applies_the_staged_locked_edit_through_the_gateway_handler(adapter, tmp_path, monkeypatch):
    """Stage a locked-skill patch, tap Approve with the hash the request carries, run the event the tap
    produced through the gateway's real /skills handler: the edit applies and the skill stays locked.
    The same tap with a hash for different content applies nothing."""
    from approval import write_approval as wa
    from gateway.run import GatewayRunner
    from hermes_cli.write_approval_commands import record_hash
    from tools import skill_usage
    from tools.skill_manager_tool import _create_skill, skill_manage

    skills = tmp_path / ".hermes" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(skills.parent))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    runner = object.__new__(GatewayRunner)
    runner._write_approval_setter = lambda *a: None
    with patch("tools.skills_tool.SKILLS_DIR", skills), \
            patch("agent.skill_utils.get_all_skills_dirs", return_value=[skills]):
        assert _create_skill("locked-skill", "---\nname: locked-skill\ndescription: d\n---\n\nDo the thing.\n")["success"]
        assert skill_usage.set_locked("locked-skill", True)
        pid = json.loads(skill_manage(name="locked-skill", action="patch", old_string="Do the thing.",
                                      new_string="Do the new thing."))["pending_id"]
        digest = record_hash(wa.get_pending(wa.SKILLS, pid))

        await adapter._handle_callback_query(_tap(f"sk:a:{pid}:{'f' * 12}"), MagicMock())
        await adapter._handle_callback_query(_tap(f"sk:a:{pid}:{digest}"), MagicMock())
        wrong, right = (call.args[0] for call in adapter.handle_message.await_args_list)
        assert "hash does not match" in await runner._handle_skills_command(wrong)
        assert "Do the thing." in (skills / "locked-skill" / "SKILL.md").read_text()
        assert "Approved 1" in await runner._handle_skills_command(right)
        assert "Do the new thing." in (skills / "locked-skill" / "SKILL.md").read_text()
        assert skill_usage.is_locked("locked-skill")
