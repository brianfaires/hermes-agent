"""Spoken progress lines in a Discord call: a turn's short mid-turn commentary ("Checking the
logs.") is spoken while the agent works (gateway/voice_progress.py, the adapter's
``voice_progress_lines`` queue in plugins/platforms/discord/voice/progress_lines.py).

Covers: lines play one at a time in the order written (even when a later one synthesizes first);
a line never layers over other speech (the tool-call ack, an earlier line, the reply); a line never
starts while someone in the call is talking and plays with the receiver paused, as every bot
utterance does; queued lines drop once the reply starts, the turn ends or the call changes; the
turn-side gate (spoken only in a call, the length cap, the per-turn cap, the line standing in for the
generic ack, Grok Voice owning the speaker), the real interim-callback wiring, and the profile
secret scope for synthesis.

The queue tests drive the adapter against a timed fake of upstream's mixer stream API
(``attach_speech_stream`` / ``speech_attached`` / ``detach_speech_stream``) so they need no numpy
(the optional "voice" extra CI does not install); ``TestWithRealMixer`` repeats the layering check
on the real ``VoiceMixer`` where numpy is available.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.waiting import async_wait_until

from gateway import voice_progress
from gateway.config import Platform, PlatformConfig
from gateway.session import SessionSource

_BYTES_PER_SECOND = 48000 * 2 * 2


def _pcm(label: str, seconds: float) -> bytes:
    """Silent PCM of ``seconds`` whose first byte names the clip (the fake mixer logs it)."""
    n = max(4, int(_BYTES_PER_SECOND * seconds) // 4 * 4)
    return label.encode()[:1] + b"\x00" * (n - 1)


class _FakeChild:
    """Upstream's ``StreamSpeechChild`` surface, 'playing' in real time once attached."""

    def __init__(self, name, *, gain=1.0, fade_in_ms=40, hold_gaps=False):
        self.name, self.hold_gaps = name, hold_gaps
        self.labels, self.queued_seconds, self.ended, self.detached = [], 0.0, False, False
        self.start = None

    def feed(self, pcm):
        if not self.ended:
            self.labels.append(chr(pcm[0]))
            self.queued_seconds += len(pcm) / _BYTES_PER_SECOND

    def end(self):
        self.ended = True

    @property
    def drained(self):
        return self.start is not None and time.monotonic() >= self.start + self.queued_seconds

    @property
    def starved(self):
        return not self.ended and self.drained

    @property
    def buffered_bytes(self):
        if self.start is None:
            return int(self.queued_seconds * _BYTES_PER_SECOND)
        return int(max(0.0, self.start + self.queued_seconds - time.monotonic()) * _BYTES_PER_SECOND)


class _FakeMixer:
    """Records clips in play order and the most speech ever live at once (layering)."""

    def __init__(self):
        self.closed, self.children, self.heard, self.max_layers = False, [], [], 0

    def _live(self, child):
        return not (self.closed or child.detached or (child.ended and child.drained))

    @property
    def speech_active(self):
        return any(self._live(c) for c in self.children)

    def attach_speech_stream(self, child):
        if self.closed or child in self.children:
            return
        self.max_layers = max(self.max_layers, sum(self._live(c) for c in self.children) + 1)
        child.start = time.monotonic()
        self.children.append(child)
        self.heard.extend(child.labels)

    def speech_attached(self, child):
        return child in self.children and self._live(child)

    def detach_speech_stream(self, child):
        child.end()
        child.detached = True

    def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
        child = _FakeChild("speech")
        child.feed(pcm)
        child.end()
        self.attach_speech_stream(child)

    def stop_speech(self):
        for child in self.children:
            child.detached = True

    def cleanup(self):
        self.closed = True


def _module(pcm_for):
    return SimpleNamespace(decode_to_pcm=pcm_for, BYTES_PER_MS=192, StreamSpeechChild=_FakeChild)


