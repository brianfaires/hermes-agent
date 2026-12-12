"""An idle Discord voice mixer stops sending frames so the bot's speaking indicator clears.

Regression: with ``discord.voice_fx.ambient_enabled: false`` the continuous mixer kept feeding
silent frames to discord.py's player, which holds the speaking state for as long as it sends, so
after a startup autojoin the bot looked like it was talking while idle. These cases avoid numpy
(an optional extra), so they run wherever the Discord adapter imports.
"""

import os
import sys
from unittest.mock import MagicMock

import pytest

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm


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


def test_idle_mixer_pauses_its_player_once():
    mx, player = vm.VoiceMixer(), _Player()
    mx.bind_player(player.pause, player.resume)
    assert mx.read() == vm.SILENCE_FRAME
    assert player.paused and player.calls == ["pause"]


def test_speech_resumes_a_paused_player():
    mx, player = vm.VoiceMixer(), _Player()
    mx.bind_player(player.pause, player.resume)
    mx.read()
    mx.play_speech(b"\x01\x00" * (vm.FRAME_SIZE // 2))
    assert not player.paused and player.calls == ["pause", "resume"]
    mx.play_speech(b"\x01\x00" * (vm.FRAME_SIZE // 2))  # already running: no extra resume
    assert player.calls == ["pause", "resume"]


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
