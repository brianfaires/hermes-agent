"""Restart notices reach the chats a person is in, nobody else.

The audience (``gateway/restart_audience.py``) is every chat with a human turn in the last 20 minutes.
The launch profile's Telegram home is told only when nobody asked for the stop (supervisor, host, crash)
and no active chat was told. Bot authors, internal events and stale chats get nothing; the next boot says
"back online" to exactly the chats the stop told.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway.run as gateway_run
from gateway import restart_audience
from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.restart_notice import planned_restart_marker_path, write_planned_restart_marker
from gateway.session import SessionSource
from gateway.session_envelope import restore_native
from tests.gateway.restart_test_helpers import make_restart_runner

ONLINE = "♻️ Gateway online — Hermes is back and ready."


def _adapter():
    return SimpleNamespace(send_path_degraded=False,
                           send=AsyncMock(return_value=SendResult(success=True, message_id="n")))


def _homes(telegram: str, discord: str) -> GatewayConfig:
    return GatewayConfig(platforms={
        Platform.TELEGRAM: PlatformConfig(enabled=True, token="***", home_channel=HomeChannel(
            platform=Platform.TELEGRAM, chat_id=telegram, name="tg home")),
        Platform.DISCORD: PlatformConfig(enabled=True, token="***", home_channel=HomeChannel(
            platform=Platform.DISCORD, chat_id=discord, name="dc home")),
    })


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host multiplexer: launch profile and served ``coder``, each with Telegram + Discord homes."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr("gateway.drain_control.drain_notification_suppressed", lambda: False)
    runner, _ = make_restart_runner()
    runner.config = _homes("launch-tg", "launch-dc")
    runner.config.multiplex_profiles = True
    runner.config.sessions_dir = tmp_path / "sessions"
    bots = {None: {Platform.TELEGRAM: _adapter(), Platform.DISCORD: _adapter()},
            "coder": {Platform.TELEGRAM: _adapter(), Platform.DISCORD: _adapter()}}
    runner.adapters = bots[None]
    runner._profile_configs = {"coder": _homes("coder-tg", "coder-dc")}
    runner._profile_adapters = {"coder": bots["coder"]}
    runner._home_shutdown_notice = None
    runner._planned_takeover_shutdown = False
    runner._planned_restart_notice_lock = None
    return runner, bots


def _sends(bots) -> list[tuple]:
    """``(profile, platform, chat_id)`` for every send any bot made."""
    return sorted((profile or "default", platform.value, call.args[0])
                  for profile, adapters in bots.items() for platform, bot in adapters.items()
                  for call in bot.send.await_args_list)


def _person(chat_id: str, *, platform=Platform.DISCORD, profile="coder", **kw) -> SessionSource:
    return SessionSource(platform=platform, chat_id=chat_id, chat_type="group", user_id="brian",
                         profile=profile, **kw)


@pytest.mark.asyncio
async def test_an_initiated_restart_notifies_active_chats_only(host, tmp_path):
    runner, bots = host
    runner._note_human_turn(_person("coder-thread"))  # Brian, 1 min ago, in a coder Discord chat
    runner._note_human_turn(_person("bot-chat", is_bot=True))  # another org bot: not a human turn
    runner._note_human_turn(_person("hook", platform=Platform.WEBHOOK))  # machine ingress
    restart_audience.record_restart_initiator("coder", tmp_path)
    runner._restart_requested = True

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == [("coder", "discord", "coder-thread")]
    # The next boot owes "online" to exactly that audience.
    fields = runner._restart_marker_fields()
    assert fields["initiator"] == "coder"
    assert [t["chat_id"] for t in fields["targets"]] == ["coder-thread"]


@pytest.mark.asyncio
async def test_unknown_initiator_falls_back_to_the_launch_telegram_home(host):
    runner, bots = host
    agent_session = "agent:coder:discord:group:kanban-chat"
    runner._running_agents = {agent_session: object()}  # a turn no person started: no notice

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == [("default", "telegram", "launch-tg")]


@pytest.mark.asyncio
async def test_unknown_initiator_tells_active_chats_and_skips_the_launch_telegram_home(host):
    """systemd or a host stop names nobody: the person mid-conversation gets one notice, and the launch
    profile's Telegram stays quiet; the next boot owes "back online" to that chat alone."""
    runner, bots = host
    runner._note_human_turn(_person("coder-thread"))

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == [("coder", "discord", "coder-thread")]
    fields = runner._restart_marker_fields()
    assert fields["initiator"] is None
    assert [t["chat_id"] for t in fields["targets"]] == ["coder-thread"]