@pytest.fixture
def decode():
    """Patch the adapter's mixer module: ``decode_to_pcm`` maps a path to PCM via ``decode.pcm``."""
    table = SimpleNamespace(pcm={})
    module = _module(lambda path: table.pcm.get(path))
    with patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=module):
        yield table


def _make_adapter(fx_cfg=None):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_clients, adapter._voice_text_channels, adapter._voice_mixers = {}, {}, {}
    adapter._voice_timeout_tasks, adapter._voice_receivers = {}, {}
    adapter._voice_fx_cfg = fx_cfg if fx_cfg is not None else {"enabled": True, "speech_gain": 1.0}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    adapter.gateway_runner = None
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: adapter_mod._voice_mixer_module())
    return adapter


def _in_call(adapter, gid=111, chat="555", mixer=None):
    vc = MagicMock()
    vc.is_connected.return_value = True
    adapter._voice_clients[gid] = vc
    adapter._voice_text_channels[gid] = int(chat)
    adapter._voice_mixers[gid] = mixer = mixer if mixer is not None else _FakeMixer()
    return mixer


class _Talker:
    """A stand-in VoiceReceiver whose ``someone_speaking`` the test flips; records pauses."""

    def __init__(self, talking=False):
        self.talking, self.depth, self.max_depth = talking, 0, 0

    def someone_speaking(self):
        return self.talking

    def pause(self):
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)

    def resume(self):
        self.depth -= 1


# ── adapter queue ──────────────────────────────────────────────────────────────────────────────

