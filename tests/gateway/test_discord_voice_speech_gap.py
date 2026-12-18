"""At least ``voice_fx.speech_gap_seconds`` (default 1.0s) of silence between consecutive spoken items
in a mixed Discord call, including after an item that was cut off, while speech after a longer pause
starts at once (plugins/platforms/discord/voice_mixer.py ``VoiceMixer``; one rule for all four
adapter paths: streamed reply, acknowledgement, progress line, whole-file reply). Realtime speech
(Grok Voice: a ``StreamSpeechChild`` without ``hold_gaps``) keeps its own timing.

Silence is measured on a fake clock: the time between the previous item ending and the new one being
queued, plus the silence at the front of what was queued. Everything here avoids numpy (the optional
"voice" extra CI does not install): played-out audio is simulated by emptying the child, then one
``read`` that finds it done.
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from tests.waiting import async_wait_until

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm

from plugins.platforms.discord.voice.streamed_reply import MixerSpeech

BPS = vm.BYTES_PER_MS * 1000
GAP = 1.0


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def _voice(seconds, lead=0.0):
    """``lead`` seconds of silence, then ``seconds`` of non-silent PCM."""
    return b"\x00" * (int(lead * BPS) // 4 * 4) + b"\x01\x00" * (int(seconds * BPS) // 2)


def _lead_silence(pcm: bytes) -> float:
    return (len(pcm) - len(pcm.lstrip(b"\x00"))) / BPS


def _queued(child) -> bytes:
    if isinstance(child, vm.StreamSpeechChild):
        return child.head(1 << 30)
    return child._pcm


def _stream(mixer, pcm):
    """A reply / progress line: upstream's ``hold_gaps`` stream behind ``MixerSpeech``."""
    return MixerSpeech.open(vm, mixer, pcm, gain=1.0)


def _play_out(mixer, child):
    """Simulate the player sending all of ``child``'s audio, then the read that finds it done."""
    if isinstance(child, vm.StreamSpeechChild):
        child.end()
        child.clear()
    else:
        child._pos = len(child._pcm)
    mixer.read()  # no numpy: the child reports done before any frame math


def _silence_between(clock, ended_at, child):
    return round((clock.now - ended_at) + _lead_silence(_queued(child)), 6)  # fake-clock float noise


def _mixer(clock, gap=GAP):
    return vm.VoiceMixer(speech_gap_seconds=gap, clock=clock)


