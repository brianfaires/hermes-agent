"""Leaving voice mid-reply aborts the mixer's pending speech playback right away.

Regression: on 2026-12-11 the bot auto-left voice 3 s after Brian did, but
``play_in_voice_channel`` kept polling ``mixer.speech_active`` until its 149.8 s playback timeout,
because the mixer's cleanup cleared the speech queue without clearing the flag. The text reply
behind that playback was held about 83 s after the bot had left. These cases avoid numpy (an
optional extra), so they run wherever the Discord adapter imports.
"""

import asyncio
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_DISCORD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "plugins", "platforms", "discord",
)
if _DISCORD_DIR not in sys.path:
    sys.path.insert(0, _DISCORD_DIR)

import voice_mixer as vm

from tests.waiting import async_wait_until

# One minute of speech: nothing drains the mixer in these tests, so it never ends on its own.
_LONG_SPEECH = b"\x01\x00" * (vm.FRAME_SIZE // 2) * 3000


def test_cleanup_ends_speech():
    """discord.py calls ``cleanup`` when the player stops (``vc.stop`` / disconnect)."""
    mx = vm.VoiceMixer()
    mx.play_speech(_LONG_SPEECH)
    assert mx.speech_active
    mx.cleanup()
    assert not mx.speech_active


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

    async def _long_timeout(_path):
        return 30.0

    adapter._playback_timeout_for_audio = _long_timeout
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