class TestProgressQueue:
    @pytest.mark.asyncio
    async def test_lines_play_in_written_order_one_at_a_time(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"one": _pcm("1", 0.3), "two": _pcm("2", 0.3)}
        first, second = lines.reserve(111), lines.reserve(111)
        # The second line is ready first; it still waits for the first.
        late = asyncio.ensure_future(lines.play(second, "two"))
        await asyncio.sleep(0.1)  # health: allow HX013 -- proves the held line stays silent; nothing to wait on
        assert not late.done() and mixer.heard == []
        assert await asyncio.wait_for(lines.play(first, "one"), 5)
        assert await asyncio.wait_for(late, 5)
        assert mixer.heard == ["1", "2"] and mixer.max_layers == 1

    @pytest.mark.asyncio
    async def test_a_line_waits_for_the_ack_instead_of_layering(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        mixer.play_speech(_pcm("a", 0.3))  # the "On it" ack is playing
        decode.pcm = {"line": _pcm("1", 0.2)}
        lines = adapter.voice_progress_lines
        assert await asyncio.wait_for(lines.play(lines.reserve(111), "line"), 5)
        assert mixer.heard == ["a", "1"] and mixer.max_layers == 1

    @pytest.mark.asyncio
    async def test_a_line_waits_while_someone_talks_then_plays_with_the_receiver_paused(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        adapter._voice_receivers[111] = talker = _Talker(talking=True)
        decode.pcm = {"line": _pcm("1", 0.2)}
        lines = adapter.voice_progress_lines
        task = asyncio.ensure_future(lines.play(lines.reserve(111), "line"))
        await asyncio.sleep(0.3)  # health: allow HX013 -- proves the line stays silent while someone talks
        assert mixer.heard == [] and not task.done() and talker.max_depth == 0  # held while they talk
        talker.talking = False
        assert await asyncio.wait_for(task, 5)
        assert mixer.heard == ["1"]
        # Echo prevention, as for every bot utterance: paused while the line played, resumed after.
        assert talker.max_depth == 1 and talker.depth == 0

    @pytest.mark.asyncio
    async def test_a_line_is_dropped_if_the_talking_does_not_stop(self, decode):
        adapter = _make_adapter()
        lines = adapter.voice_progress_lines
        lines.WAIT_SECONDS = 0.2
        mixer = _in_call(adapter)
        adapter._voice_receivers[111] = talker = _Talker(talking=True)
        decode.pcm = {"line": _pcm("1", 0.2), "line2": _pcm("2", 0.2)}
        assert await asyncio.wait_for(lines.play(lines.reserve(111), "line"), 5) is False
        assert mixer.heard == []
        # The queue moved on: the next line is not stuck behind the dropped one.
        talker.talking = False
        assert await asyncio.wait_for(lines.play(lines.reserve(111), "line2"), 5)
        assert mixer.heard == ["2"]

    @pytest.mark.asyncio
    async def test_an_interrupt_cuts_the_line_and_drops_the_queue(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        interrupted = [False]
        decode.pcm = {"one": _pcm("1", 10), "two": _pcm("2", 0.2)}
        first, second = lines.reserve(111), lines.reserve(111)
        playing = asyncio.ensure_future(lines.play(first, "one", still_current=lambda: not interrupted[0]))
        queued = asyncio.ensure_future(lines.play(second, "two", still_current=lambda: not interrupted[0]))
        await async_wait_until(lambda: mixer.speech_active, what="first line playing")
        interrupted[0] = True  # /stop
        assert await asyncio.wait_for(playing, 2) is True  # cut long before its 10 s ran
        assert await asyncio.wait_for(queued, 2) is False
        assert not mixer.speech_active and mixer.heard == ["1"]

    @pytest.mark.asyncio
    async def test_the_reply_drops_queued_lines_and_never_layers_over_one(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"one": _pcm("1", 0.4), "two": _pcm("2", 0.2), "reply": _pcm("r", 0.2)}
        first, second = lines.reserve(111), lines.reserve(111)

        async def clips():
            yield "reply"

        playing = asyncio.ensure_future(lines.play(first, "one"))
        queued = asyncio.ensure_future(lines.play(second, "two"))
        await async_wait_until(lambda: mixer.speech_active, what="first line playing")
        result = await asyncio.wait_for(adapter.play_tts_clips("555", clips()), 5)
        assert await playing is True and await queued is False
        assert result.success
        assert mixer.heard == ["1", "r"] and mixer.max_layers == 1  # the line finished first

    @pytest.mark.asyncio
    async def test_a_whole_file_reply_also_waits_for_the_line(self, decode, tmp_path):
        adapter = _make_adapter()
        adapter._playback_timeout_for_audio = lambda path: asyncio.sleep(0, result=5.0)
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        reply = tmp_path / "reply.mp3"
        reply.write_bytes(b"ID3")
        decode.pcm = {"one": _pcm("1", 0.4), str(reply): _pcm("r", 0.2)}
        playing = asyncio.ensure_future(lines.play(lines.reserve(111), "one"))
        await async_wait_until(lambda: mixer.speech_active, what="line playing")
        assert await asyncio.wait_for(adapter.play_in_voice_channel(111, str(reply)), 5)
        assert await playing is True
        assert mixer.heard == ["1", "r"] and mixer.max_layers == 1

    @pytest.mark.asyncio
    async def test_a_line_from_an_ended_turn_or_a_changed_call_is_dropped(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"x": _pcm("1", 0.2)}
        assert await lines.play(lines.reserve(111), "x", still_current=lambda: False) is False
        ticket = lines.reserve(111)
        mixer.cleanup()  # left the call
        assert await lines.play(ticket, "x") is False
        assert mixer.heard == []

    @pytest.mark.asyncio
    async def test_a_line_not_started_when_the_answer_is_ready_or_it_went_stale(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"x": _pcm("1", 0.2)}
        assert await lines.play(lines.reserve(111), "x", turn_working=lambda: False) is False
        lines.MAX_AGE_SECONDS = -1.0  # every line is already too old
        ticket = lines.reserve(111)
        assert await lines.play(ticket, "x") is False
        assert mixer.heard == []

    @pytest.mark.asyncio
    async def test_the_tool_call_ack_never_lands_on_a_playing_line(self, decode, monkeypatch):
        adapter = _make_adapter({"enabled": True, "speech_gain": 1.0, "ack_enabled": True})
        adapter._playback_timeout_for_audio = lambda path: asyncio.sleep(0, result=5.0)
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"one": _pcm("1", 0.5), "ack": _pcm("a", 0.1)}
        tts = MagicMock(return_value=json.dumps({"success": True, "file_path": "ack"}))
        monkeypatch.setattr("tools.tts_tool.text_to_speech_tool", tts)
        monkeypatch.setattr("os.path.isfile", lambda p: p == "ack" or os.path.exists(p))
        playing = asyncio.ensure_future(lines.play(lines.reserve(111), "one"))
        await async_wait_until(lambda: mixer.speech_active, what="line playing")
        assert await adapter.play_ack_in_voice(111, "On it.") is False
        tts.assert_not_called()
        assert await playing
        # With no line playing, the ack still plays as before.
        assert await adapter.play_ack_in_voice(111, "On it.") is True
        assert mixer.heard == ["1", "a"]

    @pytest.mark.asyncio
    async def test_a_reply_cancelled_while_yielding_still_rearms_the_idle_timer(self, decode):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        lines = adapter.voice_progress_lines
        decode.pcm = {"one": _pcm("1", 10)}
        playing = asyncio.ensure_future(lines.play(lines.reserve(111), "one"))
        await async_wait_until(lambda: mixer.speech_active, what="line playing")

        async def clips():
            yield "reply"

        reply = asyncio.ensure_future(adapter.play_tts_clips("555", clips()))
        await async_wait_until(lambda: lines._guilds[111].epoch == 1, what="the reply yielding to the line")
        adapter._reset_voice_timeout.reset_mock()
        reply.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reply
        adapter._reset_voice_timeout.assert_called_with(111)
        playing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playing
        assert not mixer.speech_active  # the cancelled line let go of the mixer

    @pytest.mark.asyncio
    async def test_queue_cap_off_switch_and_leave(self):
        adapter = _make_adapter()
        _in_call(adapter)
        lines = adapter.voice_progress_lines
        tickets = [lines.reserve(111) for _ in range(lines.MAX_WAITING)]
        assert all(tickets) and lines.reserve(111) is None
        for ticket in tickets:
            lines.release(ticket)
            lines.release(ticket)  # idempotent
        assert lines.reserve(111) is not None
        assert lines.reserve(222) is None  # no call in that guild
        off = _make_adapter({"enabled": True, "progress_lines_enabled": False})
        _in_call(off)
        assert off.voice_progress_lines.reserve(111) is None and not off.voice_progress_lines.enabled(111)
        assert lines.enabled(111) and not lines.enabled(222)
        lines.forget(111)  # the call ended: a new call starts with an empty queue
        assert lines.reserve(111) is not None


class TestSomeoneSpeaking:
    def test_recent_sustained_audio_counts_a_blip_or_old_audio_does_not(self):
        from plugins.platforms.discord.voice.receiver import VoiceReceiver
        receiver = VoiceReceiver(MagicMock())
        assert not receiver.someone_speaking()
        receiver._buffers[1].extend(b"\x00" * int(_BYTES_PER_SECOND * 0.05))  # 50 ms blip
        receiver._last_packet_time[1] = time.monotonic()
        assert not receiver.someone_speaking()
        receiver._buffers[1].extend(b"\x00" * int(_BYTES_PER_SECOND * 0.5))
        assert receiver.someone_speaking()
        receiver._last_packet_time[1] = time.monotonic() - 1.0  # stopped a second ago
        assert not receiver.someone_speaking()


class TestWithRealMixer:
    """The same no-layering guarantee on the real mixer (needs numpy, the "voice" extra)."""

    @pytest.mark.asyncio
    async def test_line_and_reply_never_overlap(self):
        np = pytest.importorskip("numpy")
        discord_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                   "plugins", "platforms", "discord")
        if discord_dir not in sys.path:
            sys.path.insert(0, discord_dir)
        import voice_mixer as vm

        def clip(value, frames):
            return np.full(int(vm.SAMPLES_PER_FRAME * vm.CHANNELS * frames), value, dtype=np.int16).tobytes()

        adapter = _make_adapter()
        mixer = _in_call(adapter, mixer=vm.VoiceMixer())
        mixer.play_speech(clip(50, 5), fade_in_ms=0)  # the ack
        values, layers, running = [], [0], [True]

        async def player():
            while running[0]:
                with mixer._lock:
                    layers[0] = max(layers[0], len(mixer._speech))
                frame = mixer.read()
                if frame != vm.SILENCE_FRAME:
                    values.append(int(np.frombuffer(frame, dtype=np.int16)[-1]))
                await asyncio.sleep(0.001)  # health: allow HX013 -- paces the stand-in sender so a line is audible long enough to observe

        task = asyncio.ensure_future(player())
        pcm = {"one": clip(100, 8), "reply": clip(300, 5)}

        async def clips():
            yield "reply"

        lines = adapter.voice_progress_lines
        with patch.object(vm, "decode_to_pcm", side_effect=pcm.__getitem__), \
                patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=vm):
            line = asyncio.ensure_future(lines.play(lines.reserve(111), "one"))
            await async_wait_until(lambda: lines.line_playing(111), what="line playing")
            assert (await asyncio.wait_for(adapter.play_tts_clips("555", clips()), 5)).success
            assert await line
        running[0] = False
        await task
        heard = [v for i, v in enumerate(values) if v in (50, 100, 300) and (i == 0 or values[i - 1] != v)]
        assert heard == [50, 100, 300] and layers[0] == 1


