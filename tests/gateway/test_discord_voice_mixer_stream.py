"""Discord voice-call reply speech on the mixer: a reply's sentence clips play back to back in
order on upstream's ``StreamSpeechChild`` (its ``hold_gaps`` mode), an underrun between clips stays
one utterance (so no event ack slips between sentences, #304), and stop, leaving the call or a
cancelled caller end it. Realtime (Grok Voice) streams keep upstream's gap behaviour on the same
mixer. Companion to ``test_discord_streamed_voice_reply.py`` (the speak path, which needs no numpy).
"""

import asyncio
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from tests.waiting import async_wait_until

# numpy ships only in the optional "audio-io"/"voice" extras; the mixer math needs it.
np = pytest.importorskip("numpy")

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm

from gateway.config import Platform, PlatformConfig
from plugins.platforms.discord.voice.streamed_reply import MixerSpeech


def _clip(value: int, frames: float) -> bytes:
    """Constant-valued 48k stereo s16 PCM, ``frames`` mixer frames long (fractions allowed)."""
    samples = int(vm.SAMPLES_PER_FRAME * vm.CHANNELS * frames)
    return np.full(samples, value, dtype=np.int16).tobytes()


def _drain(mixer, frames: int) -> np.ndarray:
    return np.concatenate([np.frombuffer(mixer.read(), dtype=np.int16) for _ in range(frames)])


# ── mixer speech stream ────────────────────────────────────────────────────────────────────────

def _open(mixer, pcm, fade_in_ms=0):
    """A reply stream as ``play_tts_clips`` opens it (fade off where the test compares samples)."""
    child = vm.StreamSpeechChild("reply-speech", fade_in_ms=fade_in_ms, hold_gaps=True)
    child.feed(pcm)
    mixer.attach_speech_stream(child)
    return MixerSpeech(mixer, child, vm.BYTES_PER_MS * 1000, pcm)


class TestSpeechStream:
    def test_clips_play_back_to_back_in_order_without_gaps(self):
        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 2.5))
        assert stream.append(_clip(200, 1.5)) and stream.append(_clip(300, 1.0))
        stream.close()
        out = _drain(mixer, 6)
        played = out[out != 0]
        # Frame-straddling clip boundaries join with no silence and no reordering.
        expected = np.concatenate([np.full(len(_clip(v, f)) // 2, v, dtype=np.int16)
                                   for v, f in ((100, 2.5), (200, 1.5), (300, 1.0))])
        assert np.array_equal(played, expected)
        assert np.array_equal(out[:len(expected)], expected)
        assert stream.done and not mixer.speech_active

    def test_underrun_holds_one_utterance_until_the_next_clip(self):
        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 1))
        assert np.all(_drain(mixer, 1) == 100)
        # Next clip still synthesizing: silence, but the reply is still speaking.
        for _ in range(5):
            assert mixer.read() == vm.SILENCE_FRAME
            assert mixer.speech_active and not stream.done
        assert stream.append(_clip(200, 1))
        assert np.all(_drain(mixer, 1) == 200)
        stream.close()
        mixer.read()
        assert stream.done and not mixer.speech_active

    def test_a_held_sub_frame_tail_reads_as_starved(self):
        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 1.5))
        assert not stream.starved
        _drain(mixer, 1)
        # Half a frame is held for the next clip: silence plays, so the stream is starved
        # even though remaining_seconds() is still above 0.
        assert mixer.read() == vm.SILENCE_FRAME
        assert stream.remaining_seconds() > 0 and stream.starved
        stream.close()
        assert not stream.starved

    def test_stop_speech_and_leaving_end_the_stream(self):
        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 3))
        assert mixer.speech_active  # live speech from the moment it is attached
        mixer.stop_speech()
        assert stream.done and not stream.append(_clip(1, 1))
        assert not mixer.speech_active

        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 3))
        mixer.cleanup()
        assert stream.done and not stream.append(_clip(1, 1))
        assert MixerSpeech.open(vm, mixer, _clip(1, 1), gain=1.0) is None

    def test_abort_drops_the_unplayed_rest(self):
        mixer = vm.VoiceMixer()
        stream = _open(mixer, _clip(100, 5))
        mixer.read()
        stream.abort()
        assert stream.done and not mixer.speech_active and mixer.read() == vm.SILENCE_FRAME

    def test_realtime_stream_keeps_upstreams_gap_behaviour_beside_a_reply(self):
        """Grok Voice's child (default ``hold_gaps=False``) still contributes nothing while it starves,
        so the bed swells back between its sentences; a reply stream on the same mixer holds its gap."""
        mixer = vm.VoiceMixer()
        realtime = vm.StreamSpeechChild("realtime-speech", fade_in_ms=0)
        mixer.attach_speech_stream(realtime)
        assert not mixer.speech_active  # attaching realtime speech is not speech until it is audible
        realtime.feed(_clip(100, 1))
        assert np.all(_drain(mixer, 1) == 100) and mixer.speech_active
        assert mixer.read() == vm.SILENCE_FRAME and not mixer.speech_active  # starving: released
        assert not realtime.finished
        reply = _open(mixer, _clip(200, 1))
        assert np.all(_drain(mixer, 1) == 200)
        assert mixer.read() == vm.SILENCE_FRAME and mixer.speech_active  # the reply holds its gap
        reply.close()
        mixer.read()
        assert reply.done and not mixer.speech_active and mixer.speech_attached(realtime)


