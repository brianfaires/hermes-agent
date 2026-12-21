"""Discord voice mixer lifecycle: an idle mixer stops sending frames, and leaving voice ends a
reply's pending mixer playback.

Regression (idle): with ``discord.voice_fx.ambient_enabled: false`` the continuous mixer kept feeding
silent frames to discord.py's player, which holds the speaking state for as long as it sends, so
after a startup autojoin the bot looked like it was talking while idle.

Regression (leave): the bot auto-left voice, but ``play_in_voice_channel`` kept polling
``mixer.speech_active`` until its playback timeout, because the mixer's cleanup cleared the speech
queue without clearing the flag; the text reply behind that playback was held long after the bot left.

These cases avoid numpy (an optional extra), so they run wherever the Discord adapter imports.
"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm

from tests.waiting import async_wait_until

# One minute of speech: nothing drains the mixer in the leave tests, so it never ends on its own.
_LONG_SPEECH = b"\x01\x00" * (vm.FRAME_SIZE // 2) * 3000


class _Player:
    """discord.py's player as the mixer drives it: paused means no reads and no frames sent."""

    def __init__(self):
        self.paused = False
        self.calls = []

    def pause(self):
        self.paused = True
        self.calls.append("pause")

    def resume(self):
        self.paused = False
        self.calls.append("resume")


def _bound_mixer():
    mx, player = vm.VoiceMixer(), _Player()
    mx.bind_player(player.pause, player.resume)
    return mx, player


# -- Idle pause ---------------------------------------------------------------------------------

def test_idle_mixer_pauses_its_player_once():
    mx, player = _bound_mixer()
    assert mx.read() == vm.SILENCE_FRAME
    assert player.paused and player.calls == ["pause"]