# ── gateway side ───────────────────────────────────────────────────────────────────────────────

def _fake_tts(calls, fail=()):
    def fake(*, text, output_path=None):
        calls.append(text)
        if text in fail:
            return json.dumps({"success": False, "error": "provider down"})
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"ID3")
        return json.dumps({"success": True, "file_path": output_path})
    return fake


@pytest.fixture
def tts_output(tmp_path, monkeypatch):
    """Synthesized lines land in the test's tmp dir, never under HERMES_HOME."""
    counter = iter(range(10_000))
    monkeypatch.setattr("gateway.platforms.base.build_auto_tts_output_path",
                        lambda platform: str(tmp_path / f"line_{next(counter)}.mp3"))


class TestSpeakProgressLine:
    @pytest.mark.asyncio
    async def test_synthesizes_in_scope_plays_in_order_and_cleans_up(self, tts_output):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        scopes, calls, seen = [], [], []

        class _Scope:
            def __init__(self, source):
                self.source = source

            async def __aenter__(self):
                scopes.append(self.source.profile)

            async def __aexit__(self, *exc):
                return False

        adapter.gateway_runner = SimpleNamespace(_async_profile_scope_for_source=_Scope)
        source = SessionSource(platform=Platform.DISCORD, chat_id="555", chat_type="group", profile="sunny")

        def decode_path(path):
            seen.append(path)
            return _pcm(str(len(seen)), 0.2)

        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls)), \
                patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=_module(decode_path)):
            results = await asyncio.wait_for(asyncio.gather(
                voice_progress.speak_progress_line(adapter, source, 111, "Checking the logs.", lambda: True),
                voice_progress.speak_progress_line(adapter, source, 111, "Reading the config.", lambda: True),
            ), 5)
        assert results == [True, True]
        assert calls == ["Checking the logs.", "Reading the config."]
        assert scopes == ["sunny", "sunny"]
        assert mixer.heard == ["1", "2"] and mixer.max_layers == 1
        assert seen and not any(os.path.exists(p) for p in seen)

    @pytest.mark.asyncio
    async def test_a_failed_synthesis_releases_its_place(self, decode, tts_output):
        adapter = _make_adapter()
        mixer = _in_call(adapter)
        calls = []
        source = SessionSource(platform=Platform.DISCORD, chat_id="555", chat_type="group")

        class _AnyPath(dict):
            def get(self, path, default=None):
                return _pcm("2", 0.2)

        decode.pcm = _AnyPath()
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls, fail={"Broken."})), \
                patch("tools.tts_tool.check_tts_requirements", return_value=True):
            results = await asyncio.wait_for(asyncio.gather(
                voice_progress.speak_progress_line(adapter, source, 111, "Broken.", lambda: True),
                voice_progress.speak_progress_line(adapter, source, 111, "Still here.", lambda: True),
            ), 5)
        assert results == [False, True] and mixer.heard == ["2"]
        assert adapter.voice_progress_lines._guilds[111].waiting == 0

    @pytest.mark.asyncio
    async def test_no_paid_synthesis_for_a_line_the_reply_already_dropped(self, decode, tts_output):
        adapter = _make_adapter()
        _in_call(adapter)
        lines = adapter.voice_progress_lines
        calls = []
        source = SessionSource(platform=Platform.DISCORD, chat_id="555", chat_type="group")
        real_reserve = lines.reserve

        def reserve_then_reply_starts(gid):
            ticket = real_reserve(gid)
            ticket.state.epoch += 1  # the reply started before synthesis
            return ticket

        lines.reserve = reserve_then_reply_starts
        with patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls)), \
                patch("tools.tts_tool.check_tts_requirements", return_value=True):
            assert await voice_progress.speak_progress_line(adapter, source, 111, "Late.", lambda: True) is False
        assert calls == [] and lines._guilds[111].waiting == 0

    def test_progress_line_stays_short(self):
        adapter = SimpleNamespace(prepare_tts_text=lambda text: text.replace("**", ""))
        assert voice_progress.progress_line(adapter, "**Checking**   the logs.") == "Checking the logs."
        assert voice_progress.progress_line(adapter, "  ") is None
        at_cap = "x" * voice_progress.MAX_LINE_CHARS
        assert voice_progress.progress_line(adapter, at_cap) == at_cap
        assert voice_progress.progress_line(adapter, at_cap + "y") is None  # an answer, not a line


