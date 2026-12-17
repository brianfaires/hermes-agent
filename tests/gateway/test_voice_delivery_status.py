"""The model learns what the person in a Discord call actually heard (plugins/platforms/discord/voice_delivery.py).

Each voice-bound item (progress line, acknowledgement, streamed or whole-file reply) settles as
heard in full, cut off, dropped before it was spoken, or text only. The outcome reaches the model
once, on its next request in that call's chat: mid-turn on the newest tool result, otherwise on the
next turn's user-message sidecar notes. It is a labeled block apart from the conversation text,
bounded, deduped, scoped to the call's bound chat and cleared when the call ends.
"""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway import voice_progress
from gateway.config import Platform, PlatformConfig
from gateway.session import SessionSource
from plugins.platforms.discord import voice_delivery
from plugins.platforms.discord.voice_delivery import (
    ACK, CUT, DROPPED, NOTICE_HEADER, PROGRESS, REPLY, SPOKEN, TEXT_ONLY, VoiceDeliveryLedger,
)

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
        assert "for alice" in alice and "previous reply" not in alice
        assert ledger.take(1, "555", "alice") is None
        assert "previous reply" in ledger.take(1, "555", "bob")

    def test_each_status_reaches_the_reader_exactly_once_and_is_labeled(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, SPOKEN, "Checking the logs.")
        ledger.record(1, "555", PROGRESS, CUT, "Now reading config.", heard_seconds=1.2, total_seconds=3.0,
                      reason="someone started talking")
        ledger.record(1, "555", PROGRESS, DROPPED, "Found the bug.", reason="it went stale")
        ledger.record(1, "555", PROGRESS, TEXT_ONLY, "A long aside.", reason="too long")
        notice = ledger.take(1, "555")
        assert notice.startswith(NOTICE_HEADER)
        lines = notice.splitlines()[1:]
        assert lines == [
            '- HEARD in full \u2014 progress line: "Checking the logs."',
            '- CUT OFF after about 1s of 3s (someone started talking); the rest was not heard'
            ' \u2014 progress line: "Now reading config."',
            '- NOT HEARD, dropped before it was spoken (it went stale) \u2014 progress line: "Found the bug."',
            '- NOT HEARD, text only (too long) \u2014 progress line: "A long aside."',
        ]
        assert ledger.take(1, "555") is None  # exactly once

    def test_a_spoken_line_is_never_presented_as_unheard(self):
        ledger = VoiceDeliveryLedger()
        ledger.record(1, "555", PROGRESS, SPOKEN, "Checking the logs.")
        ledger.record(1, "555", REPLY, SPOKEN)
        body = ledger.take(1, "555").split("\n", 1)[1]
        assert "NOT HEARD" not in body and "CUT OFF" not in body
        assert body.count("HEARD in full") == 2
        assert "your previous reply" in body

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


# ── the adapter records outcomes ──────────────────────────────────────────────────────────────

class _Stream:
    """A mixer speech stream that plays in real time; ``cut`` like the real one."""

    def __init__(self, mixer, pcm):
        self.mixer, self.closed, self.aborted = mixer, False, False
        self.total = len(pcm) / _BPS
        self.end = time.monotonic() + self.total

    def append(self, pcm):
        return False

    def close(self):
        self.closed = True

    def abort(self):
        self.aborted = True

    @property
    def done(self):
        return self.aborted or self.mixer.closed or (self.closed and time.monotonic() >= self.end)

    @property
    def cut(self):
        return self.aborted

    @property
    def starved(self):
        return False

    def remaining_seconds(self):
        return max(0.0, self.end - time.monotonic())

    def queued_seconds(self):
        return self.total


class _Clip(_Stream):
    """A one-shot clip as ``play_speech`` returns it (``MixerChild``): stopped / heard / total."""

    @property
    def stopped(self):
        return self.aborted

    def heard_seconds(self):
        return self.total - self.remaining_seconds()

    def total_seconds(self):
        return self.total


class _Mixer:
    def __init__(self):
        self.closed, self.streams = False, []

    @property
    def speech_active(self):
        return any(not s.done for s in self.streams)

    def open_speech_stream(self, pcm, *, gain=None, fade_in_ms=40):
        stream = _Stream(self, pcm)
        self.streams.append(stream)
        return stream

    def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
        clip = _Clip(self, pcm)
        clip.close()
        self.streams.append(clip)
        return clip


class _Talker:
    def __init__(self, talking=False):
        self.talking = talking

    def someone_speaking(self):
        return self.talking


@pytest.fixture
def decode():
    table = SimpleNamespace(pcm={})
    module = SimpleNamespace(decode_to_pcm=lambda path: table.pcm.get(path), BYTES_PER_MS=192)
    with patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=module):
        yield table


def _adapter(gid=111, chat="555"):
    from plugins.platforms.discord.adapter import DiscordAdapter
    adapter = object.__new__(DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0, "ack_enabled": True}
    adapter._voice_timeout_tasks, adapter._voice_receivers = {}, {}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    adapter.gateway_runner = None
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
def tts():
    with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok), \
            patch("tools.tts_tool.check_tts_requirements", return_value=True):
        yield


