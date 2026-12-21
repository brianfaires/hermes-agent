"""Check-ins before the bot leaves a silent Discord call (plugins/platforms/discord/voice/idle_nudges.py).

After ``t`` silent seconds (``discord.voice_channel_inactivity_timeout_seconds``) the bot speaks one
short nudge in the call, again at 2t ... (N-1)t, and leaves at N·t
(``discord.voice_channel_inactivity_cycles``). Covers: the nudge/leave timeline; user speech
mid-cycle restarting the whole cycle; a nudge (spoken through the real play path) not counting as
activity; t=0 never leaving or nudging; N=1 leaving at t with no nudge; ``/voice off`` never nudging
or leaving; a nudge skipped (cycle kept) while the bot speaks or someone talks; nudges spoken only,
never posted, never the same twice in a row; the config defaults and the cycles floor.

The timer runs as the adapter's real task (``_reset_voice_timeout``) against a fake clock: a
patched ``asyncio.sleep`` that advances the clock instantly for the timer's long waits.
"""

import asyncio
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig

_real_sleep = asyncio.sleep
GID, CHAT = 111, 555


class _Clock:
    """Instant timer sleeps on a fake clock; ``speech_at`` injects user speech at those times."""

    def __init__(self, adapter):
        self.adapter, self.now, self.speech_at, self.at = adapter, 0.0, [], {}

    async def sleep(self, seconds, *args, **kwargs):
        if seconds >= 1:  # the inactivity timer; shorter waits are playback polling
            end = self.now + seconds
            if self.speech_at and self.speech_at[0] <= end:
                self.now = self.speech_at.pop(0)
                self.adapter._reset_voice_timeout(GID)  # what the listen loop does on user speech
            else:
                self.now = end
            for when in sorted(w for w in self.at if w <= self.now):
                self.at.pop(when)()
        await _real_sleep(0)


class _Mixer:
    """Records what the call hears; ``speech_active`` is the 'bot already speaking' switch."""

    def __init__(self):
        self.closed, self.speech_active, self.heard = False, False, []

    def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
        self.heard.append(pcm.decode())


class _Receiver:
    def __init__(self):
        self.talking = False

    def someone_speaking(self):
        return self.talking

    def pause(self):
        pass

    def resume(self):
        pass


def _make_adapter(tmp_path, *, interval=300, cycles=3, mode="voice_only"):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    clock = _Clock(adapter)
    events = []
    adapter._client = MagicMock()
    channel = adapter._client.get_channel.return_value
    channel.send = AsyncMock(side_effect=lambda text: events.append(("posted", text, clock.now)))
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.is_playing.return_value = False
    mixer, receiver = _Mixer(), _Receiver()
    adapter._voice_clients, adapter._voice_mixers = {GID: vc}, {GID: mixer}
    adapter._voice_receivers, adapter._voice_text_channels = {GID: receiver}, {GID: CHAT}
    adapter._voice_timeout_tasks = {}
    adapter._voice_fx_cfg = {"enabled": True, "speech_gain": 1.0}
    adapter._voice_timeout_seconds, adapter._voice_timeout_cycles = interval, cycles
    adapter._voice_mode_getter = lambda chat_id: mode
    adapter._voice_stt_scope = None
    adapter._on_voice_disconnect = MagicMock()
    adapter.voice_progress_lines = VoiceProgressLines(adapter, adapter_mod._voice_mixer_module)
    adapter._playback_timeout_for_audio = AsyncMock(return_value=5.0)

    async def leave(gid):
        events.append(("leave", clock.now))
    adapter.leave_voice_channel = leave

    async def tts(phrase, audio_path):
        events.append(("nudge", phrase, clock.now))
        path = tmp_path / f"tts_{len(events)}.mp3"
        path.write_text(phrase, encoding="utf-8")
        return {"success": True, "file_path": str(path)}
    adapter._text_to_speech = tts
    return SimpleNamespace(adapter=adapter, clock=clock, events=events, mixer=mixer, receiver=receiver, vc=vc)


