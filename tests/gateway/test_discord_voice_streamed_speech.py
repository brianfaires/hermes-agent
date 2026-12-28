"""Speaking a reply in a Discord call while the model is still writing it (``voice/streaming_sink.py``).

A scripted model drives the turn's real delta and commentary callbacks (``TurnRunner``) into the
real streaming-TTS consumer, whose provider is a fake that turns each sentence into 24 kHz PCM of
one sample value, so the audio the fake mixer was fed shows which sentences the call heard and how
often. The call is ``discord_voice_call_fakes``: a timed fake mixer and the real receiver.
"""

import asyncio
import time
from array import array
from collections import Counter
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.platforms.base import AudioFormat
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from plugins.platforms.discord.voice.delivery import ledger_for
from tests.gateway.discord_voice_call_fakes import CHAT, GID, MODULE, SPEAKER, Child, call, talk
from tests.waiting import async_wait_until

SESSION, GENERATION = "agent:main:discord:group:555", 7
COMMENTARY = "Let me check the overnight logs first."
ANSWER = ["The logs look clean this morning. ", "Nothing failed ", "overnight at all."]
LATER = "One more thing to mention here."
SENTENCES = [COMMENTARY, "The logs look clean this morning.", "Nothing failed overnight at all.", LATER]
SAMPLES_48K_STEREO = 4  # output samples per 24 kHz input sample


class HeardChild(Child):
    """The fake mixer stream, keeping the PCM it was fed."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fed = bytearray()

    def feed(self, pcm):
        if not self.ended:
            self.fed.extend(pcm)
        super().feed(pcm)


class SentenceVoice:
    """A streaming TTS provider: each sentence becomes ``seconds`` of 24 kHz mono at one sample
    value (its place in ``SENTENCES``), delivered in odd-sized chunks, each sentence after
    ``synth_seconds`` of synthesis."""

    sample_rate, channels, sample_width = 24000, 1, 2

    def __init__(self, seconds, synth_seconds=0.0):
        self.seconds, self.synth_seconds, self.synthesized = seconds, synth_seconds, []

    def value(self, sentence):
        return 100 * (SENTENCES.index(sentence) + 1)

    def stream(self, text):
        self.synthesized.append(text)
        if self.synth_seconds:
            time.sleep(self.synth_seconds)  # health: allow HX013 -- a provider slower than playback is what is simulated
        pcm = array("h", [self.value(text)] * int(24000 * self.seconds)).tobytes()
        for start in range(0, len(pcm), 3001):
            yield pcm[start:start + 3001]


def times_heard(mixer, voice):
    """How many times each sentence's audio reached the mixer."""
    counts = Counter()
    for child in mixer.children:
        counts.update(array("h", bytes(child.fed)))
    per_sentence = int(24000 * voice.seconds) * SAMPLES_48K_STEREO
    return {s: round(counts[voice.value(s)] / per_sentence) for s in SENTENCES if counts[voice.value(s)]}


def scripted_turn(monkeypatch, adapter, seconds, synth_seconds=0.0):
    """A voice turn bound to the call: the runner starts its streaming TTS as a turn does, and the
    turn's real callbacks are what the model writes through."""
    from gateway import voice_progress
    from gateway import stream_consumer as stream_consumer_mod
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner

    voice = SentenceVoice(seconds, synth_seconds)
    monkeypatch.setattr("speech.synthesis.streaming.resolve_streaming_provider", lambda cfg, preferred=None: voice)
    monkeypatch.setattr("tools.tts_tool._load_tts_config", dict)
    lines = []  # progress lines a turn would speak on top of the stream
    monkeypatch.setattr(voice_progress, "schedule_progress_line", lambda turn, text: lines.append(text))

    class TextStream:
        def __init__(self, **kwargs):
            self.stream_deltas_enabled = False

        def on_commentary(self, text):
            pass

        def on_segment_break(self):
            pass

    monkeypatch.setattr(stream_consumer_mod, "GatewayStreamConsumer", TextStream)
    monkeypatch.setattr("gateway.run_turn_runner.stream_held", lambda: False)
    monkeypatch.setattr("gateway.run_turn_runner._finite_viewer_turn", lambda: False)

    adapter._auto_tts_enabled_chats, adapter._auto_tts_disabled_chats = {str(CHAT)}, set()
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), chat_type="group", user_id=SPEAKER)
    runner = object.__new__(GatewayRunner)
    runner._delivery_adapter_for = lambda _source: adapter
    runner._gateway_loop = asyncio.get_running_loop()
    holder = [None]
    runner._run_agent_start_streaming_tts(source, MessageType.VOICE, None, holder)
    assert holder[0] is not None

    ctx = SimpleNamespace(
        mute_notification_reply=False, streaming_tts_consumer_holder=holder, stream_consumer_holder=[None],
        user_config={}, interim_assistant_messages_enabled=True, scheduled_heartbeat=False,
        resolve_display_setting=lambda *_a, **_kw: None, source=source, _status_thread_metadata=None,
        progress_queue=None, event_message_id=None, _run_still_current=lambda: True,
        _voice_ack_guild=[GID], _voice_ack_fired=[False], _voice_progress_spoken=[0], result_holder=[None],
        voice_consult_turn=False, session_key=SESSION, run_generation=GENERATION)
    turn = object.__new__(TurnRunner)
    turn._runner = SimpleNamespace(
        config=SimpleNamespace(streaming=SimpleNamespace(enabled_for=lambda plat: False)),
        _delivery_adapter_for=lambda _source: adapter,
        _build_stream_consumer_config=lambda *_a, **_kw: (object(), None))
    turn._ctx, turn._approval_owner = ctx, None
    turn._agent_interrupted = lambda: False
    _consumer, delta_cb, interim_cb, _want = turn._setup_stream_consumer("discord")

    async def finish_turn():
        await GatewayRunner._run_agent_finalize_streaming_tts(runner, ctx, adapter)

    event = MessageEvent(source=source, text="how are the logs", message_type=MessageType.VOICE, message_id="m1")

    def reply_spoken_again(text):
        return adapter._wants_auto_tts(event, SESSION, GENERATION, text, [])

    return SimpleNamespace(voice=voice, delta=delta_cb, interim=interim_cb, finish=finish_turn, ctx=ctx,
                           lines=lines, reply_spoken_again=reply_spoken_again)