class TestVoiceProgressCallback:
    def _progress(self, *, guild=77, current=True, interrupted=False, enabled=True, consult=False,
                  grok_live=False, adapter_has_lines=True):
        from gateway.run_turn_progress import GatewayTurnProgressMixin
        lines = SimpleNamespace(enabled=lambda gid: enabled)
        adapter = SimpleNamespace(prepare_tts_text=lambda t: t,
                                  voice_realtime_session=lambda gid: object() if grok_live else None)
        if adapter_has_lines:
            adapter.voice_progress_lines = lines
        scheduled = []
        ctx = SimpleNamespace(_voice_ack_fired=[False], _voice_ack_guild=[guild], _voice_progress_spoken=[0],
                              _run_still_current=lambda: current, _voice_ack_loop=None, source=SimpleNamespace(),
                              voice_consult_turn=consult, result_holder=[None])
        progress = SimpleNamespace(
            _ctx=ctx, _runner=SimpleNamespace(_delivery_adapter_for=lambda source: adapter),
            _schedule=lambda coro, msg, loop=None: (scheduled.append(coro), coro.close()),
            _agent_interrupted=lambda: interrupted,
        )
        call = lambda text: GatewayTurnProgressMixin.voice_progress_callback(progress, text)
        return call, ctx, scheduled

    def test_a_line_is_scheduled_and_stands_in_for_the_ack(self):
        call, ctx, scheduled = self._progress()
        call("Checking the logs.")
        assert len(scheduled) == 1 and ctx._voice_ack_fired == [True]

    def test_long_commentary_stays_text_only_and_keeps_the_ack(self):
        call, ctx, scheduled = self._progress()
        call("This is a long answer. " * 10)
        assert scheduled == [] and ctx._voice_ack_fired == [False]

    def test_per_turn_cap(self):
        call, _ctx, scheduled = self._progress()
        for n in range(voice_progress.MAX_LINES_PER_TURN + 3):
            call(f"Step {n}.")
        assert len(scheduled) == voice_progress.MAX_LINES_PER_TURN

    @pytest.mark.parametrize("kwargs", [
        {"guild": None},                # not in a call: spoken only in a call
        {"adapter_has_lines": False},   # a platform without a call queue
        {"current": False}, {"interrupted": True}, {"enabled": False},
        {"consult": True},              # a Grok Voice hand-off turn: Grok speaks
        {"grok_live": True},            # a live Grok Voice session owns the speaker
    ])
    def test_outside_a_call_or_grok_owned_speaks_nothing_and_keeps_the_ack(self, kwargs):
        call, ctx, scheduled = self._progress(**kwargs)
        call("Checking the logs.")
        assert scheduled == [] and ctx._voice_ack_fired == [False]


