"""A finished line or reply spoken in a Discord call while the provider is still making its audio
(``gateway/voice_line_stream.py``, ``voice_reply._speak_as_made``): approval requests, progress lines
and command replies. The provider is a fake whose second half waits for the test.
"""

import asyncio
import threading
from array import array
from types import SimpleNamespace

import pytest

from gateway import voice_approval, voice_reply
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.discord_voice_call_fakes import CHAT, GID, MODULE, SPEAKER, call
from tests.waiting import async_wait_until

LINE = "I need your approval. The command deletes the old log folder."
SOURCE = SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), chat_type="group", user_id=SPEAKER)


class Voice:
    """24 kHz mono: 0.3 s at once, then 0.3 s more once ``more`` is set (or a failure)."""

    sample_rate, channels, sample_width = 24000, 1, 2

    def __init__(self, fails=False):
        self.fails, self.more, self.asked = fails, threading.Event(), []

    def stream(self, text):
        self.asked.append(text)
        half = array("h", [500] * 7200).tobytes()
        yield half
        assert self.more.wait(10)
        if self.fails:
            raise RuntimeError("provider down")
        yield half


@pytest.fixture
def in_call(monkeypatch):
    def start(voice, **kwargs):
        adapter, _receiver, mixer = call(**kwargs)
        monkeypatch.setattr("speech.synthesis.streaming.resolve_streaming_provider", lambda cfg, preferred=None: voice)
        monkeypatch.setattr("tools.tts_tool._load_tts_config", dict)
        monkeypatch.setattr("tools.tts_tool.check_tts_requirements", lambda: False)  # no file to fall back on
        monkeypatch.setattr(voice_approval, "_RETRY_SECONDS", 0)
        monkeypatch.setattr(voice_approval, "_MAX_ATTEMPTS", 1)
        adapter.voice_progress_lines._voice_mixer = lambda: MODULE
        return adapter, mixer
    return start


def _ask(adapter):
    runner = SimpleNamespace(_voice_ack_guild_for=lambda _s: GID, _delivery_adapter_for=lambda _s: adapter)
    return asyncio.ensure_future(voice_approval._speak(runner, SOURCE, LINE, lambda: True))


@pytest.mark.asyncio
async def test_an_approval_request_is_heard_before_all_of_it_is_synthesized(in_call):
    voice = Voice()
    adapter, mixer = in_call(voice)
    asked = _ask(adapter)
    await async_wait_until(lambda: mixer.speech_active, what="the request playing")
    assert not voice.more.is_set() and not asked.done()
    voice.more.set()
    assert await asyncio.wait_for(asked, 10) is True
    assert voice.asked == [LINE] and len(mixer.children) == 1
    assert mixer.children[0].queued > 0.59  # both halves
    assert "HEARD in full" in adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)


@pytest.mark.asyncio
async def test_a_request_whose_end_was_never_synthesized_was_not_heard(in_call):
    """Else a "yes" would grant a command the call heard half of."""
    voice = Voice(fails=True)
    adapter, mixer = in_call(voice)
    asked = _ask(adapter)
    await async_wait_until(lambda: mixer.speech_active, what="the request playing")
    voice.more.set()
    assert await asyncio.wait_for(asked, 10) is False
    notice = adapter.take_voice_delivery_notice(GID, CHAT, SPEAKER)
    assert "CUT OFF" in notice and "could not be synthesized" in notice


@pytest.mark.asyncio
async def test_a_command_reply_is_heard_before_all_of_it_is_synthesized(in_call):
    voice = Voice()
    adapter, mixer = in_call(voice)
    event = MessageEvent(source=SOURCE, text="/status", message_type=MessageType.VOICE, message_id="m1")
    delivered = []
    reply = asyncio.ensure_future(voice_reply.speak_streamed(adapter, event, "The new session is ready.", delivered.append))
    await async_wait_until(lambda: mixer.speech_active, what="the reply playing")
    assert not reply.done()
    voice.more.set()
    assert await asyncio.wait_for(reply, 10) is True
    assert len(delivered) == 1 and delivered[0].success
    await async_wait_until(lambda: not mixer.speech_active, what="the reply played out")
    assert voice.asked == ["The new session is ready."]


@pytest.mark.asyncio
async def test_a_cancelled_command_reply_goes_quiet(in_call):
    voice = Voice()
    adapter, mixer = in_call(voice)
    event = MessageEvent(source=SOURCE, text="/status", message_type=MessageType.VOICE, message_id="m1")
    reply = asyncio.ensure_future(voice_reply.speak_streamed(adapter, event, "The new session is ready.", print))
    await async_wait_until(lambda: mixer.speech_active, what="the reply playing")
    reply.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reply
    await async_wait_until(lambda: not mixer.speech_active, what="its speech stopped")
    voice.more.set()


@pytest.mark.asyncio
async def test_with_streamed_speech_off_nothing_is_streamed(in_call):
    voice = Voice()
    adapter, mixer = in_call(voice, streamed=False)
    assert await asyncio.wait_for(_ask(adapter), 10) is False  # its file could not be made either
    assert voice.asked == [] and mixer.children == []
