"""Background work the person asked to stop says nothing more in the call. "Cancel it." stopped the
fork research and the bot said "Cancelled the Hermes fork research."; ten seconds later the stopped
batch's completion ran a turn whose reply played behind the results chime and posted again ("The
fork research is fully stopped, with no rundown from it.", 2026-12-21 22:01:49). Such a reply now
neither plays nor posts while the chat's call is live; one carrying an attachment still posts,
silently. Outside a call, and for work that finished or was stopped by the stall monitor, nothing
changes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway.run as gateway_run
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_notifications import _watch_notification_metadata
from gateway.session import SessionSource

_SOURCE = SessionSource(platform=Platform.DISCORD, chat_id="700", chat_type="group", user_id="42")


def _batch(*statuses, **extra) -> dict:
    results = [{"task_index": i, "status": status, "summary": ""} for i, status in enumerate(statuses)]
    return {"type": "async_delegation", "delegation_id": "deleg_1", "session_key": "agent:main:discord:group:700",
            "results": results, "completion_ids": ["deleg_1"], **extra}


@pytest.mark.parametrize("evt, quiet", [
    (_batch("interrupted"), True),
    (_batch("cancelled", "interrupted"), True),
    (_batch("completed"), False),
    (_batch("interrupted", "completed"), False),
    (_batch("interrupted", stalled_after_quiet_seconds=600), False),  # the stall monitor, not a request
    (_batch("interrupted", completion_ids=["deleg_1", "deleg_2"]), False),  # coalesced with a sibling
])
def test_only_work_stopped_on_request_is_marked_quiet(evt, quiet):
    assert bool(_watch_notification_metadata(evt, _SOURCE).get("completion_stopped")) is quiet


def _runner(in_call: bool):
    runner = object.__new__(gateway_run.GatewayRunner)
    bot = SimpleNamespace()
    runner.adapters = {Platform.DISCORD: bot}
    runner._voice_mode = {}
    runner._delivery_adapter_for = lambda source: bot
    runner._voice_ack_guild_for = lambda source: 1 if in_call else None
    runner._reply_will_be_spoken = lambda source, message_type: True
    runner._send_voice_reply = AsyncMock()  # the call's audio
    return runner


def _stopped_work_turn() -> MessageEvent:
    return MessageEvent(text="[ASYNC DELEGATION BATCH COMPLETE — deleg_1]", message_type=MessageType.TEXT,
                        source=_SOURCE, internal=True, metadata=_watch_notification_metadata(_batch("interrupted"), _SOURCE))


async def _delivered(runner, event: MessageEvent, response: str):
    result = {"final_response": response, "messages": [], "api_calls": 1}
    return await runner._hmwa_deliver_turn_response(
        event, event.source, SimpleNamespace(session_id="s1"), "agent:main:discord:group:700", 1, result, [],
        response, "", False)


@pytest.mark.asyncio
async def test_in_a_call_the_reply_on_stopped_work_neither_plays_nor_posts():
    runner, event = _runner(in_call=True), _stopped_work_turn()
    reply = "The fork research is fully stopped, with no rundown from it."
    assert runner._should_send_voice_reply(event, reply, []) is False
    assert not await _delivered(runner, event, reply)
    runner._send_voice_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reply_with_an_attachment_still_posts_but_stays_silent():
    runner, event = _runner(in_call=True), _stopped_work_turn()
    reply = "Here is what it found before the stop.\nMEDIA:/tmp/partial-forks.md"
    assert runner._should_send_voice_reply(event, reply, []) is False
    assert await _delivered(runner, event, reply) == reply
    runner._send_voice_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_call_the_reply_is_delivered_as_before():
    runner, event = _runner(in_call=False), _stopped_work_turn()
    reply = "The fork research is fully stopped, with no rundown from it."
    assert runner._should_send_voice_reply(event, reply, []) is True
    assert await _delivered(runner, event, reply) == reply
    runner._send_voice_reply.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_mark_survives_the_completions_admission_row(tmp_path, monkeypatch):
    """The completion's turn runs from its committed admission row, restored after a restart too:
    the mark is kept there, and an ordinary result's row stays as it was."""
    from gateway.session_authority import admission_row
    from gateway.session_envelope import restore_native
    from tests.gateway.test_automation_notification_category import _native_owner
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'human-1')
    try:
        def admitted(name, evt):
            marked = {**metadata, **{k: v for k, v in _watch_notification_metadata(evt, source).items()
                                     if k == 'completion_stopped'}}
            event = MessageEvent(text=name, source=source, internal=True, metadata=marked)
            return authority.admit_automation(adapter, event, name)

        for name, evt, quiet in (('stopped', _batch('interrupted'), True), ('finished', _batch('completed'), False)):
            receipt = await admitted(name, evt)
            row = admission_row(authority.persistence.admissions.get(admission_id=receipt.admission_id))
            assert ('completion_stopped' in row['payload']['native_text_v1']['automation']) is quiet
            assert bool(restore_native(row['payload'], runner).metadata.get('completion_stopped')) is quiet
    finally:
        runner.session_store.close_all_db_handles()
