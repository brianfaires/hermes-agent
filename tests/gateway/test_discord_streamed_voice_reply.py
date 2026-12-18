"""A Discord voice-call reply starts speaking on its first sentence instead of after the whole
reply synthesized: the reply is cut into sentence clips (``plan_reply_clips``), synthesized in order
and handed to the adapter as they land.

Covers the clip plan; the speak path's fallbacks (one sentence, first clip failing, not in a call,
a spoken summary standing in); a later clip failing without a restart; the profile secret scope per
clip (#145151); and the reply text still following the audio. Mixer playback itself (gapless order,
underrun, stop/leave/cancel, no ack between sentences) is in ``test_discord_voice_mixer_stream.py``.
"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms import base_auto_tts
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, build_session_key
from speech.synthesis.streaming import plan_reply_clips


# ── clip plan ──────────────────────────────────────────────────────────────────────────────────

class TestPlanReplyClips:
    def test_first_sentence_alone_then_packed_whole_sentences(self):
        reply = ("The deploy finished cleanly. " + "Every check passed on the first run today. " * 3
                 + "Logs are in the usual place for review. " * 8)
        clips = plan_reply_clips(reply)
        assert clips[0] == "The deploy finished cleanly."
        assert len(clips[1]) <= 150 and all(len(c) <= 300 for c in clips[2:])
        # Nothing lost, nothing reordered, no sentence cut.
        assert " ".join(clips).split() == reply.split()
        assert all(c.endswith(".") for c in clips)

    def test_short_fragment_merges_forward(self):
        assert plan_reply_clips("Done. The file is saved in your notes folder.")[0] == \
            "Done. The file is saved in your notes folder."

    def test_one_sentence_is_one_clip_and_long_sentence_is_never_split(self):
        assert plan_reply_clips("Just one sentence here, nothing more.") == ["Just one sentence here, nothing more."]
        long = "word " * 120 + "end."
        assert plan_reply_clips("First sentence is here. " + long) == ["First sentence is here.", long.strip()]
        assert plan_reply_clips("   ") == []


class TestStreamsTtsForChat:
    def test_only_a_connected_mixed_call_bound_to_the_chat(self):
        from plugins.platforms.discord.adapter import DiscordAdapter
        adapter = object.__new__(DiscordAdapter)
        vc = MagicMock()
        vc.is_connected.return_value = True
        adapter._voice_clients, adapter._voice_text_channels, adapter._voice_mixers = {}, {}, {}
        assert not adapter.streams_tts_for_chat("555")
        adapter._voice_clients[111], adapter._voice_text_channels[111] = vc, 555
        assert not adapter.streams_tts_for_chat("555")  # connected, but no mixer: one-shot playback
        adapter._voice_mixers[111] = MagicMock()
        assert adapter.streams_tts_for_chat("555")
        assert not adapter.streams_tts_for_chat("999")
        vc.is_connected.return_value = False
        assert not adapter.streams_tts_for_chat("555")


# ── base speak path ────────────────────────────────────────────────────────────────────────────

_REPLY = ("The deploy finished cleanly. Every check passed on the first run. "
          "Logs are in the usual place. I also cleaned up the old branch.")


def _fake_tts(calls, fail=(), fail_once=()):
    def fake(*, text, output_path=None):
        calls.append(text)
        if text in fail or (text in fail_once and calls.count(text) == 1):
            return json.dumps({"success": False, "error": "provider down"})
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"ID3")
        return json.dumps({"success": True, "file_path": output_path})
    return fake


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch):
    monkeypatch.setattr(base_auto_tts, "_CLIP_RETRY_PAUSE_SECONDS", 0)


def _streaming_adapter(platform=Platform.DISCORD):
    played = []

    async def play_tts_clips(chat_id, clips, **_kw):
        async for path in clips:
            assert os.path.isfile(path)
            played.append(path)
        return SendResult(success=bool(played))

    adapter = SimpleNamespace(name="Discord", platform=platform, gateway_runner=None,
                              prepare_tts_text=lambda text: text,
                              streams_tts_for_chat=lambda _chat: True, play_tts_clips=play_tts_clips)
    return adapter, played


def _voice_event(platform=Platform.DISCORD):
    return MessageEvent(text="hi", message_type=MessageType.VOICE, message_id="v1",
                        source=SessionSource(platform=platform, chat_id="555", chat_type="group"))


class TestSpeakStreamed:
    @pytest.mark.asyncio
    async def test_clips_synthesize_in_order_and_files_are_removed(self):
        adapter, played = _streaming_adapter()
        calls, delivered = [], []
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls)):
            spoken = await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, delivered.append)
        assert spoken is True and len(delivered) == 1
        assert calls == plan_reply_clips(_REPLY) and len(calls) >= 2
        assert len(played) == len(calls) and not any(os.path.exists(p) for p in played)

    @pytest.mark.asyncio
    async def test_falls_back_to_the_whole_reply(self):
        adapter, played = _streaming_adapter()
        first = plan_reply_clips(_REPLY)[0]
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts([], fail={first})):
            # First clip failed: nothing audible, so the caller synthesizes the whole reply.
            assert await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, print) is None
            # One sentence: the whole-file request is the same request.
            assert await base_auto_tts.speak_streamed(
                adapter, _voice_event(), "Only one sentence in this reply.", print) is None
        assert played == []
        adapter.streams_tts_for_chat = lambda _chat: False  # not in a call
        assert await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, print) is None

    @pytest.mark.asyncio
    async def test_a_later_clip_failing_ends_the_reply_without_restarting(self):
        adapter, played = _streaming_adapter()
        clips = plan_reply_clips(_REPLY)
        calls = []
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls, fail={clips[1]})):
            assert await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, print) is True
        assert len(played) == 1 and calls.count(clips[0]) == 1

    @pytest.mark.asyncio
    async def test_a_failed_clip_stops_the_clips_not_yet_started_and_cleans_up(self):
        """Clips after a failure are never synthesized (no characters billed for audio nobody
        hears); the ones already in flight finish in the background and their files are removed."""
        import threading
        from tests.waiting import async_wait_until
        reply = " ".join(f"Sentence number {n} of this fairly long spoken reply." for n in range(1, 25))
        clips = plan_reply_clips(reply)
        assert len(clips) >= 6
        release, calls, written = threading.Event(), [], []
        base = _fake_tts(calls, fail={clips[1]})

        def fake(*, text, output_path=None):
            if text in clips[2:]:
                release.wait(10)  # still synthesizing when the reply ends
            written.append(output_path)
            return base(text=text, output_path=output_path)

        adapter, played = _streaming_adapter()
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=fake):
            assert await base_auto_tts.speak_streamed(adapter, _voice_event(), reply, print) is True
            release.set()
            await async_wait_until(lambda: not base_auto_tts._ORPHANED_CLIPS, what="in-flight clips settled")
        assert len(played) == 1
        assert not set(calls) & set(clips[4:])  # at most the two clips already in flight ran
        assert not any(os.path.exists(p) for p in written)

    @pytest.mark.asyncio
    async def test_a_refused_clip_request_is_retried_once(self):
        """A provider refusal (e.g. its concurrency cap) must not cut the reply short."""
        adapter, played = _streaming_adapter()
        clips = plan_reply_clips(_REPLY)
        calls = []
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts(calls, fail_once={clips[1]})):
            assert await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, print) is True
        assert len(played) == len(clips) and calls.count(clips[1]) == 2

    @pytest.mark.asyncio
    async def test_each_clip_synthesizes_in_the_routed_profile_scope(self, tmp_path, monkeypatch):
        """#145151: synthesis runs after the handler's scope reset; every clip re-enters it."""
        from agent import secret_scope
        from gateway.run import GatewayRunner
        profile_home = tmp_path / "profiles" / "coder"
        profile_home.mkdir(parents=True)
        (profile_home / ".env").write_text("PROBE_TTS_BASE_URL=http://coder-tts.local/v1\n", encoding="utf-8")
        monkeypatch.setenv("PROBE_TTS_BASE_URL", "http://launch-profile.local/v1")
        secret_scope.set_multiplex_active(True)
        runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True),
                                 _resolve_profile_home_for_source=lambda _source: profile_home)
        for name in ("_profile_scope_key_for_source", "_async_profile_scope_for_source"):
            setattr(runner, name, getattr(GatewayRunner, name).__get__(runner))
        adapter, _played = _streaming_adapter()
        adapter.gateway_runner = runner
        seen, calls = [], []
        tts = _fake_tts(calls)

        def scoped_tts(*, text, output_path=None):
            from hermes_cli.config import get_env_value
            seen.append(get_env_value("PROBE_TTS_BASE_URL"))
            return tts(text=text, output_path=output_path)

        try:
            with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                    patch("tools.tts_tool.text_to_speech_tool", side_effect=scoped_tts):
                assert await base_auto_tts.speak_streamed(adapter, _voice_event(), _REPLY, print) is True
        finally:
            secret_scope.set_multiplex_active(False)
        assert seen == ["http://coder-tts.local/v1"] * len(calls)