class TestInterimCallbackWiring:
    """The turn's real interim callback speaks commentary only in a call-bound turn and still
    hands the text to the chat exactly as before."""

    def _interim_cb(self, monkeypatch, guild):
        from gateway import stream_consumer as stream_consumer_mod
        from gateway.run_turn_runner import TurnRunner

        class _Consumer:
            def __init__(self, **kwargs):
                self.commentary, self.stream_deltas_enabled = [], True

            def on_commentary(self, text):
                self.commentary.append(text)

            def on_segment_break(self):
                pass

        monkeypatch.setattr(stream_consumer_mod, "GatewayStreamConsumer", _Consumer)
        monkeypatch.setattr("gateway.run_turn_runner.stream_held", lambda: False)
        monkeypatch.setattr("gateway.run_turn_runner._finite_viewer_turn", lambda: False)
        spoken = []
        monkeypatch.setattr(TurnRunner, "voice_progress_callback", lambda self, text: spoken.append(text))
        adapter = SimpleNamespace(SUPPORTS_MESSAGE_EDITING=True, SUPPORTS_NATIVE_STREAMING=False)
        runner = SimpleNamespace(config=SimpleNamespace(streaming=SimpleNamespace(enabled_for=lambda plat: False)),
                                 _delivery_adapter_for=lambda _source: adapter,
                                 _build_stream_consumer_config=lambda *_a, **_kw: (object(), None))
        ctx = SimpleNamespace(
            mute_notification_reply=False, streaming_tts_consumer_holder=[None], stream_consumer_holder=[None],
            user_config={}, interim_assistant_messages_enabled=True, scheduled_heartbeat=False,
            resolve_display_setting=lambda *_a, **_kw: None,
            source=SimpleNamespace(platform=Platform.DISCORD, chat_id="555"), _status_thread_metadata=None,
            progress_queue=None, event_message_id=None, _run_still_current=lambda: True, _voice_ack_guild=[guild])
        turn = object.__new__(TurnRunner)
        turn._runner, turn._ctx, turn._approval_owner = runner, ctx, None
        consumer, _delta_cb, interim_cb, _want = turn._setup_stream_consumer("discord")
        return consumer, interim_cb, spoken

    def test_call_bound_turn_speaks_and_still_posts_the_text(self, monkeypatch):
        consumer, interim_cb, spoken = self._interim_cb(monkeypatch, 77)
        interim_cb("Checking the logs.", already_streamed=False)
        assert spoken == ["Checking the logs."] and consumer.commentary == ["Checking the logs."]

    def test_turn_outside_a_call_only_posts_the_text(self, monkeypatch):
        consumer, interim_cb, spoken = self._interim_cb(monkeypatch, None)
        interim_cb("Checking the logs.", already_streamed=False)
        assert spoken == [] and consumer.commentary == ["Checking the logs."]

    def test_a_voice_failure_never_drops_the_text(self, monkeypatch):
        from gateway.run_turn_runner import TurnRunner

        consumer, interim_cb, _spoken = self._interim_cb(monkeypatch, 77)

        def _boom(self, text):
            raise RuntimeError("voice path broke")

        monkeypatch.setattr(TurnRunner, "voice_progress_callback", _boom)
        interim_cb("Checking the logs.", already_streamed=False)
        assert consumer.commentary == ["Checking the logs."]
