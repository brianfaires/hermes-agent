"""A slash command said in a voice call is answered aloud with one short line, not its whole chat
notice: "new session" (an alias for ``/new``) read the reset banner (model, provider, context, a
tip) as 16 s of speech on 2026-12-21. The full reply still posts to the chat. A reply an agent turn
wrote for a command, and ``/voice repeat``, are still spoken in full."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, EphemeralReply, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_agent_cache import GatewayAgentCacheMixin
from gateway.session import SessionSource, build_session_key
from gateway.voice_call import GatewayVoiceCallMixin

BANNER = ("✨ Session reset! Starting fresh.\n\n◆ Model: `claude-sonnet-5-5` via **Anthropic**\n"
          "◆ Context: 1,000,000 tokens\n✦ Tip: use /resume to go back to an earlier session.")
LAST_REPLY = "The build passed on the second try.\n\nThe flaky test was the journey FIFO one; I reran it."


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="fake-token"), Platform.DISCORD)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(content)
        return SendResult(success=True, message_id="1")

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


def _event(text: str, message_type=MessageType.VOICE) -> MessageEvent:
    return MessageEvent(text=text, message_type=message_type, message_id="voice-1",
                        source=SessionSource(platform=Platform.DISCORD, chat_id="10", chat_type="group",
                                             user_id="42"))


async def _deliver(event: MessageEvent, handler):
    """One reply through the adapter's send path; returns (adapter, what TTS was asked to say)."""
    adapter = _Adapter()

    async def hold(*_args, **_kwargs):
        await asyncio.Event().wait()

    adapter._keep_typing = hold
    adapter._should_auto_tts_for_chat = lambda _chat_id: True
    adapter.play_tts = AsyncMock(return_value=SendResult(success=True, message_id="tts-1"))
    adapter.set_message_handler(lambda e: handler(adapter, e))
    said = []

    def fake_tts(*, text, output_path=None):
        said.append(text)
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"mp3")
        return json.dumps({"success": True, "file_path": output_path})

    with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
            patch("tools.tts_tool.text_to_speech_tool", side_effect=fake_tts):
        await adapter._process_message_background(event, build_session_key(event.source))
    return adapter, said


@pytest.mark.asyncio
async def test_a_spoken_command_reply_is_said_as_one_short_line_and_posted_in_full():
    async def reset(_adapter, _event):
        return EphemeralReply(BANNER)

    adapter, said = await _deliver(_event("/new"), reset)
    assert said == ["Session reset! Starting fresh."]
    assert adapter.sent == [BANNER]


@pytest.mark.asyncio
async def test_a_reply_an_agent_turn_wrote_for_a_command_is_spoken_in_full():
    async def prompted_new(adapter, event):  # ``/new <prompt>``: the banner posts, then a turn answers
        GatewayAgentCacheMixin._bind_adapter_run_generation(None, adapter, build_session_key(event.source), 3)
        return LAST_REPLY

    _adapter, said = await _deliver(_event("/new how did the build go"), prompted_new)
    assert "reran it" in said[0]


class _Runner(GatewayVoiceCallMixin):
    def __init__(self, history):
        self.async_session_store = SimpleNamespace(
            get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="s1")),
            load_transcript=AsyncMock(return_value=history))


@pytest.mark.asyncio
async def test_voice_repeat_still_reads_the_last_reply_in_full():
    runner = _Runner([{"role": "user", "content": "how did the build go"},
                      {"role": "assistant", "content": LAST_REPLY}])

    async def repeat(_adapter, event):
        return await runner._voice_repeat_last_reply(event)

    adapter, said = await _deliver(_event("/voice repeat"), repeat)
    assert "reran it" in said[0]
    assert adapter.sent == [LAST_REPLY]