class _DiscordLike(BasePlatformAdapter):
    """A base adapter on Discord with the streaming probe: the real reply sender drives it."""

    def __init__(self, order):
        super().__init__(PlatformConfig(enabled=True, token="fake-token"), Platform.DISCORD)
        self.order = order

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.order.append(("text", content))
        return SendResult(success=True, message_id="1")

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id: str, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}

    def streams_tts_for_chat(self, chat_id):
        return True

    async def play_tts_clips(self, chat_id, clips, **_kw):
        async for path in clips:
            self.order.append(("clip", Path(path).suffix))
        return SendResult(success=True)


class TestReplySender:
    @pytest.mark.asyncio
    async def test_audio_still_finishes_before_the_reply_text(self):
        order = []
        adapter = _DiscordLike(order)
        adapter._should_auto_tts_for_chat = lambda _chat_id: True
        adapter.play_tts = AsyncMock(return_value=SendResult(success=True))
        adapter.set_message_handler(lambda _event: asyncio.sleep(0, result=_REPLY))
        event = _voice_event()
        with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool", side_effect=_fake_tts([])):
            await adapter._process_message_background(event, build_session_key(event.source))
        kinds = [kind for kind, _ in order]
        assert kinds == ["clip"] * len(plan_reply_clips(_REPLY)) + ["text"]
        adapter.play_tts.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_spoken_summary_still_replaces_the_full_read(self):
        order = []
        adapter = _DiscordLike(order)
        adapter._should_auto_tts_for_chat = lambda _chat_id: True
        adapter.set_message_handler(lambda _event: asyncio.sleep(0, result=_REPLY))
        event = _voice_event()
        with patch.object(base_auto_tts, "summary_replaces_auto_tts", return_value=True), \
                patch("tools.tts_tool.text_to_speech_tool") as tts:
            await adapter._process_message_background(event, build_session_key(event.source))
        tts.assert_not_called()
        assert [kind for kind, _ in order] == ["text"]