@pytest.mark.asyncio
@pytest.mark.parametrize("initiator", ["default", "coder"])
async def test_an_initiated_restart_with_nobody_around_is_silent(host, tmp_path, initiator):
    """A release restarts the gateway while no person is in a chat: nobody is told, now or at boot."""
    runner, bots = host
    restart_audience.record_restart_initiator(initiator, tmp_path)
    runner._restart_requested = True

    await runner._notify_active_sessions_of_shutdown()
    write_planned_restart_marker(recipients=runner._restart_marker_fields())
    await runner._replay_pending_planned_restart_notification()

    assert _sends(bots) == []
    assert not planned_restart_marker_path().exists()


@pytest.mark.asyncio
async def test_stale_human_turns_and_stale_initiator_records_do_not_count(host, tmp_path, monkeypatch):
    runner, bots = host
    runner._note_human_turn(_person("old-chat"), seen_at=time.time() - 21 * 60)
    restart_audience.record_restart_initiator("coder", tmp_path)
    stale = json.loads(restart_audience.initiator_path(tmp_path).read_text())
    stale["requested_at"] -= restart_audience.INITIATOR_TTL_SECONDS + 1
    restart_audience.initiator_path(tmp_path).write_text(json.dumps(stale))

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == [("default", "telegram", "launch-tg")]


@pytest.mark.asyncio
async def test_chat_restart_leaves_the_requesting_chat_to_its_ack(host):
    runner, bots = host
    requester = _person("coder-thread")
    runner._note_human_turn(requester)
    runner._restart_requested = True
    runner._restart_command_source = requester

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == []
    assert runner._restart_marker_fields()["targets"] == []


@pytest.mark.asyncio
async def test_next_boot_says_online_to_the_recorded_audience_and_remembers_it(host):
    runner, bots = host
    requester = _person("restart-chat", platform=Platform.TELEGRAM)
    runner._note_human_turn(_person("coder-thread"), seen_at=time.time() - 60)
    runner._note_human_turn(requester, seen_at=time.time() - 30)
    runner._restart_requested = True
    runner._restart_command_source = requester
    await runner._notify_active_sessions_of_shutdown()
    write_planned_restart_marker(recipients=runner._restart_marker_fields())
    for bot in (b for adapters in bots.values() for b in adapters.values()):
        bot.send.reset_mock()
    runner._human_turns = None  # a fresh process

    await runner._replay_pending_planned_restart_notification()

    assert _sends(bots) == [("coder", "discord", "coder-thread")]
    assert all(call.args[1] == ONLINE for b in bots["coder"].values() for call in b.send.await_args_list)
    assert not planned_restart_marker_path().exists()
    # Human turns survive the restart, the /restart chat's too: a second restart within the window
    # still reaches both chats.
    assert sorted(t["chat_id"] for t, _s in runner._active_human_targets()) == ["coder-thread", "restart-chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("initiator, told", [("coder", []), (None, [("default", "telegram", "launch-tg")])])
async def test_marker_without_an_audience_tells_the_launch_home_unless_the_stop_was_asked_for(
        host, tmp_path, initiator, told):
    """The stopping gateway predates the audience (or crashed): the CLI's record says whether someone asked."""
    runner, bots = host
    planned_restart_marker_path().write_text("{}", encoding="utf-8")
    if initiator:
        restart_audience.record_restart_initiator(initiator, tmp_path)

    runner._take_boot_restart_initiator()
    await runner._replay_pending_planned_restart_notification()

    assert _sends(bots) == told
    assert not restart_audience.initiator_path(tmp_path).exists(), "the record is consumed by the boot"


def test_boot_consumes_the_initiator_record_even_with_no_marker(host, tmp_path):
    """A record from a restart that never happened must not name the initiator of a later stop."""
    runner, _bots = host
    restart_audience.record_restart_initiator("coder", tmp_path)

    runner._take_boot_restart_initiator()

    assert restart_audience.read_restart_initiator(tmp_path) is None


@pytest.mark.asyncio
async def test_a_chat_not_told_going_down_is_not_owed_back_online(host):
    """An opted-out platform's active chat gets no shutdown notice, so the next boot owes it nothing
    and the marker is cleared instead of being replayed on every reconnect."""
    runner, bots = host
    runner.config.platforms[Platform.DISCORD].gateway_restart_notification = False
    runner._note_human_turn(_person("coder-thread"))
    runner._restart_requested = True

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == [("default", "telegram", "launch-tg")]
    assert [t["chat_id"] for t in runner._restart_marker_fields()["targets"]] == ["launch-tg"]


@pytest.mark.asyncio
async def test_a_refused_back_online_notice_is_not_owed_forever(host):
    runner, bots = host
    write_planned_restart_marker(recipients={"initiator": None, "targets": [
        {"platform": "discord", "chat_id": "coder-thread", "profile": "coder"}]})
    runner.config.platforms[Platform.DISCORD].gateway_restart_notification = False  # opted out since

    await runner._replay_pending_planned_restart_notification()

    assert _sends(bots) == []
    assert not planned_restart_marker_path().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["takeover", "restart loop"])
