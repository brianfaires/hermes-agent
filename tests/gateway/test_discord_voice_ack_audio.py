"""Instant acknowledgements in a Discord call (``voice/ack_audio.py``): joining synthesizes every
ack phrase once per voice and keeps the audio, so later acks and calls make no TTS request."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from tests.waiting import async_wait_until

GID = 111


class _Clip:
    def delivery(self):
        return False, 0.5, 0.5


class _Mixer:
    """Plays a clip instantly; records what was spoken."""

    def __init__(self):
        self.spoken, self.closed, self.speech_active = [], False, False

    def play_speech(self, pcm, *, gain=None, fade_in_ms=40):
        self.spoken.append(pcm)
        return _Clip()

    def stop_speech(self):
        pass

    def set_speech_level(self, level):
        pass


@pytest.fixture
def call(tmp_path):
    from plugins.platforms.discord import adapter as adapter_mod
    from plugins.platforms.discord.voice.progress_lines import VoiceProgressLines
    from plugins.platforms.discord.voice.receiver import VoiceReceiver
    adapter = object.__new__(adapter_mod.DiscordAdapter)
    adapter.platform, adapter.config = Platform.DISCORD, PlatformConfig(enabled=True, extra={})
    adapter._client, adapter.gateway_runner = MagicMock(), None
    adapter._voice_fx_cfg = {"enabled": True, "ack_enabled": True, "ack_phrases": ["On it.", "One moment."]}
    adapter._voice_text_channels, adapter._voice_timeout_tasks = {GID: 555}, {}
    adapter._reset_voice_timeout = adapter._cancel_voice_timeout = MagicMock()
    adapter._voice_receivers, adapter._voice_mixers = {GID: VoiceReceiver(MagicMock())}, {GID: _Mixer()}
    module = SimpleNamespace(decode_to_pcm=lambda path: Path(path).read_bytes(), BYTES_PER_MS=192)
    adapter.voice_progress_lines = VoiceProgressLines(adapter, lambda: module)
    tts = []

    async def fake_tts(phrase, audio_path):
        tts.append(phrase)
        Path(audio_path).write_bytes(phrase.encode() * 100)
        return {"success": True, "file_path": audio_path}

    adapter._text_to_speech = fake_tts
    with patch.object(adapter_mod, "_voice_mixer_module", return_value=module):
        yield adapter, tts


@pytest.mark.asyncio
async def test_join_synthesizes_each_phrase_once_and_later_acks_make_no_tts_call(call):
    adapter, tts = call
    await adapter._voice_call_joined(GID)
    await async_wait_until(lambda: sorted(tts) == ["On it.", "One moment."], what="acks synthesized at join")
    for _ in range(2):
        assert await adapter.play_ack_in_voice(GID, "On it.")
    assert sorted(tts) == ["On it.", "One moment."]  # nothing synthesized again
    assert adapter._voice_mixers[GID].spoken == [b"On it." * 100] * 2
    # A phrase first met mid-call is synthesized once, then kept.
    assert await adapter.play_ack_in_voice(GID, "Checking the build.")
    assert await adapter.play_ack_in_voice(GID, "Checking the build.")
    assert tts.count("Checking the build.") == 1
    # Leaving drops the audio in memory; the clip files stay, so the next call buys nothing.
    adapter._forget_voice_call(GID)
    await adapter._voice_call_joined(GID)
    assert await adapter.play_ack_in_voice(GID, "On it.")
    assert await adapter.play_ack_in_voice(GID, "Checking the build.")
    assert len(tts) == 3
    assert adapter._voice_mixers[GID].spoken[-2:] == [b"On it." * 100, b"Checking the build." * 100]


@pytest.mark.asyncio
async def test_a_changed_voice_makes_new_clips(call):
    from hermes_constants import get_hermes_home
    adapter, tts = call
    adapter._voice_fx_cfg["ack_phrases"] = ["On it."]
    for voice, bought in (("a", 1), ("a", 1), ("b", 2)):
        (get_hermes_home() / "config.yaml").write_text(json.dumps({"tts": {"elevenlabs": {"voice_id": voice}}}))
        adapter._forget_voice_call(GID)
        await adapter._voice_call_joined(GID)
        assert await adapter.play_ack_in_voice(GID, "On it.")
        assert len(tts) == bought


@pytest.mark.asyncio
async def test_a_failed_synthesis_is_not_kept(call):
    adapter, tts = call
    adapter._voice_fx_cfg["ack_phrases"] = ["On it."]
    real = adapter._text_to_speech
    fail = [True]

    async def flaky(phrase, audio_path):
        if fail[0]:
            tts.append(phrase)
            return {"success": False, "error": "provider down"}
        return await real(phrase, audio_path)

    adapter._text_to_speech = flaky
    await adapter._voice_call_joined(GID)
    await async_wait_until(lambda: tts == ["On it."], what="warm attempt")
    assert not await adapter.play_ack_in_voice(GID, "On it.")  # still failing: nothing to play
    fail[0] = False
    tried = len(tts)
    assert await adapter.play_ack_in_voice(GID, "On it.")  # the failure was not kept: tried again
    assert await adapter.play_ack_in_voice(GID, "On it.")
    assert len(tts) == tried + 1  # and the success was


def test_call_phrases_cover_tool_call_acks_and_enabled_events():
    from plugins.platforms.discord.voice_acknowledgements import call_phrases
    cfg = {"ack_enabled": True, "ack_phrases": ["On it."], "phrase_catalog": {
        "join": [("Hey, I'm here.", 1.0, ["*"], []), ("[name] here.", 1.0, ["*"], [])]}}
    assert call_phrases(cfg, ["Default."]) == ["On it."]  # event acks off: tool-call only
    cfg["event_acks_enabled"] = True
    phrases = call_phrases(cfg, ["Default."])
    assert phrases[0] == "On it." and "Hey, I'm here." in phrases and "[name] here." not in phrases
    assert call_phrases({"ack_enabled": False, "ack_phrases": ["On it."]}) == []
    assert json.dumps(phrases)  # plain strings