class TestMixerGap:
    def test_first_speech_is_not_delayed(self):
        clock = Clock()
        mixer = _mixer(clock)
        child = mixer.play_speech(_voice(0.5))
        assert _lead_silence(_queued(child)) == 0

    @pytest.mark.parametrize("open_next", ["stream", "clip"])
    def test_gap_after_an_item_that_played_out(self, open_next):
        clock = Clock()
        mixer = _mixer(clock)
        first = mixer.play_speech(_voice(0.5))
        _play_out(mixer, first)
        ended = clock.now
        clock.now += 0.25
        if open_next == "stream":
            nxt = _stream(mixer, _voice(0.5))._child
        else:
            nxt = mixer.play_speech(_voice(0.5))
        assert _silence_between(clock, ended, nxt) >= GAP

    def test_gap_after_a_stream_that_played_out(self):
        clock = Clock()
        mixer = _mixer(clock)
        line = _stream(mixer, _voice(0.5))
        line.close()
        _play_out(mixer, line._child)
        assert line.done
        ended = clock.now
        nxt = mixer.play_speech(_voice(0.3))
        assert _silence_between(clock, ended, nxt) >= GAP

    def test_gap_after_a_cut_stream(self):
        clock = Clock()
        mixer = _mixer(clock)
        line = _stream(mixer, _voice(3.0))
        clock.now += 0.4
        line.abort()  # the reply taking over, an interrupt
        ended = clock.now
        clock.now += 0.1
        reply = _stream(mixer, _voice(1.0))
        assert _silence_between(clock, ended, reply._child) >= GAP

    def test_gap_after_stop_speech(self):
        clock = Clock()
        mixer = _mixer(clock)
        mixer.play_speech(_voice(3.0))
        mixer.stop_speech()
        ended = clock.now
        nxt = mixer.play_speech(_voice(0.4))
        assert _silence_between(clock, ended, nxt) >= GAP

    def test_lead_silence_counts_toward_the_gap(self):
        clock = Clock()
        mixer = _mixer(clock)
        _stream(mixer, _voice(1.0)).abort()
        nxt = mixer.play_speech(_voice(0.4, lead=0.2))
        lead = _lead_silence(_queued(nxt))
        assert GAP <= lead < GAP + 0.03  # padded to the gap, not gap + lead

    def test_speech_after_a_long_pause_starts_at_once(self):
        clock = Clock()
        mixer = _mixer(clock)
        _stream(mixer, _voice(1.0)).abort()
        clock.now += 5.0
        nxt = _stream(mixer, _voice(0.4))
        assert _lead_silence(_queued(nxt._child)) == 0

    def test_layered_speech_is_not_padded(self):
        clock = Clock()
        mixer = _mixer(clock)
        _stream(mixer, _voice(1.0)).abort()
        clock.now += 2.0
        _stream(mixer, _voice(3.0))  # a reply is playing
        ack = mixer.play_speech(_voice(0.3))  # an ack layered over it, as before
        assert _lead_silence(_queued(ack)) == 0

    def test_stop_with_nothing_playing_does_not_delay_the_next_item(self):
        clock = Clock()
        mixer = _mixer(clock)
        mixer.stop_speech()
        assert _lead_silence(_queued(mixer.play_speech(_voice(0.3)))) == 0

    def test_zero_turns_the_gap_off(self):
        clock = Clock()
        mixer = _mixer(clock, gap=0)
        _stream(mixer, _voice(1.0)).abort()
        assert _lead_silence(_queued(mixer.play_speech(_voice(0.3)))) == 0

    def test_realtime_speech_keeps_its_own_timing(self):
        """Grok Voice's stream (no ``hold_gaps``) is never front-padded."""
        clock = Clock()
        mixer = _mixer(clock)
        _stream(mixer, _voice(1.0)).abort()
        realtime = vm.StreamSpeechChild("realtime-speech")
        realtime.feed(_voice(0.4))
        mixer.attach_speech_stream(realtime)
        assert _lead_silence(_queued(realtime)) == 0


# ── the four adapter paths, on the real mixer ─────────────────────────────────────────────────

@pytest.fixture
def decode():
    table = SimpleNamespace(pcm={})
    module = SimpleNamespace(decode_to_pcm=lambda path: table.pcm.get(path), BYTES_PER_MS=vm.BYTES_PER_MS,
                             StreamSpeechChild=vm.StreamSpeechChild)
    with patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=module):
        yield table


def _adapter_in_call(clock, gid=111, chat="555"):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    from plugins.platforms.discord.voice_acknowledgements import speech_gap_seconds
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0, "lead_silence_ms": 200, "ack_enabled": True}
    adapter._voice_timeout_tasks, adapter._voice_receivers = {}, {}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    adapter.gateway_runner = None
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: adapter_mod._voice_mixer_module())
    adapter._playback_timeout_for_audio = lambda path: asyncio.sleep(0, result=30.0)
    vc = MagicMock()
    vc.is_connected.return_value = True
    adapter._voice_clients = {gid: vc}
    adapter._voice_text_channels = {gid: int(chat)}
    mixer = vm.VoiceMixer(speech_gap_seconds=speech_gap_seconds(adapter._voice_fx_cfg), clock=clock)
    adapter._voice_mixers = {gid: mixer}
    return adapter, mixer


def _cut_previous(mixer, clock):
    """An earlier item was cut off just now (the worst case for the gap)."""
    _stream(mixer, _voice(2.0)).abort()
    return clock.now


async def _first_queued(mixer):
    """Wait for the path under test to queue speech, capture it, then stop it so the path returns."""
    await async_wait_until(lambda: mixer._speech, what="speech queued")
    pcm = _queued(mixer._speech[0])
    mixer.stop_speech()
    return pcm


