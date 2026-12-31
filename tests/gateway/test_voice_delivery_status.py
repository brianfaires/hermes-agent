"""The model learns what the person in a Discord call actually heard (plugins/platforms/discord/voice/delivery.py).

Each voice-bound item (progress line, acknowledgement, streamed or whole-file reply) settles as
heard in full, cut off, dropped before it was spoken, or text only. The outcome reaches the model
once, on its next request in that call's chat: mid-turn on the newest tool result, otherwise on the
next turn's user-message sidecar notes. It is a labeled block apart from the conversation text,
bounded, deduped, scoped to the call's bound chat and person, and cleared when the call ends.

The adapter tests drive a timed fake of upstream's mixer API (no numpy: the optional "voice" extra CI
does not install); ``TestRealMixerMeasures`` checks the real mixer's measurements without playing.
"""

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway import voice_progress
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.discord.voice import delivery as voice_delivery
from plugins.platforms.discord.voice.delivery import (
    ACK, CUT, DROPPED, NOTICE_HEADER, PROGRESS, REPLY, SPOKEN, TEXT_ONLY, VoiceDeliveryLedger,
)
from tests.waiting import async_wait_until

_BPS = 48000 * 2 * 2


def _pcm(seconds: float) -> bytes:
    return b"\x01" + b"\x00" * (max(4, int(_BPS * seconds) // 4 * 4) - 1)


# ── the ledger ────────────────────────────────────────────────────────────────────────────────

class TestLedger:
    def test_two_people_in_one_call_never_read_each_other(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, DROPPED, "for alice", speaker="alice")
        ledger.record(1, "555", REPLY, CUT, speaker="bob", heard_seconds=2, total_seconds=8)
        alice = ledger.take(1, "555", "alice")
        assert "for alice" in alice and "previous spoken reply" not in alice
        assert ledger.take(1, "555", "alice") is None
        assert "previous spoken reply" in ledger.take(1, "555", "bob")

    def test_each_status_reaches_the_reader_exactly_once_and_is_labeled(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, SPOKEN, "Checking the logs.")
        ledger.record(1, "555", PROGRESS, CUT, "Now reading config.", heard_seconds=1.2, total_seconds=3.0,
                      reason="the turn was interrupted")
        ledger.record(1, "555", PROGRESS, DROPPED, "Found the bug.", reason="it went stale")
        ledger.record(1, "555", PROGRESS, TEXT_ONLY, "A long aside.", reason="too long")
        notice = ledger.take(1, "555")
        assert notice.startswith(NOTICE_HEADER)
        assert notice.splitlines()[1:] == [
            '- HEARD in full — progress line: "Checking the logs."',
            '- CUT OFF after about 1s of 3s (the turn was interrupted); the rest was not heard'
            ' — progress line: "Now reading config."',
            '- NOT HEARD, dropped before it was spoken (it went stale) — progress line: "Found the bug."',
            '- NOT HEARD, text only (too long) — progress line: "A long aside."',
        ]
        assert ledger.take(1, "555") is None  # exactly once

    def test_a_spoken_line_is_never_presented_as_unheard(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, SPOKEN, "Checking the logs.")
        ledger.record(1, "555", REPLY, SPOKEN)
        body = ledger.take(1, "555").split("\n", 1)[1]
        assert "NOT HEARD" not in body and "CUT OFF" not in body
        assert body.count("HEARD in full") == 2
        assert "your previous spoken reply" in body

    def test_deduped_bounded_and_clipped(self):
        ledger = VoiceDeliveryLedger()
        for _ in range(3):
            ledger.record(1, "555", ACK, SPOKEN, "On it.")
        for n in range(voice_delivery.MAX_PENDING + 4):
            ledger.record(1, "555", PROGRESS, DROPPED, f"line {n} " + "x" * 400)
        lines = ledger.take(1, "555").splitlines()[1:]
        assert len(lines) == voice_delivery.MAX_PENDING
        assert not any("On it." in line for line in lines)  # oldest fell off
        assert all(len(line) < voice_delivery.MAX_TEXT_CHARS + 120 for line in lines)
        assert lines[-1].count("line 11") == 1

    def test_other_chats_and_calls_never_see_it(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, DROPPED, "for 555")
        ledger.record(2, "777", PROGRESS, DROPPED, "for 777 on another call")
        assert ledger.take(1, "999") is None  # a rebound call never sees 555's entry...
        assert "for 555" in ledger.take(1, "555")  # ...which stays for 555's own turn
        ledger.clear(2)  # the call ended
        assert ledger.take(2, "777") is None
        assert ledger.take(None, "555") is None and ledger.take(1, None) is None

    def test_unknown_status_or_unbound_call_is_not_kept(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, "maybe", "x")
        ledger.record(1, None, PROGRESS, SPOKEN, "no bound chat")
        assert not ledger.has_pending(1)


# ── the real mixer's measurements (no playback, no numpy) ─────────────────────────────────────

class TestRealMixerMeasures:
    def _mixer(self):
        from plugins.platforms.discord import voice_mixer as vm
        return vm, vm.VoiceMixer()

    def test_stream_stopped_partway_reports_what_played(self):
        from plugins.platforms.discord.voice.streamed_reply import MixerSpeech
        vm, mixer = self._mixer()
        lead = b"\x00" * (vm.BYTES_PER_MS * 200)
        speech = MixerSpeech.open(vm, mixer, lead + b"\x01\x00" * (_BPS // 2), gain=1.0)  # 1s of speech
        speech.append(b"\x01\x00" * (_BPS // 2))  # and a second clip
        speech.close()
        speech._child._buf[: len(lead) + _BPS // 2] = b""  # the lead silence and half a second played
        mixer.stop_speech()  # /stop
        assert speech.done
        cut, heard, total = speech.delivery()
        assert cut and heard == pytest.approx(0.5) and total == pytest.approx(2.0)

    def test_stream_stopped_before_it_was_closed_is_cut_even_when_drained(self):
        from plugins.platforms.discord.voice.streamed_reply import MixerSpeech
        vm, mixer = self._mixer()
        speech = MixerSpeech.open(vm, mixer, b"\x01\x00" * (_BPS // 4), gain=1.0)
        speech._child.clear()  # everything queued so far played; the next clip is still synthesizing
        mixer.stop_speech()
        speech.close()  # the producer's last word arrives after the stop
        assert speech.delivery()[0]

    def test_stream_that_played_out_is_heard_in_full(self):
        from plugins.platforms.discord.voice.streamed_reply import MixerSpeech
        vm, mixer = self._mixer()
        speech = MixerSpeech.open(vm, mixer, b"\x01\x00" * (_BPS // 2), gain=1.0)
        speech.close()
        speech._child.clear()
        mixer.read()  # drained: the mixer lets go of it (no numpy on this path)
        assert speech.done and speech.delivery() == (False, pytest.approx(1.0), pytest.approx(1.0))

    def test_clip_delivery(self):
        vm, mixer = self._mixer()
        clip = mixer.play_speech(b"\x00" * (vm.BYTES_PER_MS * 200) + b"\x01\x00" * (_BPS // 2))
        clip._pos = vm.BYTES_PER_MS * 450
        mixer.stop_speech()
        cut, heard, total = clip.delivery()
        assert cut and heard == pytest.approx(0.25) and total == pytest.approx(1.0, abs=0.02)
        clip._pos = len(clip._pcm)
        assert not clip.delivery()[0]


# ── the adapter records outcomes ──────────────────────────────────────────────────────────────

class _Child:
    """Upstream's ``StreamSpeechChild`` surface, playing in real time once attached; frozen when
    stopped."""

    def __init__(self, name="speech", *, gain=1.0, fade_in_ms=40, hold_gaps=False):
        self.queued, self.ended, self.start, self.stopped_at = 0.0, False, None, None

    def feed(self, pcm):
        if not self.ended:
            self.queued += len(pcm) / _BPS

    def end(self):
        self.ended = True

    def stop(self):
        self.stopped_at = self.stopped_at or time.monotonic()

    def _remaining(self):
        if self.start is None:
            return self.queued
        return max(0.0, self.start + self.queued - (self.stopped_at or time.monotonic()))

    @property
    def drained(self):
        return self.start is not None and self._remaining() == 0

    @property
    def starved(self):
        return not self.ended and self.drained

    @property
    def buffered_bytes(self):
        return int(self._remaining() * _BPS)


class _Clip(_Child):
    """A one-shot clip as ``play_speech`` returns it (``MixerChild.delivery``)."""

    def delivery(self):
        heard = self.queued - self._remaining()
        return self._remaining() > 0, heard, self.queued


class _Mixer:
    def __init__(self):
        self.closed, self.children = False, []

    def _live(self, child):
        return not (self.closed or child.stopped_at is not None or (child.ended and child.drained))

    @property
    def speech_active(self):
        return any(self._live(c) for c in self.children)

    def attach_speech_stream(self, child):
        if not self.closed and child not in self.children:
            child.start = time.monotonic()
            self.children.append(child)

    def speech_attached(self, child):
        return child in self.children and self._live(child)

    def detach_speech_stream(self, child):
        child.end()
        child.stop()

    def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
        clip = _Clip()
        clip.feed(pcm)
        clip.end()
        self.attach_speech_stream(clip)
        return clip

    def stop_speech(self):
        for child in self.children:
            child.stop()

    def cleanup(self):
        self.closed = True


async def _played_for(mixer, seconds):
    """Wait until the newest speech has played ``seconds`` (so a cut is heard, not dropped)."""
    await async_wait_until(lambda: mixer.children and mixer.children[-1].start is not None
                           and time.monotonic() - mixer.children[-1].start > seconds, what="speech playing")


class _Talker:
    def __init__(self, talking=False):
        self.talking = talking

    def someone_speaking(self):
        return self.talking

    def pause(self):
        pass

    def resume(self):
        pass


class _AnyPcm(dict):
    def __init__(self, seconds):
        super().__init__()
        self.seconds = seconds

    def get(self, path, default=None):
        return _pcm(self.seconds)


@pytest.fixture
def decode():
    table = SimpleNamespace(pcm={})
    module = SimpleNamespace(decode_to_pcm=lambda path: table.pcm.get(path), BYTES_PER_MS=192, StreamSpeechChild=_Child)
    with patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=module):
        yield table


def _adapter(gid=111, chat="555"):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0, "ack_enabled": True}
    adapter._voice_timeout_tasks, adapter._voice_receivers = {}, {}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    adapter._playback_timeout_for_audio = lambda path: asyncio.sleep(0, result=30.0)
    adapter.gateway_runner = None
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: adapter_mod._voice_mixer_module())
    vc = MagicMock()
    vc.is_connected.return_value = True
    adapter._voice_clients = {gid: vc}
    adapter._voice_text_channels = {gid: int(chat)}
    adapter._voice_mixers = {gid: _Mixer()}
    return adapter


def _speak(adapter, line, **kw):
    source = SessionSource(platform=Platform.DISCORD, chat_id="555", chat_type="group", user_id=kw.pop("user", "42"))
    return voice_progress.speak_progress_line(adapter, source, 111, line, kw.pop("still_current", lambda: True), **kw)


def _tts_ok(text, output_path):
    open(output_path, "wb").write(b"x")
    return json.dumps({"success": True, "file_path": output_path})


@pytest.fixture
def tts(tmp_path):
    with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok), \
            patch("tools.tts_tool.check_tts_requirements", return_value=True), \
            patch("gateway.platforms.base.build_auto_tts_output_path",
                  side_effect=lambda platform: str(tmp_path / f"line_{time.monotonic_ns()}.mp3")):
        yield


def _body(adapter, speaker="42"):
    notice = adapter.take_voice_delivery_notice(111, "555", speaker)
    assert notice is not None and notice.startswith(NOTICE_HEADER)
    return notice.split("\n", 1)[1]


class TestAdapterRecordsOutcomes:
    @pytest.mark.asyncio
    async def test_spoken_line(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        assert await asyncio.wait_for(_speak(adapter, "Checking the logs."), 5)
        assert _body(adapter) == '- HEARD in full — progress line: "Checking the logs."'

    @pytest.mark.asyncio
    async def test_line_cut_by_an_interrupt_carries_its_text(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(2.0)
        current = [True]
        task = asyncio.ensure_future(_speak(adapter, "Reading the config now.", still_current=lambda: current[0]))
        await _played_for(adapter._voice_mixers[111], 0.3)
        current[0] = False
        assert await asyncio.wait_for(task, 5)
        body = _body(adapter)
        assert body.startswith("- CUT OFF after about 0s of 2s (the turn was interrupted)")
        assert '"Reading the config now."' in body and "HEARD in full" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize("by_a_person", [True, False])
    async def test_only_a_person_talking_over_a_line_is_reported_to_its_caller(self, decode, tts, by_a_person):
        """A line the gateway stopped itself was not answered by anyone."""
        adapter, told, holds, current = _adapter(), [], [], [True]
        speaking = adapter.voice_mic_guard.bot_speaking

        @contextlib.asynccontextmanager
        async def bot_speaking(*args):
            async with speaking(*args) as hold:
                holds.append(hold)
                yield hold

        adapter.voice_mic_guard.bot_speaking = bot_speaking
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "May I?", still_current=lambda: current[0], whole=True,
                                            on_talked_over=lambda: told.append(1)))
        await _played_for(adapter._voice_mixers[111], 0.3)
        if by_a_person:
            holds[0].stopped = True
            holds[0].stop()
        else:
            current[0] = False
        assert not await asyncio.wait_for(task, 5)
        assert told == [1] * by_a_person

    @pytest.mark.asyncio
    async def test_line_cut_when_the_reply_takes_over(self, decode, tts):
        adapter = _adapter()
        adapter.voice_progress_lines.YIELD_SECONDS = 0.1
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "Almost there."))
        await async_wait_until(lambda: adapter.voice_progress_lines.line_playing(111), what="line playing")
        await adapter.voice_progress_lines.yield_to_reply(111)
        assert await asyncio.wait_for(task, 5)
        assert "(your reply started)" in _body(adapter)

    @pytest.mark.asyncio
    async def test_line_stopped_by_stop_speech(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "Still going."))
        await async_wait_until(lambda: adapter.voice_progress_lines.line_playing(111), what="line playing")
        adapter._voice_mixers[111].stop_speech()  # /stop
        assert await asyncio.wait_for(task, 5)
        body = _body(adapter)
        assert "(it was stopped)" in body and '"Still going."' in body

    @pytest.mark.asyncio
    async def test_dropped_lines_carry_their_text(self, decode, tts):
        adapter = _adapter()
        adapter.voice_progress_lines.WAIT_SECONDS = 0.2
        adapter._voice_receivers[111] = _Talker(talking=True)  # never stops: wait deadline
        decode.pcm = _AnyPcm(0.2)
        assert not await asyncio.wait_for(_speak(adapter, "Found it."), 5)
        assert _body(adapter) == ('- NOT HEARD, dropped before it was spoken (other speech or a person '
                                  'talking did not end in time) — progress line: "Found it."')

    @pytest.mark.asyncio
    async def test_queue_full_is_dropped_not_silent(self, decode, tts):
        adapter = _adapter()
        lines = adapter.voice_progress_lines
        held = [lines.reserve(111) for _ in range(lines.MAX_WAITING)]
        assert not await _speak(adapter, "One more thing.")
        assert "(too many lines were already waiting)" in _body(adapter)
        for ticket in held:
            lines.release(ticket)

    @pytest.mark.asyncio
    async def test_stale_line_is_dropped(self, decode, tts):
        adapter = _adapter()
        adapter.voice_progress_lines.MAX_AGE_SECONDS = -1
        decode.pcm = _AnyPcm(0.2)
        assert not await _speak(adapter, "Old news.")
        assert "(it went stale)" in _body(adapter)

    @pytest.mark.asyncio
    async def test_failed_synthesis_is_dropped(self, decode):
        adapter = _adapter()
        with patch("tools.tts_tool.text_to_speech_tool",
                   return_value=json.dumps({"success": False, "error": "quota"})), \
                patch("tools.tts_tool.check_tts_requirements", return_value=True):
            assert not await _speak(adapter, "Looking now.")
        assert "(speech synthesis failed)" in _body(adapter)

    @pytest.mark.asyncio
    async def test_cancelled_line_is_reported(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "Working on it."))
        await _played_for(adapter._voice_mixers[111], 0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _body(adapter).startswith("- CUT OFF after about 0s of 2s (the turn was interrupted)")

    @pytest.mark.asyncio
    async def test_ack_is_recorded_heard(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok):
            assert await asyncio.wait_for(
                adapter.play_ack_in_voice(111, "On it.", event="tool_call", speaker="42"), 5)
        assert _body(adapter) == '- HEARD in full — acknowledgement: "On it."'

    @pytest.mark.asyncio
    async def test_event_ack_with_no_turn_is_not_kept(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.1)
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok):
            assert await asyncio.wait_for(adapter.play_ack_in_voice(111, "Joined.", event="join"), 5)
        assert not voice_delivery.ledger_for(adapter).has_pending(111)

    @pytest.mark.asyncio
    async def test_whole_file_reply_heard_or_cut(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
            assert await asyncio.wait_for(adapter.play_in_voice_channel(111, "reply.mp3"), 5)
        assert _body(adapter) == "- HEARD in full — your previous spoken reply"
        decode.pcm = _AnyPcm(3.0)

        async def reply():
            with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
                return await adapter.play_in_voice_channel(111, "reply.mp3")

        mixer = adapter._voice_mixers[111]
        play = asyncio.ensure_future(reply())
        await _played_for(mixer, 0.3)
        mixer.stop_speech()  # /stop or barge-in
        assert await asyncio.wait_for(play, 5)
        assert _body(adapter).startswith("- CUT OFF after about 0s of 3s (stopped or interrupted)")
        assert adapter.take_voice_delivery_notice(111, "555", "someone-else") is None

    @pytest.mark.asyncio
    async def test_audio_that_answers_nobody_is_not_kept(self, decode):
        """A reply played outside any turn's reply (no speaker) could never be read: not kept, so
        it never crowds out entries someone will read."""
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.1)
        assert await asyncio.wait_for(adapter.play_in_voice_channel(111, "reply.mp3"), 5)
        adapter.record_voice_delivery(111, REPLY, SPOKEN)
        assert not voice_delivery.ledger_for(adapter).has_pending(111)

    @pytest.mark.asyncio
    async def test_streamed_reply_heard(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)

        async def clips():
            yield "a"
            yield "b"

        with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
            result = await asyncio.wait_for(adapter.play_tts_clips("555", clips(), complete=lambda: True), 5)
        assert result.success
        assert _body(adapter) == "- HEARD in full — your previous spoken reply"

    @pytest.mark.asyncio
    async def test_streamed_reply_whose_producer_gave_up_is_not_heard_in_full(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)

        async def clips():
            yield "a"

        with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
            assert (await asyncio.wait_for(adapter.play_tts_clips("555", clips(), complete=lambda: False), 5)).success
        body = _body(adapter)
        assert body.startswith("- CUT OFF (a later part could not be synthesized); the rest was not heard")
        assert "HEARD in full" not in body

    @pytest.mark.asyncio
    async def test_streamed_reply_stopped_while_the_next_clip_synthesizes_is_cut(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.1)
        mixer, never = adapter._voice_mixers[111], asyncio.Event()

        async def clips():
            yield "a"
            await never.wait()  # the next clip is still synthesizing
            yield "b"

        async def reply():
            with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
                return await adapter.play_tts_clips("555", clips(), complete=lambda: False)

        play = asyncio.ensure_future(reply())
        await async_wait_until(lambda: mixer.children and mixer.children[0].drained, what="first clip played")
        mixer.stop_speech()  # /stop while it waits
        assert (await asyncio.wait_for(play, 5)).success
        assert _body(adapter).startswith("- CUT OFF")

    @pytest.mark.asyncio
    async def test_leaving_the_call_clears_pending_outcomes(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        assert await asyncio.wait_for(_speak(adapter, "Checking."), 5)
        adapter._voice_locks, adapter._voice_listen_tasks, adapter._voice_sources = {}, {}, {}
        adapter._client = None
        adapter._voice_clients[111].is_connected.return_value = False
        await adapter.leave_voice_channel(111)
        assert adapter.take_voice_delivery_notice(111, "555", "42") is None


class TestReplySpeaker:
    @pytest.mark.asyncio
    async def test_speak_reply_plays_under_the_turn_persons_name(self):
        """``voice_reply.speak_reply`` names who the reply answers for the adapter's play path."""
        from gateway import voice_reply
        heard_for = []

        async def play_file(event, text, path, first, metadata, record):
            heard_for.append(voice_delivery.current_reply_speaker())
            return False

        adapter = SimpleNamespace(
            _wants_auto_tts=lambda *a: True, _play_tts_file=play_file,
            _synthesize_auto_tts=lambda text, source: asyncio.sleep(0, result=(["/nonexistent.mp3"], None)),
            voice_reply_speaker=lambda source: voice_delivery.reply_speaker(source.user_id),
        )
        event = MessageEvent(text="how are you", message_type=MessageType.VOICE, source=SessionSource(
            platform=Platform.DISCORD, chat_id="555", chat_type="group", user_id="42"))
        extracted = SimpleNamespace(text_content="Hello there.", media_files=[])
        async def not_streamed(*_a):
            assert voice_delivery.current_reply_speaker() == "42"

        with patch.object(voice_reply, "speak_streamed", new=not_streamed):
            await voice_reply.speak_reply(adapter, event, "k", None, "Hello there.", extracted, {}, lambda r: None)
        assert heard_for == ["42"]
        assert voice_delivery.current_reply_speaker() is None


    @pytest.mark.asyncio
    async def test_runner_voice_reply_plays_under_the_turn_persons_name(self):
        """``GatewayRunner._deliver_voice_reply`` (an internal turn's reply played in the call)."""
        from gateway.platforms.event import MessageEvent, MessageType
        from gateway.run import GatewayRunner
        heard_for = []

        async def play(guild_id, path):
            heard_for.append(voice_delivery.current_reply_speaker())
            return True

        adapter = SimpleNamespace(_voice_text_channels={111: 555}, voice_mixer_active=lambda gid: True,
                                  is_in_voice_channel=lambda gid: True, play_in_voice_channel=play,
                                  voice_reply_speaker=lambda source: voice_delivery.reply_speaker(source.user_id))
        runner = object.__new__(GatewayRunner)
        runner.adapters = {Platform.DISCORD: adapter}
        source = SessionSource(platform=Platform.DISCORD, chat_id="555", user_id="42", chat_type="group")
        event = MessageEvent(text="[background result]", message_type=MessageType.TEXT, source=source, internal=True)
        await runner._deliver_voice_reply(event, ["a.ogg", "b.ogg"])
        assert heard_for == ["42", "42"]

    @pytest.mark.asyncio
    async def test_spoken_summary_plays_under_the_turn_persons_name(self, tmp_path, monkeypatch):
        """A spoken summary (``gateway/voice_summary.py``) is that person's reply too."""
        from contextlib import nullcontext
        from unittest.mock import AsyncMock
        from gateway.voice_summary import SummaryTurn, speak_summary
        model = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="stop", message=SimpleNamespace(content="A short summary."))]))
        monkeypatch.setattr("agent.auxiliary_client.async_call_llm", model)
        audio = tmp_path / "summary.mp3"
        audio.write_bytes(b"x")
        heard_for = []

        async def play_tts(**kwargs):
            heard_for.append(voice_delivery.current_reply_speaker())
            return SimpleNamespace(success=True)

        adapter = SimpleNamespace(
            _synthesize_auto_tts=AsyncMock(return_value=([str(audio)], None)), play_tts=play_tts,
            voice_reply_speaker=lambda source: voice_delivery.reply_speaker(source.user_id))
        runner = SimpleNamespace(
            _voice_mode={"chat": "memo"},
            _async_profile_scope_for_source=lambda source: nullcontext(),
            _is_session_run_current=lambda key, generation: True)
        source = SessionSource(platform=Platform.DISCORD, chat_id="555", user_id="42", chat_type="group")
        await speak_summary(runner, adapter, source, SummaryTurn("key", "chat", 3), "The full answer.", {}, None)
        assert heard_for == ["42"]


class TestTextOnly:
    def _progress(self, adapter):
        ctx = SimpleNamespace(_voice_ack_fired=[False], _voice_ack_guild=[111], _voice_progress_spoken=[0],
                              _run_still_current=lambda: True, _voice_ack_loop=None, result_holder=[None],
                              source=SimpleNamespace(user_id="42"))
        progress = SimpleNamespace(
            _ctx=ctx, _runner=SimpleNamespace(_delivery_adapter_for=lambda source: adapter),
            _schedule=lambda coro, msg, loop=None: coro.close(), _agent_interrupted=lambda: False,
        )
        return lambda text: voice_progress.speak_interim_commentary(progress, text)

    def test_long_commentary_and_lines_past_the_cap_are_text_only(self):
        adapter = _adapter()
        call = self._progress(adapter)
        call("This is a long answer. " * 10)
        for n in range(voice_progress.MAX_LINES_PER_TURN + 1):
            call(f"Step {n}.")
        body = _body(adapter)
        assert "NOT HEARD, text only (too long or not speakable as a progress line)" in body
        assert ("NOT HEARD, text only (past the spoken-line limit for this turn) — progress line: "
                f'"Step {voice_progress.MAX_LINES_PER_TURN}."') in body
        assert "HEARD in full" not in body

    def test_lines_off_records_nothing(self):
        adapter = _adapter()
        adapter._voice_fx_cfg["progress_lines_enabled"] = False
        self._progress(adapter)("This is a long answer. " * 10)
        assert not voice_delivery.ledger_for(adapter).has_pending(111)


# ── the model sees it once, apart from the conversation text ──────────────────────────────────

class TestModelDelivery:
    def _agent(self, ledger, chat="555"):
        return SimpleNamespace(turn_notice_callback=lambda: ledger.take(111, chat), _interrupt_requested=False)

    def test_mid_turn_notice_rides_the_newest_tool_result_once(self):
        from agent.turn_notice import maybe_inject_turn_notice
        ledger = VoiceDeliveryLedger()
        ledger.record(111, "555", PROGRESS, DROPPED, "Found the bug.", reason="it went stale")
        agent = self._agent(ledger)
        history = [{"role": "user", "content": "fix it"},
                   {"role": "assistant", "content": "Found the bug.", "tool_calls": [{"id": "1"}]},
                   {"role": "tool", "tool_call_id": "1", "content": "ok"}]
        assert maybe_inject_turn_notice(agent, history)
        tool = history[-1]["content"]
        assert tool.startswith("ok\n\n" + NOTICE_HEADER) and '"Found the bug."' in tool
        assert history[1]["content"] == "Found the bug."  # the conversation text is untouched
        assert not maybe_inject_turn_notice(agent, history)  # once
        assert history[-1]["content"] == tool

    def test_rides_the_tool_result_before_it_is_persisted(self):
        """Gateway turns persist each tool result as it lands: the notice is added just before."""
        from agent.context_compressor import _DB_PERSISTED_MARKER
        from agent.tool_executor import _flush_session_db_after_tool_progress
        ledger = VoiceDeliveryLedger()
        ledger.record(111, "555", PROGRESS, CUT, "Reading it.", heard_seconds=1, total_seconds=2, reason="x")
        flushed = []

        def flush(messages):
            flushed.append(messages[-1]["content"])
            messages[-1][_DB_PERSISTED_MARKER] = True
            return True

        agent = SimpleNamespace(turn_notice_callback=lambda: ledger.take(111, "555"), _interrupt_requested=False,
                                _flush_messages_to_session_db=flush)
        history = [{"role": "tool", "tool_call_id": "1", "content": "ok"}]
        assert _flush_session_db_after_tool_progress(agent, history, stage="test")
        assert flushed[0].startswith("ok\n\n" + NOTICE_HEADER) and '"Reading it."' in flushed[0]
        history.append({"role": "tool", "tool_call_id": "2", "content": "next"})
        _flush_session_db_after_tool_progress(agent, history, stage="test")
        assert flushed[1] == "next"  # once

    def test_no_open_slot_keeps_it_pending(self):
        from agent.context_compressor import _DB_PERSISTED_MARKER
        from agent.turn_notice import maybe_inject_turn_notice
        ledger = VoiceDeliveryLedger()
        ledger.record(111, "555", REPLY, CUT, heard_seconds=2, total_seconds=9)
        agent = self._agent(ledger)
        assert not maybe_inject_turn_notice(agent, [{"role": "user", "content": "hi"}])
        assert not maybe_inject_turn_notice(agent, [{"role": "tool", "content": "x", _DB_PERSISTED_MARKER: True}])
        agent._interrupt_requested = True
        assert not maybe_inject_turn_notice(agent, [{"role": "tool", "content": "x"}])
        assert ledger.has_pending(111)
        agent._interrupt_requested = False
        history = [{"role": "tool", "content": [{"type": "text", "text": "x"}]}]
        assert maybe_inject_turn_notice(agent, history)
        assert history[-1]["content"][-1]["text"].startswith(NOTICE_HEADER)

    def test_a_failing_notice_source_never_fails_the_turn(self):
        from agent.turn_notice import maybe_inject_turn_notice

        def broken():
            raise RuntimeError("adapter gone")

        agent = SimpleNamespace(turn_notice_callback=broken, _interrupt_requested=False)
        history = [{"role": "tool", "content": "x"}]
        assert not maybe_inject_turn_notice(agent, history)
        assert history[-1]["content"] == "x"

    def test_turn_reader_is_bound_to_its_call_chat_and_person(self):
        from gateway.voice_progress import voice_delivery_reader
        adapter = _adapter()
        adapter.record_voice_delivery(111, REPLY, CUT, speaker="42", heard_seconds=3, total_seconds=20)
        runner = SimpleNamespace(_delivery_adapter_for=lambda source: adapter)
        ctx = SimpleNamespace(_voice_ack_guild=[None], source=SimpleNamespace(chat_id="555", user_id="42"))
        assert voice_delivery_reader(ctx, runner) is None  # not a call-bound turn
        other = SimpleNamespace(_voice_ack_guild=[111], source=SimpleNamespace(chat_id="555", user_id="7"))
        assert voice_delivery_reader(other, runner)() is None  # another person's session in the call
        consult = SimpleNamespace(_voice_ack_guild=[111], voice_consult_turn=True,
                                  source=SimpleNamespace(chat_id="555", user_id="42"))
        assert voice_delivery_reader(consult, runner) is None  # Grok Voice hand-off: the voice model answers
        ctx = SimpleNamespace(_voice_ack_guild=[111], source=SimpleNamespace(chat_id="555", user_id="42"))
        read = voice_delivery_reader(ctx, runner)
        notice = read()
        assert "CUT OFF after about 3s of 20s" in notice and "your previous spoken reply" in notice
        assert read() is None

    def _notes(self, adapter, guild, agent):
        from gateway.voice_progress import turn_sidecar_notes
        runner = SimpleNamespace(_delivery_adapter_for=lambda source: adapter,
                                 _consume_pending_turn_sidecar_notes=lambda key: ["[other note]"])
        ctx = SimpleNamespace(_voice_ack_guild=[guild], source=SimpleNamespace(chat_id="555", user_id="42"),
                              session_key="discord:555")
        return turn_sidecar_notes(ctx, runner, agent)

    def test_turn_start_puts_pending_outcomes_on_the_user_message_sidecar_once(self):
        from gateway.session_surface import arm_surface_turn
        adapter = _adapter()
        adapter.record_voice_delivery(111, REPLY, SPOKEN, speaker="42")
        agent = SimpleNamespace(turn_notice_callback=None)
        notes = self._notes(adapter, 111, agent)
        assert notes[0] == "[other note]" and notes[1].startswith(NOTICE_HEADER)
        arm_surface_turn(agent, notes)
        assert NOTICE_HEADER in agent._gateway_turn_context_notes
        assert callable(agent.turn_notice_callback) and agent.turn_notice_callback() is None  # once
        # A reused agent in a turn outside the call loses the reader.
        assert self._notes(adapter, None, agent) == ["[other note]"]
        assert agent.turn_notice_callback is None