def _heard_call(**kwargs):
    adapter, receiver, mixer = call(**kwargs)
    adapter._mixer_module = lambda: SimpleNamespace(**{**vars(MODULE), "StreamSpeechChild": HeardChild})
    return adapter, receiver, mixer


@pytest.mark.asyncio
async def test_the_reply_starts_playing_before_the_model_finishes_and_is_not_spoken_again(monkeypatch):
    adapter, _receiver, mixer = _heard_call()
    turn = scripted_turn(monkeypatch, adapter, seconds=0.2)
    turn.delta(ANSWER[0])
    turn.delta(ANSWER[1])
    await async_wait_until(lambda: mixer.children and mixer.children[0].fed, what="first audio in the mixer")
    turn.delta(ANSWER[2])  # the model's last token arrives only now
    final = "".join(ANSWER)
    assert turn.reply_spoken_again(final)  # until the stream is done, the whole-reply path would speak it
    await turn.finish()
    assert not turn.reply_spoken_again(final)
    await async_wait_until(lambda: not mixer.speech_active, what="reply played out")
    assert times_heard(mixer, turn.voice) == {SENTENCES[1]: 1, SENTENCES[2]: 1}
    await async_wait_until(lambda: ledger_for(adapter).has_pending(GID), what="what the call heard is recorded")
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)


@pytest.mark.asyncio
async def test_a_reply_synthesized_slower_than_it_plays_is_spoken_to_its_end(monkeypatch):
    """The live 2026-12-21 cut: the model had finished writing, synthesis was still going when the
    turn's wait on the stream ran out, and the rest of the reply was dropped mid-reply. Here each
    sentence takes 4 s to synthesize and 1 s to play, so playback drains between sentences and
    the last one arrives about 12 s after the model finished."""
    adapter, _receiver, mixer = _heard_call()
    turn = scripted_turn(monkeypatch, adapter, seconds=1.0, synth_seconds=4.0)
    for token in ANSWER[:2]:
        turn.delta(token)
    turn.delta(ANSWER[2] + " " + LATER)
    await turn.finish()
    await async_wait_until(lambda: not mixer.speech_active, timeout=10.0, what="reply played out")
    assert times_heard(mixer, turn.voice) == {SENTENCES[1]: 1, SENTENCES[2]: 1, SENTENCES[3]: 1}
    assert len(mixer.children) == 1  # one utterance, held open across the gaps: never two layered
    await async_wait_until(lambda: ledger_for(adapter).has_pending(GID), what="what the call heard is recorded")
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)


