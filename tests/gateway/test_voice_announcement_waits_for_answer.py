"""A background result never cuts in ahead of the answer someone in the call is waiting for, and in
an active conversation it is offered in one line rather than read.

At 21:55:36 (2026-12-21) the LED rundown's announcement played 0.2 s after Brian finished asking
about the game: the call was briefly silent, so it counted as a pause. A request the call took and
no reply has answered yet is not a pause. And while the person is mid-conversation, the result is
offered ("Separately, your LED rundown is ready. Want it now?"): only that line is spoken, the full
text posts to the chat.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.call_policy.announcements import HEARD_HOLD_SECONDS, TAKEN_HOLD_SECONDS, CallRequests
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.discord.voice import delivery as voice_delivery
from tests.gateway.discord_voice_call_fakes import CHAT, GID, call


def _runner(adapter):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    runner._voice_ack_guild_for = lambda source: GID
    runner._delivery_adapter_for = lambda source: adapter
    return runner


def _result_event(origin="delegation_result"):
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), user_id="u1", chat_type="group")
    event = MessageEvent(text="[background task finished]", message_type=MessageType.TEXT, source=source, internal=True)
    event.set_turn_origin(origin)
    return event


def _asked(adapter):
    """Someone finished a question and the gateway has its transcript."""
    adapter.play_heard_cue = lambda gid: None  # the tick itself is heard_cue.py's business
    adapter.voice_utterance_heard(GID)
    adapter.voice_request_taken(GID)


@pytest.mark.asyncio
async def test_a_result_waits_for_the_answer_to_a_pending_request_not_just_for_silence():
    adapter, _receiver, mixer = call()
    _asked(adapter)
    delivered = asyncio.ensure_future(_runner(adapter)._deliver_voice_reply(_result_event(), ["0.3"]))
    await asyncio.sleep(1.5)  # health: allow HX013 -- a silent stretch well past the 0.8 s pause
    assert not mixer.children  # the call is quiet, but the question is unanswered
    # The reply to the question plays and ends (the delivery ledger's report of every reply).
    voice_delivery.record_spoken(adapter, GID, voice_delivery.REPLY, "", False, 0.5, None, reason="")
    await asyncio.wait_for(delivered, 5)
    (spoken,) = mixer.children
    assert spoken.name == "announcement"


@pytest.mark.asyncio
async def test_with_no_request_open_a_result_still_plays_at_the_pause():
    adapter, _receiver, mixer = call()
    await asyncio.wait_for(_runner(adapter)._deliver_voice_reply(_result_event(), ["0.3"]), 3)
    assert [c.name for c in mixer.children] == ["announcement"]


def test_a_reply_that_ends_answers_the_request_and_an_unanswered_one_lapses():
    requests = CallRequests()
    requests.heard(10.0)
    requests.taken(11.0)
    assert requests.awaiting_reply(60.0)
    requests.answered(12.0)  # a reply that began after the request ended
    assert not requests.awaiting_reply(13.0)
    requests.heard(20.0)
    requests.taken(21.0)  # answered by text only, or not at all
    assert requests.awaiting_reply(21.0 + TAKEN_HOLD_SECONDS - 0.1)
    assert not requests.awaiting_reply(21.0 + TAKEN_HOLD_SECONDS)


def test_noise_the_gateway_never_got_a_transcript_for_holds_only_briefly():
    requests = CallRequests()
    requests.heard(100.0)
    assert requests.awaiting_reply(100.0 + HEARD_HOLD_SECONDS - 0.1)
    assert not requests.awaiting_reply(100.0 + HEARD_HOLD_SECONDS)


def test_talking_over_a_reply_leaves_the_new_request_open():
    requests = CallRequests()
    requests.heard(10.0)
    requests.taken(10.5)
    requests.heard(14.0)  # said while the reply that began at 12 s plays
    requests.taken(14.5)
    requests.answered(12.0)
    assert requests.awaiting_reply(16.0)


def test_an_active_conversation_gets_an_offer_and_an_idle_call_the_full_result():
    adapter, _receiver, _mixer = call()
    runner = _runner(adapter)
    idle = _result_event()
    assert runner._voice_offer_note(idle) == [] and not getattr(idle, "_voice_offer", False)
    _asked(adapter)
    active = _result_event()
    (note,) = runner._voice_offer_note(active)
    assert "offers it" in note and active._voice_offer is True
    assert runner._voice_offer_note(_result_event(origin=None)) == []  # not a background result


def test_offers_switched_off_read_every_result_in_full():
    adapter, _receiver, _mixer = call()
    adapter.voice_announcer.join(GID, True, offers=False)  # discord.voice_announcement_offers: false
    _asked(adapter)
    assert _runner(adapter)._voice_offer_note(_result_event()) == []


@pytest.mark.asyncio
async def test_only_the_offer_line_is_spoken(monkeypatch, tmp_path):
    spoken = []

    def tts(text, output_path):
        spoken.append(text)
        path = tmp_path / "offer.ogg"
        path.write_bytes(b"ogg")
        return json.dumps({"success": True, "file_path": str(path)})

    monkeypatch.setattr("tools.tts_tool.text_to_speech_tool", tts)
    runner = _runner(SimpleNamespace())
    runner._delivery_adapter_for = lambda source: None
    runner._deliver_voice_reply = AsyncMock()
    event = _result_event()
    event._voice_offer = True
    reply = ("Separately, your LED rundown is ready. Want it now, or stay on the game?\n\n"
             "## LED frameworks\nWLED is the easy pick for most rigs.")
    await runner._send_voice_reply(event, reply)
    assert spoken == ["Separately, your LED rundown is ready. Want it now, or stay on the game?"]
    runner._deliver_voice_reply.assert_awaited_once()
