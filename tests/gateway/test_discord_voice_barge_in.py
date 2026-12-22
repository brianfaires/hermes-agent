"""Talking over the bot in a Discord call (barge-in, ``voice/mic_guard.py``).

With barge-in on (the default, read when the bot joins), the mic stays open while the bot talks:
continuous speech stops the reply and the delivery ledger records the cut; a short backchannel
("mm-hmm") only ducks it and its audio is dropped; a progress line is cut the same way. In speaker
mode (``/voice speakers on``) the receiver is paused while the bot talks, so the call's speakers
never feed the bot its own voice.

The adapter runs against ``discord_voice_call_fakes``: a timed fake mixer and the real receiver.
"""

import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from tests.gateway.discord_voice_call_fakes import (
    BYTES_PER_SECOND, CHAT, GID, MODULE, SPEAKER, call as _call, talk as _talk,
)
from tests.waiting import async_wait_until

async def _reply(adapter, mixer, seconds):
    from plugins.platforms.discord.voice import delivery
    from plugins.platforms.discord.voice.streamed_reply import play_clips

    async def clips():
        yield str(seconds)

    with delivery.reply_speaker(SPEAKER):
        return await play_clips(adapter, MODULE, GID, mixer, clips())


@pytest.mark.asyncio
async def test_talking_over_a_reply_stops_it_and_the_ledger_shows_the_cut():
    adapter, receiver, mixer = _call()
    reply = asyncio.ensure_future(_reply(adapter, mixer, 20.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    talking = asyncio.ensure_future(_talk(receiver, 1.5))
    assert await asyncio.wait_for(reply, 5) is True  # stopped long before its 20 s ran out
    assert not receiver._paused and mixer.levels[0] == 0.3  # mic open; ducked before it stopped
    notice = adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert "CUT OFF" in notice and "someone started talking over it" in notice
    await talking
    assert receiver.check_silence() == [] and receiver._buffers[7]  # their words stay, to become a turn


@pytest.mark.asyncio
async def test_a_backchannel_only_ducks_the_reply_and_is_dropped():
    adapter, receiver, mixer = _call()
    reply = asyncio.ensure_future(_reply(adapter, mixer, 3.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await _talk(receiver, 0.3)  # "mm-hmm"
    assert await asyncio.wait_for(reply, 5) is True
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert 0.3 in mixer.levels and mixer.levels[-1] == 1.0  # ducked, then back to full volume
    assert not any(receiver._buffers.values())  # never becomes a turn


@pytest.mark.asyncio
async def test_someone_not_allowed_to_talk_to_the_bot_cannot_interrupt_it():
    adapter, receiver, mixer = _call()
    reply = asyncio.ensure_future(_reply(adapter, mixer, 1.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await _talk(receiver, 0.8, ssrc=9, user=99)  # a stranger in the channel, long enough to stop it
    assert await asyncio.wait_for(reply, 5) is True
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert 0.3 not in mixer.levels  # never even ducked


@pytest.mark.asyncio
async def test_a_backchannel_drops_only_that_speakers_audio():
    adapter, receiver, mixer = _call()
    adapter._allowed_user_ids.add("43")
    receiver.map_ssrc(8, 43)
    with receiver._lock:  # another speaker's words from a moment ago, not yet a turn
        receiver._buffers[8].extend(b"\x00" * 19200)
        receiver._last_packet_time[8] = time.monotonic() - 0.5
    reply = asyncio.ensure_future(_reply(adapter, mixer, 2.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await _talk(receiver, 0.3)  # "mm-hmm" from the first speaker
    assert await asyncio.wait_for(reply, 5) is True
    assert 0.3 in mixer.levels and mixer.levels[-1] == 1.0  # it was a backchannel
    assert not receiver._buffers.get(7) and receiver._buffers[8]  # the other speaker's words stay


@pytest.mark.asyncio
async def test_speaker_mode_drops_mic_audio_while_the_bot_talks():
    adapter, receiver, mixer = _call(speakers=True)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 1.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    assert receiver._paused  # VoiceReceiver._on_packet drops every packet while paused
    receiver._running = True
    receiver._on_packet(b"\x80\x78" + b"\x00" * 30)
    assert not receiver._buffers and receiver._packet_debug_count == 0
    assert await asyncio.wait_for(reply, 5) is True
    await async_wait_until(lambda: not receiver._paused, what="mic open again")  # after the speech's tail
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert adapter.set_voice_speaker_mode(GID, False) and not adapter.set_voice_speaker_mode(999, True)


@pytest.mark.asyncio
async def test_a_progress_line_is_cut_when_someone_talks(caplog):
    adapter, receiver, mixer = _call()
    lines = adapter.voice_progress_lines
    ticket = lines.reserve(GID)
    line = asyncio.ensure_future(lines.play(ticket, "20.0"))
    await async_wait_until(lambda: mixer.speech_active, what="line playing")
    with caplog.at_level(logging.INFO):
        talking = asyncio.ensure_future(_talk(receiver, 1.0))
        assert await asyncio.wait_for(line, 5) is True
    assert ticket.cut_reason == "someone started talking over it" and ticket.delivery[0]
    assert "Voice progress line cut: someone started talking" in caplog.text
    await talking


@pytest.mark.asyncio
async def test_barge_in_off_keeps_the_mic_closed_as_before():
    adapter, receiver, mixer = _call(barge_in=False)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 0.5))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    assert receiver._paused
    assert await asyncio.wait_for(reply, 5) is True and not receiver._paused


def test_voice_speakers_command_sets_speaker_mode_for_the_bound_call():
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource
    calls = []
    adapter = SimpleNamespace(set_voice_speaker_mode=lambda gid, on: calls.append((gid, on)) or gid == GID)
    runner = object.__new__(GatewayRunner)
    runner._delivery_adapter_for = lambda source: adapter
    event = SimpleNamespace(source=SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), chat_type="group"))
    runner._voice_ack_guild_for = lambda source: GID
    assert "Speaker mode on" in runner._voice_speakers_command(event, ["on"])
    assert "Speaker mode off" in runner._voice_speakers_command(event, ["off"])
    assert "Usage" in runner._voice_speakers_command(event, [])
    runner._voice_ack_guild_for = lambda source: None  # no call bound to this chat
    assert runner._voice_speakers_command(event, ["on"]) == "Not in a voice channel."
    assert calls == [(GID, True), (GID, False)]


class _LiveSession:
    """A live STT session that has heard ``heard`` (no network)."""

    def __init__(self, heard):
        self.heard = heard

    def set_input_rate(self, rate):
        pass

    def partial_transcript(self):
        return self.heard

    def push_audio(self, pcm):
        pass

    def cancel(self):
        pass


@pytest.mark.asyncio
async def test_words_that_cut_in_get_at_least_the_unclear_wait_before_they_end():
    """Live call, 2026-12-21: someone who talks over the bot pauses to think, and a finished-sounding
    "That's wrong." taken after 0.7 s left them cut off in turn."""
    from unittest.mock import AsyncMock

    from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy
    from plugins.platforms.discord.voice.live_listen import CallListening

    adapter, receiver, mixer = _call()

    async def open_stream():
        return _LiveSession("That's wrong.")

    adapter._voice_listen_policy = AsyncMock(return_value=ListenPolicy(EndpointWaits(), open_stream))
    listening = CallListening(adapter, GID, receiver)
    await listening.tick()  # the call starts: live transcription on
    reply = asyncio.ensure_future(_reply(adapter, mixer, 20.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    receiver.map_ssrc(7, int(SPEAKER))
    frame, end = b"\x00" * (BYTES_PER_SECOND // 50), time.monotonic() + 1.2
    while time.monotonic() < end:  # they talk over it, heard by the live session as they go
        with receiver._lock:
            receiver._buffers[7].extend(frame)
            receiver._last_packet_time[7] = time.monotonic()
        receiver.pcm_tap(7, frame)
        await listening.tick()
        await asyncio.sleep(0.02)  # health: allow HX013 -- Discord's packet cadence is what is simulated
    assert await asyncio.wait_for(reply, 5) is True
    assert "CUT OFF" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    receiver._last_packet_time[7] = time.monotonic() - 0.8
    assert receiver.check_silence() == []  # past the 0.7 s finished wait: still theirs
    receiver._last_packet_time[7] = time.monotonic() - 1.6
    assert [user for user, _pcm in receiver.check_silence()] == [int(SPEAKER)]  # the 1.5 s unclear wait


class _LiveSession:
    """A live STT session that has heard ``heard`` so far and finalizes on it."""

    def __init__(self, heard):
        self.heard, self.cancelled = heard, False

    def partial_transcript(self):
        return self.heard

    def push_audio(self, pcm):
        pass

    def finalize(self, timeout=20.0):
        return {"success": True, "transcript": self.heard, "provider": "fake"}

    def cancel(self):
        self.cancelled = True


def _live_transcript(adapter, receiver, heard, ssrc=7):
    """Live transcription on for the call, with ``ssrc``'s utterance in progress heard as ``heard``."""
    from unittest.mock import AsyncMock

    from gateway.call_policy.endpointing import EndpointWaits, ListenPolicy
    from plugins.platforms.discord.voice.live_listen import CallListening, _Stream
    listening = CallListening(adapter, GID, receiver)
    listening._policy = ListenPolicy(EndpointWaits(), AsyncMock())
    receiver.endpoint = listening
    stream = listening._streams[ssrc] = _Stream()
    stream.session = _LiveSession(heard)
    return listening


@pytest.mark.asyncio
@pytest.mark.parametrize("heard", ["", "Mm-hmm."])
async def test_with_live_transcription_speech_without_a_real_word_only_ducks_the_reply(heard):
    """Live call 2026-12-21: background talk (no words) and a long "Mm-hmm." each stopped a reply."""
    adapter, receiver, mixer = _call()
    _live_transcript(adapter, receiver, heard)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 3.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await _talk(receiver, 1.2)  # well past the 0.6 s that stops it by duration
    assert await asyncio.wait_for(reply, 5) is True
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert 0.3 in mixer.levels and mixer.levels[-1] == 1.0  # ducked, then back to full volume
    assert not any(receiver._buffers.values())  # never becomes a turn


@pytest.mark.asyncio
async def test_with_live_transcription_a_real_word_stops_the_reply():
    adapter, receiver, mixer = _call()
    _live_transcript(adapter, receiver, "Wait, that's the wrong one")
    reply = asyncio.ensure_future(_reply(adapter, mixer, 20.0))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    talking = asyncio.ensure_future(_talk(receiver, 1.5))
    assert await asyncio.wait_for(reply, 5) is True
    assert "CUT OFF" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    await talking
    assert receiver._buffers[7]  # their words stay, to become a turn


@pytest.mark.asyncio
async def test_a_backchannel_over_the_end_of_a_reply_never_becomes_a_turn():
    """Speech that ducked the bot and said only "mm-hmm" is dropped even when the reply ends first."""
    from unittest.mock import AsyncMock
    adapter, receiver, mixer = _call()
    adapter._voice_input_callback = AsyncMock()
    _live_transcript(adapter, receiver, "Mm-hmm.")
    reply = asyncio.ensure_future(_reply(adapter, mixer, 0.8))
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await asyncio.sleep(0.3)
    await _talk(receiver, 1.0)  # ducks it, and it ends meanwhile
    assert await asyncio.wait_for(reply, 5) is True
    with receiver._lock:
        receiver._last_packet_time[7] -= 2.0
    utterances = receiver.check_silence()
    assert utterances  # the receiver ended it as an utterance...
    for user_id, pcm in utterances:
        await adapter._process_voice_input(GID, user_id, pcm, CHAT)
    adapter._voice_input_callback.assert_not_awaited()  # ...but it was only a backchannel


@pytest.mark.asyncio
async def test_speaker_mode_keeps_the_mic_closed_while_the_speech_tail_plays():
    """Live call 2026-12-21: on open speakers the end of a reply came back as a new utterance."""
    adapter, receiver, mixer = _call(speakers=True)
    reply = asyncio.ensure_future(_reply(adapter, mixer, 0.3))
    assert await asyncio.wait_for(reply, 5) is True
    ended = time.monotonic()
    assert receiver._paused  # the tail still plays from the listener's speakers
    await async_wait_until(lambda: not receiver._paused, what="mic open again", timeout=3)
    assert 0.6 <= time.monotonic() - ended <= 1.5  # voice_speakers_tail_ms: 800


@pytest.mark.asyncio
async def test_speaker_mode_tail_follows_config():
    from plugins.platforms.discord.voice.mic_guard import speakers_tail_seconds
    assert speakers_tail_seconds({"voice_speakers_tail_ms": 0}) == 0.0
    assert speakers_tail_seconds({"voice_speakers_tail_ms": "soon"}) == speakers_tail_seconds({}) == 0.8
    adapter, receiver, mixer = _call()
    adapter.voice_mic_guard.join(GID, {"voice_speakers_tail_ms": 0})
    assert adapter.set_voice_speaker_mode(GID, True)
    assert await asyncio.wait_for(_reply(adapter, mixer, 0.2), 5) is True
    assert not receiver._paused  # no tail: open at once, as before


async def _heard_after_reply(speakers, heard, said="I can hear you just fine. Your words are coming through to me."):
    """The bot says ``said`` in the call, then the mic hears ``heard``: what reaches the gateway."""
    from unittest.mock import AsyncMock
    adapter, receiver, mixer = _call(speakers=speakers)
    adapter._voice_input_callback = AsyncMock()
    adapter.note_voice_spoken(str(CHAT), said)
    assert await asyncio.wait_for(_reply(adapter, mixer, 0.2), 5) is True
    await async_wait_until(lambda: not receiver._paused, what="mic open again", timeout=3)
    _live_transcript(adapter, receiver, heard)
    await _talk(receiver, 0.6)
    with receiver._lock:
        receiver._last_packet_time[7] -= 2.0
    utterances = receiver.check_silence()
    assert utterances
    for user_id, pcm in utterances:
        await adapter._process_voice_input(GID, user_id, pcm, CHAT)
    return adapter._voice_input_callback


@pytest.mark.asyncio
async def test_speaker_mode_drops_the_bots_own_words_heard_back():
    """Live call 2026-12-21, 22:07:48: "... Are coming through to me." was the reply's own tail."""
    callback = await _heard_after_reply(True, "... Are coming through to me.")
    callback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("speakers,heard", [
    (True, "You can't hear me?"),  # the person's own words still get through between replies
    (False, "... Are coming through to me."),  # headphones: nothing is dropped as an echo
])
async def test_speech_that_is_not_an_echo_on_speakers_still_becomes_a_turn(speakers, heard):
    callback = await _heard_after_reply(speakers, heard)
    callback.assert_awaited_once()
    assert callback.await_args.kwargs["transcript"] == heard