@pytest.mark.asyncio
async def test_commentary_a_tool_call_and_the_answer_are_each_spoken_once(monkeypatch):
    adapter, _receiver, mixer = _heard_call()
    turn = scripted_turn(monkeypatch, adapter, seconds=0.2)
    for word in COMMENTARY.split(" "):
        turn.delta(word + " ")
    turn.interim(COMMENTARY, already_streamed=True)  # the agent's commentary callback, then the tool round
    turn.delta(None)
    await async_wait_until(lambda: mixer.children and mixer.children[0].ended and not mixer.speech_active,
                           what="commentary spoken and its utterance ended while the tool runs")
    assert turn.ctx._voice_ack_fired == [True]  # the spoken commentary stands in for the tool-call ack
    for token in ANSWER:
        turn.delta(token)
    await turn.finish()
    await async_wait_until(lambda: len(mixer.children) == 2 and not mixer.speech_active, what="answer played out")
    assert times_heard(mixer, turn.voice) == {SENTENCES[0]: 1, SENTENCES[1]: 1, SENTENCES[2]: 1}
    assert turn.lines == []  # no progress line repeated the commentary
    assert not turn.reply_spoken_again(COMMENTARY + " " + "".join(ANSWER))


@pytest.mark.asyncio
async def test_talking_over_streamed_speech_stops_it_for_the_rest_of_the_reply(monkeypatch):
    adapter, receiver, mixer = _heard_call()
    turn = scripted_turn(monkeypatch, adapter, seconds=20.0)
    turn.delta(ANSWER[0])
    turn.delta(ANSWER[1])
    await async_wait_until(lambda: mixer.speech_active, what="reply playing")
    await talk(receiver, 1.0)
    await async_wait_until(lambda: not mixer.speech_active, what="speech stopped")
    turn.delta(ANSWER[2] + " " + LATER + " ")
    await turn.finish()
    assert len(mixer.children) == 1 and mixer.children[0].detached  # nothing more was spoken
    assert LATER not in turn.voice.synthesized  # nor synthesized
    notice = adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert "CUT OFF" in notice and "someone started talking over it" in notice
    assert receiver._buffers[7]  # their words stay, to become a turn


def test_with_streamed_speech_off_the_call_keeps_the_whole_reply_path():
    adapter, _receiver, _mixer = call(streamed=False)
    assert not adapter.supports_streaming_tts(str(CHAT), AudioFormat())
    adapter, _receiver, _mixer = call()
    assert adapter.supports_streaming_tts(str(CHAT), AudioFormat())
    assert not adapter.supports_streaming_tts("999", AudioFormat())  # a chat with no call


@pytest.mark.asyncio
async def test_an_approval_is_asked_aloud_while_the_streamed_reply_is_still_open(monkeypatch, tmp_path):
    """The turn wrote commentary, then its tool blocked on an approval: the request plays after the
    commentary, never over it, though the reply's stream has not finished."""
    import json
    from gateway import voice_approval
    adapter, receiver, mixer = _heard_call()
    adapter.voice_progress_lines._voice_mixer = adapter._mixer_module
    turn = scripted_turn(monkeypatch, adapter, seconds=0.5)
    line = tmp_path / "0.3"
    synthesized = []

    def tts(*, text, output_path=None):
        synthesized.append(text)
        line.write_bytes(b"ID3")
        return json.dumps({"success": True, "file_path": str(line)})

    monkeypatch.setattr("gateway.platforms.base.build_auto_tts_output_path", lambda _platform: str(line))
    monkeypatch.setattr("tools.tts_tool.text_to_speech_tool", tts)
    monkeypatch.setattr("tools.tts_tool.check_tts_requirements", lambda: True)
    monkeypatch.setattr(MODULE, "decode_to_pcm", lambda _path: b"\x01" + b"\x00" * 57599)
    runner = SimpleNamespace(_voice_ack_guild_for=lambda _s: GID, _delivery_adapter_for=lambda _s: adapter)

    turn.delta(COMMENTARY + " ")
    turn.interim(COMMENTARY, already_streamed=True)
    turn.delta(None)
    await async_wait_until(lambda: mixer.speech_active, what="commentary playing")
    assert adapter.voice_streamed_speech.writing(GID)
    asked = await asyncio.wait_for(
        voice_approval._speak(runner, turn.ctx.source, "I need your approval.", lambda: True), 20)
    assert asked and synthesized == ["I need your approval."]
    commentary, request = mixer.children
    assert request.start >= commentary.start + commentary.queued - 0.05

    # Talked over before its end: not heard, so it is asked again until it is.
    asking = asyncio.ensure_future(voice_approval._speak(runner, turn.ctx.source, "Second request.", lambda: True))
    monkeypatch.setattr(MODULE, "decode_to_pcm", lambda _path: b"\x01" + b"\x00" * (192000 * 3 - 1))
    await async_wait_until(lambda: len(mixer.children) == 3 and mixer.speech_active, what="second request playing")
    monkeypatch.setattr(MODULE, "decode_to_pcm", lambda _path: b"\x01" + b"\x00" * 57599)
    await talk(receiver, 1.0)
    assert await asyncio.wait_for(asking, 20)
    assert len(mixer.children) == 4 and mixer.children[2].detached
    await turn.finish()