@pytest.fixture
def call(tmp_path):
    """An adapter in a mixed call on the fake clock; ``call.make(...)`` builds one with settings."""
    module = SimpleNamespace(decode_to_pcm=lambda path: open(path, "rb").read(), BYTES_PER_MS=192)
    made = []

    def make(**kwargs):
        made.append(_make_adapter(tmp_path, **kwargs))
        return made[-1]
    with patch("plugins.platforms.discord.adapter._voice_mixer_module", return_value=module), \
            patch("asyncio.sleep", new=lambda *a, **k: made[-1].clock.sleep(*a, **k)):
        yield SimpleNamespace(make=make)


async def _run_out(adapter):
    """Wait for the timer to finish, following restarts (each reset arms a fresh task)."""
    while (task := adapter._voice_timeout_tasks.get(GID)) is not None and not task.done():
        await asyncio.wait_for(asyncio.shield(task), 5)


def _timeline(events):
    # Whole seconds: a nudge's real (sub-millisecond here) duration comes off the next wait.
    return [(e[0], round(e[-1])) for e in events]


class TestIdleCycle:
    @pytest.mark.asyncio
    async def test_nudges_at_t_and_2t_then_leaves_at_3t(self, call):
        c = call.make()
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("nudge", 300), ("nudge", 600), ("leave", 900),
                                       ("posted", 900)]
        assert len(c.mixer.heard) == 2  # both nudges were spoken in the call
        c.adapter._on_voice_disconnect.assert_called_once_with(str(CHAT))

    @pytest.mark.asyncio
    async def test_a_spoken_nudge_does_not_restart_the_cycle(self, call):
        # The nudges go through the real play path; if that counted as activity the cycle would
        # restart after every nudge and the bot would never leave.
        c = call.make(interval=60, cycles=4)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events)[:4] == [("nudge", 60), ("nudge", 120), ("nudge", 180), ("leave", 240)]

    @pytest.mark.asyncio
    async def test_user_speech_mid_cycle_restarts_the_whole_cycle(self, call):
        c = call.make()
        c.clock.speech_at = [450]  # after the first nudge, before the second
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events)[:4] == [("nudge", 300), ("nudge", 750), ("nudge", 1050), ("leave", 1350)]

    @pytest.mark.asyncio
    async def test_zero_interval_never_nudges_or_leaves(self, call):
        c = call.make(interval=0)
        c.adapter._reset_voice_timeout(GID)
        await c.adapter._voice_timeout_handler(GID, 0)
        assert GID not in c.adapter._voice_timeout_tasks
        assert c.events == [] and c.mixer.heard == []

    @pytest.mark.asyncio
    async def test_one_cycle_leaves_at_t_with_no_nudge(self, call):
        c = call.make(cycles=1)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("leave", 300), ("posted", 300)]
        assert c.mixer.heard == []

    @pytest.mark.asyncio
    async def test_voice_off_never_nudges_or_leaves(self, call):
        c = call.make(mode="off")
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert c.events == [] and c.mixer.heard == []


