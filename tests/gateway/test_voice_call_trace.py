"""A voice call's trace (gateway/call_policy/trace.py, wired by gateway/call_policy/trace_wiring.py and
the Discord plugin's voice/call_trace.py): one INFO line per spoken turn with its marks in pipeline
order, and one line when the call ends with the model spend since join (session cost at leave minus
cost at join).

The receiver is the real one (its silence check stamps the utterance end, its stop ends the call);
the mixer's onset hook is called as the mixer's sender thread calls it (frame math needs numpy, which
the CI test environment does not install).
"""

import contextlib
import logging
import time
from types import SimpleNamespace

import pytest

from agent.stream_diag import TURN_TRACE, TurnTrace
from gateway.call_policy import TURN_MARKS, mark_call, note_turn_start, start_call_trace
from plugins.platforms.discord.voice import delivery as voice_delivery
from plugins.platforms.discord.voice.call_trace import DiscordCallTraceMixin
from plugins.platforms.discord.voice.receiver import VoiceReceiver
from tests.waiting import async_wait_until

GUILD, CHAT, USER, SSRC = 111, 222, 42, 7
_BPS = VoiceReceiver.SAMPLE_RATE * VoiceReceiver.CHANNELS * 2


class _Adapter(DiscordCallTraceMixin):
    def __init__(self):
        self.receiver = VoiceReceiver(SimpleNamespace(_connection=SimpleNamespace(
            remove_socket_listener=lambda _cb: None)))
        self.mixer = SimpleNamespace(on_speech_heard=None)
        self._voice_receivers = {GUILD: self.receiver}
        self._voice_mixers = {GUILD: self.mixer}
        self._voice_text_channels = {GUILD: CHAT}


class _Runner:
    """What the trace wiring reads off the gateway runner: the call session's cost, never creating one."""

    def __init__(self, adapter, cost):
        self.adapter, self.cost, self.cost_reads = adapter, cost, 0

        async def peek_session_id(_key):
            return "sess-1"

        async def get(session_id):
            self.cost_reads += 1
            return SimpleNamespace(estimated_cost_usd=self.cost) if session_id == "sess-1" else None

        self.async_session_store = SimpleNamespace(peek_session_id=peek_session_id)
        self.persistence = SimpleNamespace(aio=SimpleNamespace(sessions=SimpleNamespace(get=get)))

    @contextlib.asynccontextmanager
    async def _async_profile_scope_for_source(self, _source):
        yield

    def _session_key_for_source(self, _source):
        return "agent:main:discord:group:222"

    def _delivery_adapter_for(self, _source):
        return self.adapter


def _speak(receiver, seconds=1.0):
    """An utterance that went quiet long enough ago for the silence check to end it."""
    with receiver._lock:
        receiver._ssrc_to_user[SSRC] = USER
        receiver._buffers[SSRC].extend(b"\x01\x00" * (int(_BPS * seconds) // 2))
        receiver._last_packet_time[SSRC] = time.monotonic() - 2 * VoiceReceiver.SILENCE_THRESHOLD
    assert [user for user, _pcm in receiver.check_silence()] == [USER]


def _lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.name == "gateway.call_trace" and r.getMessage().startswith(prefix)]


@pytest.mark.asyncio
async def test_a_spoken_turn_logs_one_line_with_its_marks_in_order(caplog):
    caplog.set_level(logging.INFO, logger="gateway.call_trace")
    adapter = _Adapter()
    runner = _Runner(adapter, cost=0.0)
    assert start_call_trace(runner, adapter, GUILD, SimpleNamespace(chat_id=str(CHAT))) is not None

    _speak(adapter.receiver)
    mark_call(adapter, GUILD, "stt_done")
    mark_call(adapter, GUILD, "admitted")
    hops = TurnTrace(session_id="sess-1")
    token = TURN_TRACE.set(hops)
    try:
        ctx = SimpleNamespace(_voice_ack_guild=[GUILD], source=SimpleNamespace(chat_id=str(CHAT)))
        note_turn_start(ctx, runner)
    finally:
        TURN_TRACE.reset(token)
    hops.mark("first_delta")  # the model's first output, stamped by the agent mid-turn
    adapter.mixer.on_speech_heard()  # the mixer: speech turned audible
    voice_delivery.record_spoken(adapter, GUILD, voice_delivery.REPLY, "", False, 2.5, 2.5,
                                 reason="", speaker=str(USER))
    voice_delivery.record_spoken(adapter, GUILD, voice_delivery.REPLY, "", False, 2.5, 2.5,
                                 reason="", speaker=str(USER))  # a second report is not a second turn

    lines = _lines(caplog, "Voice call turn:")
    assert len(lines) == 1, lines
    marks = lines[0].split(f"guild={GUILD} ", 1)[1].split(" (ms since speech end)")[0]
    found = [pair.split("=") for pair in marks.split()]
    assert [name for name, _ in found] == list(TURN_MARKS)
    values = [int(v) for _, v in found]  # every mark reached: no "-"
    assert values[0] == 0 and values == sorted(values)
    assert "reply_heard_s=2.5" in lines[0]


@pytest.mark.asyncio
async def test_the_call_line_reports_the_model_cost_spent_during_the_call(caplog):
    caplog.set_level(logging.INFO, logger="gateway.call_trace")
    adapter = _Adapter()
    runner = _Runner(adapter, cost=1.25)
    trace = start_call_trace(runner, adapter, GUILD, SimpleNamespace(chat_id=str(CHAT)))
    assert trace is not None
    # A rejoin of the live call keeps its trace.
    assert start_call_trace(runner, adapter, GUILD, SimpleNamespace(chat_id=str(CHAT))) is None
    assert adapter.voice_call_trace(GUILD) is trace
    await async_wait_until(lambda: runner.cost_reads == 1)  # the cost at join

    runner.cost = 1.75  # the call's turns spent $0.50
    adapter.receiver.stop()  # leaving the call stops the receiver

    await async_wait_until(lambda: _lines(caplog, "Voice call ended:"))
    (line,) = _lines(caplog, "Voice call ended:")
    assert "model_cost_usd=0.5000" in line