# ── Discord adapter ────────────────────────────────────────────────────────────────────────────

def _make_adapter(fx_cfg=None):
    from plugins.platforms.discord.adapter import DiscordAdapter
    adapter = object.__new__(DiscordAdapter)
    from plugins.platforms.discord.adapter import _voice_mixer_module
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    adapter.voice_progress_lines = VoiceProgressLines(adapter, _voice_mixer_module)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_clients, adapter._voice_text_channels, adapter._voice_mixers = {}, {}, {}
    adapter._voice_timeout_tasks, adapter._voice_receivers = {}, {}
    adapter._voice_fx_cfg = fx_cfg if fx_cfg is not None else {
        "enabled": True, "speech_gain": 1.0, "ack_enabled": True, "event_acks_enabled": True}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    return adapter


def _in_call(adapter, gid=111, chat="555"):
    vc = MagicMock()
    vc.is_connected.return_value = True
    adapter._voice_clients[gid] = vc
    adapter._voice_text_channels[gid] = int(chat)
    mixer = vm.VoiceMixer()
    adapter._voice_mixers[gid] = mixer
    return mixer


class _Player:
    """discord.py's sender thread, as an asyncio task: one mixer frame per tick."""

    def __init__(self, mixer):
        self.mixer, self.frames, self.running = mixer, [], True
        self.task = asyncio.ensure_future(self._run())

    async def _run(self):
        while self.running:
            frame = self.mixer.read()
            if frame != vm.SILENCE_FRAME:
                self.frames.append(np.frombuffer(frame, dtype=np.int16))
            await asyncio.sleep(0)

    async def stop(self):
        self.running = False
        await self.task

    def played(self):
        out = np.concatenate(self.frames) if self.frames else np.array([], dtype=np.int16)
        return out[out != 0]