class TestNudgeSpeech:
    @pytest.mark.asyncio
    async def test_nudges_are_spoken_not_posted(self, call):
        from agent.i18n import t
        c = call.make()
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        posted = [e[1] for e in c.events if e[0] == "posted"]
        assert posted == [t("platform.discord.voice.left_inactivity")]

    @pytest.mark.asyncio
    async def test_nudge_skipped_while_the_bot_is_speaking_and_the_cycle_keeps_time(self, call):
        c = call.make()
        c.mixer.speech_active = True  # other speech is playing at t
        c.clock.at[600] = lambda: setattr(c.mixer, "speech_active", False)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("nudge", 600), ("leave", 900), ("posted", 900)]

    @pytest.mark.asyncio
    async def test_nudge_skipped_while_someone_is_talking(self, call):
        c = call.make()
        c.receiver.talking = True
        c.clock.at[600] = lambda: setattr(c.receiver, "talking", False)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("nudge", 600), ("leave", 900), ("posted", 900)]

    @pytest.mark.asyncio
    async def test_nudge_dropped_when_someone_starts_talking_during_synthesis(self, call):
        c = call.make()
        synthesize, calls = c.adapter._text_to_speech, []

        async def tts(phrase, audio_path):
            result = await synthesize(phrase, audio_path)
            calls.append(phrase)
            if len(calls) == 1:
                c.receiver.talking = True  # starts talking while the first nudge is synthesized
            return result
        c.adapter._text_to_speech = tts
        c.clock.at[500] = lambda: setattr(c.receiver, "talking", False)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("nudge", 300), ("nudge", 600), ("leave", 900), ("posted", 900)]
        assert len(c.mixer.heard) == 1  # only the 600 s nudge played

    @pytest.mark.asyncio
    async def test_a_failing_busy_probe_does_not_stop_the_leave(self, call):
        c = call.make()
        c.receiver.someone_speaking = MagicMock(side_effect=RuntimeError("receiver gone"))
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        assert _timeline(c.events) == [("leave", 900), ("posted", 900)]
        assert c.mixer.heard == []

    @pytest.mark.asyncio
    async def test_activity_during_synthesis_leaves_no_audio_file(self, call, tmp_path):
        c = call.make()
        gate, started, written = asyncio.Event(), asyncio.Event(), []

        async def tts(phrase, audio_path):
            started.set()
            await gate.wait()  # the TTS thread is still working when activity cancels the timer
            path = tmp_path / f"late_{len(written)}.mp3"
            path.write_text(phrase, encoding="utf-8")
            written.append(path)
            return {"success": True, "file_path": str(path)}
        c.adapter._text_to_speech = tts
        c.adapter._reset_voice_timeout(GID)
        await asyncio.wait_for(started.wait(), 5)
        first = c.adapter._voice_timeout_tasks[GID]
        c.adapter._cancel_voice_timeout(GID)  # what activity does before re-arming
        await asyncio.gather(first, return_exceptions=True)  # the handler swallows the cancel
        gate.set()
        for _ in range(20):
            await _real_sleep(0)
        assert written and not any(p.exists() for p in written)
        assert c.mixer.heard == []

    @pytest.mark.asyncio
    async def test_a_nudge_after_a_reply_is_not_recorded_as_that_persons_reply(self, call, tmp_path):
        # The timer is re-armed inside the reply's speaker scope, so its task inherits the speaker.
        from plugins.platforms.discord.voice import delivery

        class _Clip:
            def delivery(self):
                return (False, 1.0, 1.0)

        class _ClipMixer(_Mixer):
            def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
                super().play_speech(pcm, gain=gain, fade_in_ms=fade_in_ms)
                return _Clip()
        c = call.make(cycles=2)
        c.adapter._voice_mixers = {GID: _ClipMixer()}
        reply = tmp_path / "reply.mp3"
        reply.write_text("the reply", encoding="utf-8")
        with delivery.reply_speaker("42"):
            await c.adapter.play_in_voice_channel(GID, str(reply))
        assert delivery.ledger_for(c.adapter).take(GID, CHAT, "42")  # the reply itself is kept
        await _run_out(c.adapter)
        assert [e[0] for e in c.events][:1] == ["nudge"]
        assert delivery.ledger_for(c.adapter).take(GID, CHAT, "42") is None

    @pytest.mark.asyncio
    async def test_nudges_never_repeat_back_to_back(self, call):
        from plugins.platforms.discord.voice.idle_nudges import NUDGES
        assert {"Still there?", "Anybody here?", "I feel ghosted."} <= set(NUDGES)
        c = call.make(interval=10, cycles=41)
        c.adapter._reset_voice_timeout(GID)
        await _run_out(c.adapter)
        spoken = [e[1] for e in c.events if e[0] == "nudge"]
        assert len(spoken) == 40 and set(spoken) <= set(NUDGES)
        assert all(a != b for a, b in pairwise(spoken))
        assert c.mixer.heard == spoken


class TestConfig:
    @staticmethod
    def _adapter(discord_cfg):
        from plugins.platforms.discord.adapter import DiscordAdapter
        with patch("hermes_cli.config.read_raw_config", return_value={"discord": discord_cfg}):
            return DiscordAdapter(PlatformConfig(enabled=True, token="x"))

    def test_defaults_are_five_minutes_and_three_cycles(self):
        adapter = self._adapter({})
        assert (adapter._voice_timeout_seconds, adapter._voice_timeout_cycles) == (300, 3)

    @pytest.mark.parametrize("raw, expected", [(5, 5), (1, 1), (0, 1), (-2, 1)])
    def test_cycles_are_read_with_a_floor_of_one(self, raw, expected):
        assert self._adapter({"voice_channel_inactivity_cycles": raw})._voice_timeout_cycles == expected