class _AnyPcm(dict):
    def __init__(self, seconds):
        super().__init__()
        self.seconds = seconds

    def get(self, path, default=None):
        return _pcm(self.seconds)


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
        assert _body(adapter) == '- HEARD in full \u2014 progress line: "Checking the logs."'

    @pytest.mark.asyncio
    async def test_line_cut_by_barge_in_carries_its_text(self, decode, tts):
        adapter = _adapter()
        adapter._voice_receivers[111] = talker = _Talker()
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "Reading the config now."))
        await asyncio.sleep(0.3)
        talker.talking = True
        assert await asyncio.wait_for(task, 5)
        body = _body(adapter)
        assert body.startswith("- CUT OFF after about 0s of 2s (someone started talking)")
        assert '"Reading the config now."' in body and "HEARD in full" not in body

    @pytest.mark.asyncio
    async def test_line_cut_when_the_reply_takes_over(self, decode, tts):
        adapter = _adapter()
        adapter.VOICE_PROGRESS_YIELD_SECONDS = 0.1
        decode.pcm = _AnyPcm(2.0)
        task = asyncio.ensure_future(_speak(adapter, "Almost there."))
        await asyncio.sleep(0.3)
        await adapter._yield_voice_progress(111)
        assert await asyncio.wait_for(task, 5)
        assert "(your reply started)" in _body(adapter)

    @pytest.mark.asyncio
    async def test_dropped_lines_carry_their_text(self, decode, tts):
        adapter = _adapter()
        adapter.VOICE_PROGRESS_WAIT_SECONDS = 0.2
        adapter._voice_receivers[111] = _Talker(talking=True)  # never stops: wait deadline
        decode.pcm = _AnyPcm(0.2)
        assert not await asyncio.wait_for(_speak(adapter, "Found it."), 5)
        assert _body(adapter) == ('- NOT HEARD, dropped before it was spoken (other speech or a person '
                                  'talking did not end in time) \u2014 progress line: "Found it."')

    @pytest.mark.asyncio
    async def test_queue_full_is_dropped_not_silent(self, decode, tts):
        adapter = _adapter()
        held = [adapter.reserve_voice_progress(111) for _ in range(adapter.VOICE_PROGRESS_MAX_WAITING)]
        assert not await _speak(adapter, "One more thing.")
        assert "(too many lines were already waiting)" in _body(adapter)
        for ticket in held:
            adapter.release_voice_progress(ticket)

    @pytest.mark.asyncio
    async def test_stale_line_is_dropped(self, decode, tts):
        adapter = _adapter()
        adapter.VOICE_PROGRESS_MAX_AGE_SECONDS = -1
        decode.pcm = _AnyPcm(0.2)
        assert not await _speak(adapter, "Old news.")
        assert "(it went stale)" in _body(adapter)

    @pytest.mark.asyncio
    async def test_ack_is_recorded_heard(self, decode, tmp_path):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok):
            assert await adapter.play_ack_in_voice(111, "On it.", event="tool_call", speaker="42")
        assert adapter.take_voice_delivery_notice(111, "555", "42") is None  # still playing
        await asyncio.sleep(0.5)
        assert _body(adapter) == '- HEARD in full \u2014 acknowledgement: "On it."'

    @pytest.mark.asyncio
    async def test_event_ack_with_no_turn_is_not_kept(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.1)
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_tts_ok):
            assert await adapter.play_ack_in_voice(111, "Joined.", event="join")
        await asyncio.sleep(0.3)
        assert not adapter._voice_delivery_ledger().has_pending(111)

    @pytest.mark.asyncio
    async def test_whole_file_reply_heard_or_cut(self, decode):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        adapter._playback_timeout_for_audio = lambda path: asyncio.sleep(0, result=30.0)
        with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
            assert await asyncio.wait_for(adapter.play_in_voice_channel(111, "reply.mp3"), 5)
        assert _body(adapter) == "- HEARD in full \u2014 your previous reply (the last assistant message)"
        decode.pcm = _AnyPcm(3.0)

        async def reply():
            with adapter.voice_reply_speaker(SimpleNamespace(user_id="42")):
                return await adapter.play_in_voice_channel(111, "reply.mp3")

        play = asyncio.ensure_future(reply())
        await asyncio.sleep(0.3)
        adapter._voice_mixers[111].streams[-1].abort()  # /stop or barge-in
        assert await asyncio.wait_for(play, 5)
        assert _body(adapter).startswith("- CUT OFF after about 0s of 3s (stopped or interrupted)")
        assert adapter.take_voice_delivery_notice(111, "555", "someone-else") is None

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
        assert "HEARD in full \u2014 your previous reply" in _body(adapter)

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
    async def test_leaving_the_call_clears_pending_outcomes(self, decode, tts):
        adapter = _adapter()
        decode.pcm = _AnyPcm(0.2)
        assert await asyncio.wait_for(_speak(adapter, "Checking."), 5)
        adapter._voice_delivery.clear(111)  # what leave_voice_channel does
        assert adapter.take_voice_delivery_notice(111, "555") is None