async def test_takeover_and_restart_loop_tell_nobody(host, monkeypatch, why):
    runner, bots = host
    runner._note_human_turn(_person("coder-thread"))
    if why == "takeover":
        runner._planned_takeover_shutdown = True
    else:
        monkeypatch.setattr(runner, "_home_shutdown_notice_muted_by_loop", lambda: True)

    await runner._notify_active_sessions_of_shutdown()

    assert _sends(bots) == []
    assert runner._restart_marker_fields()["targets"] == []


@pytest.mark.parametrize(("kind", "counted"), [("person", True), ("bot", False), ("internal", False)])
def test_admitted_inbound_messages_count_only_when_a_person_wrote_them(host, kind, counted):
    """Both admission paths (a cold message and a busy-session steer) go through ``_admit_inbound_turn``."""
    runner, _bots = host
    runner._admit_bot_message_for_source = lambda source: True
    runner._admit_bot_chain = lambda event: True
    event = SimpleNamespace(source=_person("chat", is_bot=kind == "bot"), internal=kind == "internal")

    assert runner._admit_inbound_turn(event) is True

    assert [t["chat_id"] for t, _s in runner._active_human_targets()] == (["chat"] if counted else [])


@pytest.mark.parametrize("internal", [False, True])
def test_self_injected_goal_and_heartbeat_prompts_are_not_human_turns(host, internal):
    """A goal continuation or heartbeat tick is admitted like a message but nobody wrote it."""
    runner, _bots = host
    runner._admit_bot_message_for_source = lambda source: True
    runner._admit_bot_chain = lambda event: True
    event = runner._synthetic_prompt_event(_person("chat"), "keep going", internal=internal)

    assert runner._admit_inbound_turn(event) is True

    assert runner._active_human_targets() == []


def test_goal_prompt_recovered_from_its_durable_row_is_not_a_human_turn(host):
    """A restart replays the admitted row; the restored event must still read as gateway-written."""
    runner, _bots = host
    runner._admit_bot_message_for_source = lambda source: True
    runner._admit_bot_chain = lambda event: True
    source = _person("chat")
    event = restore_native({"text": "keep going", "native_text_v1": {
        "source": {**source.to_dict(), "is_bot": False}, "timestamp": "2026-12-20T10:00:00",
        "event": {"inherit_channel_pin": True}}})

    assert runner._admit_inbound_turn(event) is True

    assert runner._active_human_targets() == []


def test_cli_stamp_keeps_the_audience_the_stopping_gateway_recorded(host):
    write_planned_restart_marker(recipients={"initiator": "coder", "targets": [{"platform": "telegram",
                                                                               "chat_id": "coder-tg"}]})
    write_planned_restart_marker()  # `gateway restart --all` stamps after the old host is gone

    data = json.loads(planned_restart_marker_path().read_text())
    assert data["initiator"] == "coder" and data["targets"][0]["chat_id"] == "coder-tg"