class TestPlayTtsClips:
    @pytest.mark.asyncio
    async def test_plays_clips_in_order_as_they_arrive(self):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        pcm = {"a": _clip(100, 3), "b": _clip(200, 2), "c": _clip(300, 2)}
        player = _Player(mixer)

        async def clips():
            for name in "abc":
                yield name
                for _ in range(20):  # the next clip is still synthesizing
                    await asyncio.sleep(0)

        with patch.object(vm, "decode_to_pcm", side_effect=pcm.__getitem__):
            result = await adapter.play_tts_clips("555", clips())
        await player.stop()
        assert result.success
        expected = np.concatenate([np.frombuffer(pcm[n], dtype=np.int16) for n in "abc"])
        played, faded = player.played(), 2 * vm.SAMPLES_PER_FRAME * vm.CHANNELS  # 40 ms fade-in
        assert len(played) == len(expected)
        assert np.array_equal(played[faded:], expected[faded:])
        adapter._reset_voice_timeout.assert_called_once_with(111)

    @pytest.mark.asyncio
    async def test_cancel_drops_the_unplayed_rest(self):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        never = asyncio.Event()

        async def clips():
            yield "a"
            await never.wait()

        with patch.object(vm, "decode_to_pcm", return_value=_clip(100, 50)):
            task = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
            await async_wait_until(lambda: mixer.speech_active, what="first clip queued")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not mixer.speech_active and mixer.read() == vm.SILENCE_FRAME

    @pytest.mark.asyncio
    async def test_leaving_the_call_ends_the_reply(self):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        left = asyncio.Event()

        async def clips():
            yield "a"
            await left.wait()
            yield "b"

        with patch.object(vm, "decode_to_pcm", return_value=_clip(100, 50)):
            task = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
            await async_wait_until(lambda: mixer.speech_active, what="first clip queued")
            mixer.cleanup()
            left.set()
            result = await asyncio.wait_for(task, timeout=5)
        assert result.success  # the first clip played

    @pytest.mark.asyncio
    async def test_leaving_while_the_next_clip_synthesizes_returns_without_waiting_for_it(self):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        never, closed = asyncio.Event(), []

        async def clips():
            try:
                yield "a"
                await never.wait()  # a provider request that never answers
                yield "b"
            finally:
                closed.append(True)

        with patch.object(vm, "decode_to_pcm", return_value=_clip(100, 50)):
            task = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
            await async_wait_until(lambda: mixer.speech_active, what="first clip queued")
            mixer.cleanup()
            result = await asyncio.wait_for(task, timeout=5)
        assert result.success and closed == [True]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("frames", [1, 1.5])  # 1.5: real decoded clips leave a sub-frame tail
    async def test_a_stalled_clip_ends_the_reply_instead_of_holding_silence(self, frames):
        adapter = _make_adapter()
        adapter.STREAMED_TTS_STALL_SECONDS = 0.2
        mixer = _in_call(adapter)
        never = asyncio.Event()

        async def clips():
            yield "a"
            await never.wait()
            yield "b"

        player = _Player(mixer)
        try:
            with patch.object(vm, "decode_to_pcm", return_value=_clip(100, frames)):
                result = await asyncio.wait_for(adapter.play_tts_clips("555", clips()), timeout=5)
        finally:
            await player.stop()
        assert result.success and not mixer.speech_active

    @pytest.mark.asyncio
    async def test_an_undecodable_clip_stops_the_source_at_once(self):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        pulled, closed = [], []

        async def clips():
            try:
                for name in ("a", "bad", "c"):
                    pulled.append(name)
                    yield name
            finally:
                closed.append(True)

        player = _Player(mixer)
        pcm = {"a": _clip(100, 2), "bad": None}
        with patch.object(vm, "decode_to_pcm", side_effect=pcm.get):
            result = await asyncio.wait_for(adapter.play_tts_clips("555", clips()), timeout=5)
        await player.stop()
        assert result.success and pulled == ["a", "bad"] and closed == [True]

    @pytest.mark.asyncio
    async def test_no_event_ack_between_sentences(self):
        """#304: an event phrase never layers over live speech, and a reply waiting on its next
        clip is still live speech."""
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        gate = asyncio.Event()

        async def clips():
            yield "a"
            await gate.wait()
            yield "b"

        with patch.object(vm, "decode_to_pcm", return_value=_clip(100, 1)):
            task = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
            await async_wait_until(lambda: mixer.speech_active, what="first clip queued")
            _drain(mixer, 3)  # first clip played out; second not here yet
            with patch("tools.tts_tool.text_to_speech_tool") as tts:
                assert await adapter.play_ack_in_voice(111, "Cancelled.", event="cancellation") is False
            tts.assert_not_called()
            gate.set()
            player = _Player(mixer)
            assert (await asyncio.wait_for(task, timeout=5)).success
            await player.stop()

    @pytest.mark.asyncio
    async def test_the_receiver_is_paused_while_the_reply_plays(self):
        """The call's speakers would feed the reply back as a new turn (as for a whole-file reply)."""
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        receiver = MagicMock()
        adapter._voice_receivers[111] = receiver
        gate = asyncio.Event()

        async def clips():
            yield "a"
            await gate.wait()
            yield "b"

        with patch.object(vm, "decode_to_pcm", return_value=_clip(100, 1)):
            task = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
            await async_wait_until(lambda: mixer.speech_active, what="first clip queued")
            receiver.pause.assert_called_once_with()
            receiver.resume.assert_not_called()
            gate.set()
            player = _Player(mixer)
            assert (await asyncio.wait_for(task, timeout=5)).success
            await player.stop()
        receiver.resume.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_not_in_a_mixed_call_closes_the_clip_source(self):
        adapter = _make_adapter()
        closed = []

        async def clips():
            try:
                yield "a"
            finally:
                closed.append(True)

        source = clips()
        await source.__anext__()
        result = await adapter.play_tts_clips("555", source)
        assert not result.success and closed == [True]