class TestTextOnly:
    def _progress(self, adapter):
        from gateway.run_turn_progress import GatewayTurnProgressMixin
        adapter.voice_progress_enabled = lambda gid: True
        adapter.prepare_tts_text = lambda t: t
        ctx = SimpleNamespace(_voice_ack_fired=[False], _voice_ack_guild=[111], _voice_progress_spoken=[0],
                              _run_still_current=lambda: True, _voice_ack_loop=None,
                              source=SimpleNamespace(user_id="42"))
        progress = SimpleNamespace(
            _ctx=ctx, _runner=SimpleNamespace(_delivery_adapter_for=lambda source: adapter),
            _schedule=lambda coro, msg, loop=None: coro.close(), _agent_interrupted=lambda: False,
        )
        return lambda text: GatewayTurnProgressMixin.voice_progress_callback(progress, text)

    def test_long_commentary_and_lines_past_the_cap_are_text_only(self):
        adapter = _adapter()
        call = self._progress(adapter)
        call("This is a long answer. " * 10)
        for n in range(voice_progress.MAX_LINES_PER_TURN + 1):
            call(f"Step {n}.")
        body = _body(adapter)
        assert "NOT HEARD, text only (too long or not speakable as a progress line)" in body
        assert f'NOT HEARD, text only (past the spoken-line limit for this turn) \u2014 progress line: "Step {voice_progress.MAX_LINES_PER_TURN}."' in body
        assert "HEARD in full" not in body


# ── the model sees it once, apart from the conversation text ──────────────────────────────────

class TestModelDelivery:
    def _agent(self, ledger, chat="555"):
        return SimpleNamespace(turn_notice_callback=lambda: ledger.take(111, chat), _interrupt_requested=False)

    def test_mid_turn_notice_rides_the_newest_tool_result_once(self):
        from agent.turn_iteration_prep import _maybe_inject_turn_notice
        ledger = VoiceDeliveryLedger()
        ledger.record(111, "555", PROGRESS, DROPPED, "Found the bug.", reason="it went stale")
        agent = self._agent(ledger)
        history = [{"role": "user", "content": "fix it"},
                   {"role": "assistant", "content": "Found the bug.", "tool_calls": [{"id": "1"}]},
                   {"role": "tool", "tool_call_id": "1", "content": "ok"}]
        assert _maybe_inject_turn_notice(agent, history)
        tool = history[-1]["content"]
        assert tool.startswith("ok\n\n" + NOTICE_HEADER) and '"Found the bug."' in tool
        assert history[1]["content"] == "Found the bug."  # the conversation text is untouched
        assert not _maybe_inject_turn_notice(agent, history)  # once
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
        from agent.turn_iteration_prep import _maybe_inject_turn_notice
        ledger = VoiceDeliveryLedger()
        ledger.record(111, "555", REPLY, CUT, heard_seconds=2, total_seconds=9)
        agent = self._agent(ledger)
        assert not _maybe_inject_turn_notice(agent, [{"role": "user", "content": "hi"}])
        assert not _maybe_inject_turn_notice(agent, [{"role": "tool", "content": "x", _DB_PERSISTED_MARKER: True}])
        agent._interrupt_requested = True
        assert not _maybe_inject_turn_notice(agent, [{"role": "tool", "content": "x"}])
        assert ledger.has_pending(111)
        agent._interrupt_requested = False
        history = [{"role": "tool", "content": [{"type": "text", "text": "x"}]}]
        assert _maybe_inject_turn_notice(agent, history)
        assert history[-1]["content"][-1]["text"].startswith(NOTICE_HEADER)

    def test_turn_reader_is_bound_to_its_call_and_chat(self):
        from gateway.run_turn_runner import voice_delivery_reader
        adapter = _adapter()
        adapter.record_voice_delivery(111, REPLY, CUT, speaker="42", heard_seconds=3, total_seconds=20)
        runner = SimpleNamespace(_delivery_adapter_for=lambda source: adapter)
        ctx = SimpleNamespace(_voice_ack_guild=[None], source=SimpleNamespace(chat_id="555", user_id="42"))
        assert voice_delivery_reader(ctx, runner) is None  # not a call-bound turn
        other = SimpleNamespace(_voice_ack_guild=[111], source=SimpleNamespace(chat_id="555", user_id="7"))
        assert voice_delivery_reader(other, runner)() is None  # another person's session in the call
        ctx = SimpleNamespace(_voice_ack_guild=[111], source=SimpleNamespace(chat_id="555", user_id="42"))
        read = voice_delivery_reader(ctx, runner)
        notice = read()
        assert "CUT OFF after about 3s of 20s" in notice and "your previous reply" in notice
        assert read() is None

    def _notes(self, adapter, guild, agent):
        from gateway.run_turn_runner import turn_sidecar_notes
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