class TestAdapterPathsKeepTheGap:
    def test_default_gap_is_one_second(self):
        from plugins.platforms.discord.voice_acknowledgements import load_voice_fx_config, speech_gap_seconds
        with patch("plugins.platforms.discord.voice_acknowledgements.read_raw_config", return_value={}):
            assert load_voice_fx_config({})["speech_gap_seconds"] == 1.0
        assert speech_gap_seconds({}) == 1.0
        for bad in ("x", None, float("inf"), float("nan")):
            assert speech_gap_seconds({"speech_gap_seconds": bad}) == 1.0
        assert speech_gap_seconds({"speech_gap_seconds": -3}) == 0.0
        assert speech_gap_seconds({"speech_gap_seconds": "0.5"}) == 0.5

    @pytest.mark.asyncio
    async def test_the_installed_mixer_gets_the_configured_gap(self):
        from plugins.platforms.discord.adapter import DiscordAdapter
        adapter = object.__new__(DiscordAdapter)
        adapter._voice_fx_cfg = {"enabled": False, "speech_gap_seconds": 0.4}
        adapter._voice_mixers = {}
        vc = MagicMock()
        vc.is_playing.return_value = vc.is_paused.return_value = False
        await adapter._install_voice_mixer(111, vc)
        assert adapter._voice_mixers[111]._speech_gap == 0.4

    @pytest.mark.asyncio
    async def test_streamed_reply(self, decode):
        clock = Clock()
        adapter, mixer = _adapter_in_call(clock)
        ended = _cut_previous(mixer, clock)
        decode.pcm = {"c1": _voice(0.4)}

        async def clips():
            yield "c1"

        play = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
        pcm = await _first_queued(mixer)
        await asyncio.wait_for(play, 5)
        assert round((clock.now - ended) + _lead_silence(pcm), 6) >= GAP

    @pytest.mark.asyncio
    async def test_acknowledgement(self, decode, tmp_path):
        clock = Clock()
        adapter, mixer = _adapter_in_call(clock)
        ended = _cut_previous(mixer, clock)
        decode.pcm = {str(tmp_path / "ack.mp3"): _voice(0.3)}

        def fake_tts(text, output_path):
            path = str(tmp_path / "ack.mp3")
            open(path, "wb").write(b"x")
            return json.dumps({"success": True, "file_path": path})

        with patch("tools.tts_tool.text_to_speech_tool", side_effect=fake_tts):
            play = asyncio.ensure_future(adapter.play_ack_in_voice(111, "On it.", event="tool_call"))
            pcm = await _first_queued(mixer)
            assert await asyncio.wait_for(play, 5)
        assert round((clock.now - ended) + _lead_silence(pcm), 6) >= GAP

    @pytest.mark.asyncio
    async def test_progress_line(self, decode):
        clock = Clock()
        adapter, mixer = _adapter_in_call(clock)
        ended = _cut_previous(mixer, clock)
        decode.pcm = {"line": _voice(0.4)}
        lines = adapter.voice_progress_lines
        play = asyncio.ensure_future(lines.play(lines.reserve(111), "line"))
        pcm = await _first_queued(mixer)
        await asyncio.wait_for(play, 5)
        assert round((clock.now - ended) + _lead_silence(pcm), 6) >= GAP

    @pytest.mark.asyncio
    async def test_whole_file_reply(self, decode):
        clock = Clock()
        adapter, mixer = _adapter_in_call(clock)
        ended = _cut_previous(mixer, clock)
        decode.pcm = {"reply.mp3": _voice(0.4)}
        play = asyncio.ensure_future(adapter.play_in_voice_channel(111, "reply.mp3"))
        pcm = await _first_queued(mixer)
        assert await asyncio.wait_for(play, 5)
        assert round((clock.now - ended) + _lead_silence(pcm), 6) >= GAP

    @pytest.mark.asyncio
    async def test_first_speech_after_silence_is_not_delayed(self, decode):
        clock = Clock()
        adapter, mixer = _adapter_in_call(clock)
        _cut_previous(mixer, clock)
        clock.now += 10
        decode.pcm = {"reply.mp3": _voice(0.4)}
        play = asyncio.ensure_future(adapter.play_in_voice_channel(111, "reply.mp3"))
        pcm = await _first_queued(mixer)
        await asyncio.wait_for(play, 5)
        assert abs(_lead_silence(pcm) - 0.2) < 0.01  # only the configured 200 ms lead silence