def test_speech_resumes_a_paused_player():
    mx, player = _bound_mixer()
    mx.read()
    mx.play_speech(b"\x01\x00" * (vm.FRAME_SIZE // 2))
    assert not player.paused and player.calls == ["pause", "resume"]
    mx.play_speech(b"\x01\x00" * (vm.FRAME_SIZE // 2))  # already running: no extra resume
    assert player.calls == ["pause", "resume"]


def test_an_ambient_bed_resumes_a_paused_player():
    mx, player = _bound_mixer()
    mx.read()
    mx.set_ambient(b"\x01\x00" * (vm.FRAME_SIZE // 2))
    assert not player.paused and player.calls == ["pause", "resume"]


def test_an_attached_speech_stream_keeps_the_player_running_until_it_ends():
    """Upstream's streamed speech child (Grok Voice) starves between sentences: ``read`` gets no
    frame from it, yet it stays attached and its next ``feed`` must be heard. Its ``feed`` cannot
    wake a paused player, so the mixer pauses only once no stream is attached."""
    mx, player = _bound_mixer()
    mx.read()
    assert player.paused
    child = vm.StreamSpeechChild("grok")
    mx.attach_speech_stream(child)
    assert not player.paused  # attaching wakes the player
    for _ in range(5):  # starving between sentences: silence, but no pause
        assert mx.read() == vm.SILENCE_FRAME
    assert player.calls == ["pause", "resume"]
    child.end()  # the stream finished and drained: the next read drops it and goes idle
    assert mx.read() == vm.SILENCE_FRAME
    assert player.paused and player.calls == ["pause", "resume", "pause"]


@pytest.mark.asyncio
async def test_join_without_ambient_leaves_the_bot_silent_until_speech():
    """The join path (startup autojoin included) installs the mixer on the voice client; with no
    ambient bed its first read must pause the player it started."""
    from gateway.config import Platform, PlatformConfig
    from plugins.platforms.discord.adapter import DiscordAdapter

    adapter = object.__new__(DiscordAdapter)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._voice_mixers = {}
    adapter._ambient_pcm_cache = None
    adapter._voice_fx_cfg = {"enabled": True, "ambient_enabled": False}
    player = _Player()
    vc = MagicMock()
    vc.is_playing.return_value = False
    vc.is_paused.return_value = False
    vc.pause.side_effect = player.pause
    vc.resume.side_effect = player.resume

    await adapter._install_voice_mixer(111, vc)

    (source,), _ = vc.play.call_args
    mixer = adapter._voice_mixers[111]
    assert source is mixer
    assert source.read() == vm.SILENCE_FRAME
    assert player.paused
    mixer.play_speech(b"\x01\x00" * (vm.FRAME_SIZE // 2))
    assert not player.paused


# -- Leaving voice ends pending playback -------------------------------------------------------

def test_cleanup_ends_speech():
    """discord.py calls ``cleanup`` when the player stops (``vc.stop`` / disconnect)."""
    mx = vm.VoiceMixer()
    mx.play_speech(_LONG_SPEECH)
    assert mx.speech_active
    mx.cleanup()
    assert not mx.speech_active and mx.closed


def test_speech_queued_after_close_is_dropped():
    """A reply that finished decoding just after the leave must not re-arm the drain wait."""
    mx = vm.VoiceMixer()
    mx.cleanup()
    mx.play_speech(_LONG_SPEECH)
    assert not mx.speech_active


def _adapter(vc, mixer):
    from gateway.config import Platform, PlatformConfig
    from plugins.platforms.discord.adapter import DiscordAdapter

    adapter = object.__new__(DiscordAdapter)
    from plugins.platforms.discord.adapter import _voice_mixer_module
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    adapter.voice_progress_lines = VoiceProgressLines(adapter, _voice_mixer_module)
    adapter.platform = Platform.DISCORD
    adapter.config = PlatformConfig(enabled=True, extra={})
    adapter._client = MagicMock()
    adapter._voice_clients = {111: vc}
    adapter._voice_mixers = {111: mixer}
    adapter._voice_locks = {}
    adapter._voice_text_channels = {}
    adapter._voice_sources = {}
    adapter._voice_timeout_tasks = {}
    adapter._voice_receivers = {}
    adapter._voice_listen_tasks = {}
    adapter._voice_fx_cfg = {"enabled": True, "ambient_enabled": False, "speech_gain": 1.0}
    adapter._reset_voice_timeout = MagicMock()
    adapter._cancel_voice_timeout = MagicMock()
    adapter._playback_timeout_for_audio = AsyncMock(return_value=30.0)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("player_cleans_up", [True, False], ids=["player-cleanup", "no-player-cleanup"])
async def test_leave_during_playback_returns_promptly(player_cleans_up):
    """Auto-leave (or any leave) while a reply is playing ends the playback wait at once, whether
    or not discord.py's player gets to call the mixer's cleanup."""
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.is_playing.return_value = True
    mixer = vm.VoiceMixer()
    if player_cleans_up:
        vc.stop.side_effect = mixer.cleanup

    async def _disconnect(*_args, **_kwargs):
        vc.is_connected.return_value = False

    vc.disconnect.side_effect = _disconnect
    adapter = _adapter(vc, mixer)

    with patch.object(vm, "decode_to_pcm", return_value=_LONG_SPEECH):
        play = asyncio.ensure_future(adapter.play_in_voice_channel(111, "/tmp/reply.mp3"))
        await async_wait_until(lambda: mixer.speech_active, what="speech queued on the mixer")
        await adapter.leave_voice_channel(111)
        assert await asyncio.wait_for(play, timeout=5.0) is True

    assert not mixer.speech_active
    vc.disconnect.assert_called_once()


@pytest.mark.asyncio
async def test_playback_ends_before_pending_voice_input_is_processed():
    """The leave still transcribes captured speech before disconnecting; the reply must not wait
    behind that STT."""
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.disconnect = AsyncMock()
    mixer = vm.VoiceMixer()
    adapter = _adapter(vc, mixer)
    receiver = MagicMock()
    receiver.flush_pending.return_value = [(42, b"pcm")]
    adapter._voice_receivers[111] = receiver
    adapter._is_allowed_user = MagicMock(return_value=True)
    stt_may_finish = asyncio.Event()

    async def _slow_stt(_guild_id, _user_id, _pcm, _captured_for):
        await stt_may_finish.wait()

    with patch.object(vm, "decode_to_pcm", return_value=_LONG_SPEECH), \
            patch.object(adapter, "_process_voice_input", _slow_stt):
        play = asyncio.ensure_future(adapter.play_in_voice_channel(111, "/tmp/reply.mp3"))
        await async_wait_until(lambda: mixer.speech_active, what="speech queued on the mixer")
        leave = asyncio.ensure_future(adapter.leave_voice_channel(111))
        assert await asyncio.wait_for(play, timeout=5.0) is True
        assert not leave.done()
        stt_may_finish.set()
        await asyncio.wait_for(leave, timeout=5.0)
    assert 111 not in adapter._voice_mixers


# -- A paused (idle) player is stopped before anything new plays --------------------------------

def _paused_vc(calls):
    vc = MagicMock()
    vc.is_connected.return_value = True
    vc.is_playing.return_value = False
    vc.is_paused.return_value = True  # the previous mixer idled and parked its player
    vc.stop.side_effect = lambda: calls.append("stop")
    return vc


@pytest.mark.asyncio
async def test_reinstalling_the_mixer_stops_a_paused_player_first():
    """A rejoin installs a fresh mixer on a client whose old mixer idled: ``vc.play`` on a paused
    client would leave the old player thread parked forever."""
    calls = []
    vc = _paused_vc(calls)
    vc.play.side_effect = lambda *_a, **_k: calls.append("play")
    adapter = _adapter(vc, None)
    adapter._voice_mixers = {}
    adapter._ambient_pcm_cache = None

    await adapter._install_voice_mixer(111, vc)

    assert calls == ["stop", "play"]


@pytest.mark.asyncio
async def test_legacy_playback_stops_a_paused_player_first():
    """Without a mixer the one-shot path plays its own source; a paused leftover player is stopped
    first, as a playing one already was."""
    from plugins.platforms.discord import adapter as native

    calls = []
    vc = _paused_vc(calls)

    def _play(_source, *, after):
        calls.append("play")
        after(None)
    vc.play.side_effect = _play
    adapter = _adapter(vc, None)
    adapter._voice_mixers = {}

    with patch.object(native.discord, "FFmpegPCMAudio"), patch.object(native.discord, "PCMVolumeTransformer"), \
            patch.object(native, "resolve_ffmpeg_executable", return_value="ffmpeg"):
        assert await adapter.play_in_voice_channel(111, "/tmp/reply.mp3") is True

    assert calls == ["stop", "play"]
