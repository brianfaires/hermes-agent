"""A spoken /model is acknowledged by its short model_switch phrase, not by reading the
provider/context/cost confirmation aloud (2026-12-11: ~25 s of speech before the text posted)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.base_auto_tts import VoiceAckReply
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_voice import play_voice_event_ack
from gateway.session import SessionSource, build_session_key
from gateway.slash_commands_model import GatewayModelCommandsMixin

CONFIRMATION = "Model switched to claude-sonnet-5-5\nProvider: Anthropic\nContext: 1,000,000 tokens"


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


def _event(message_type=MessageType.VOICE, text="/model sonnet"):
    return MessageEvent(text=text, message_type=message_type, message_id="voice-1",
                        source=SessionSource(platform=Platform.DISCORD, chat_id="10", chat_type="group"))


async def _deliver(reply_factory):
    """Run one turn through the base send path; returns (adapter, tts tool mock)."""
    adapter = _Adapter()

    async def hold(*_args, **_kwargs):
        await asyncio.Event().wait()

    adapter._keep_typing = hold
    adapter._should_auto_tts_for_chat = lambda _chat_id: True
    adapter.play_tts = AsyncMock(return_value=SendResult(success=True, message_id="tts-1"))

    async def handler(_event):
        return await reply_factory()

    adapter.set_message_handler(handler)

    def fake_tts(*, text, output_path=None):
        from pathlib import Path
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"mp3")
        return json.dumps({"success": True, "file_path": output_path})

    event = _event()
    with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
            patch("tools.tts_tool.text_to_speech_tool", side_effect=fake_tts) as tts:
        await adapter._process_message_background(event, build_session_key(event.source))
    return adapter, tts


def _ack(result):
    async def speak():
        await asyncio.sleep(0)
        return result
    return asyncio.get_running_loop().create_task(speak())


@pytest.mark.asyncio
async def test_played_ack_replaces_reading_the_confirmation_aloud():
    adapter, tts = await _deliver(lambda: asyncio.sleep(0, result=VoiceAckReply(CONFIRMATION, [_ack(True)])))
    tts.assert_not_called()
    adapter.play_tts.assert_not_awaited()
    assert adapter.sent == [CONFIRMATION]  # the confirmation is still posted as text


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [False, RuntimeError("tts down")])
async def test_unplayed_ack_falls_back_to_reading_the_reply(outcome):
    async def reply():
        async def speak():
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return VoiceAckReply(CONFIRMATION, [asyncio.get_running_loop().create_task(speak())])

    adapter, tts = await _deliver(reply)
    assert tts.call_args.kwargs["text"]
    adapter.play_tts.assert_awaited_once()
    assert adapter.sent == [CONFIRMATION]


class _Runner(GatewayModelCommandsMixin):
    """Just the /model wrapper: the locked body schedules the ack exactly as a commit does."""

    def __init__(self, ack_played=True):
        self.spoken = []

        async def speak(guild, event, **kwargs):
            self.spoken.append(event)
            return ack_played

        self.adapter = SimpleNamespace(_voice_text_channels={1: 10}, _auto_tts_disabled_chats=set(),
                                       play_voice_event_ack=speak)

    def _voice_ack_guild_for(self, source):
        return 1

    def _delivery_adapter_for(self, source):
        return self.adapter

    def _async_profile_scope_for_source(self, source):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def scope():
            yield
        return scope()

    async def _handle_model_command_locked(self, event):
        play_voice_event_ack(self, event.source, "model_switch", model="claude-sonnet-5-5")
        return CONFIRMATION


@pytest.mark.asyncio
async def test_spoken_model_switch_reply_carries_its_ack():
    runner = _Runner()
    reply = await runner._handle_model_command(_event())
    assert isinstance(reply, VoiceAckReply) and reply == CONFIRMATION
    assert [await task for task in reply.ack_tasks] == [True]
    assert runner.spoken == ["model_switch"]


@pytest.mark.asyncio
async def test_typed_model_switch_reply_is_plain_text():
    runner = _Runner()
    reply = await runner._handle_model_command(_event(MessageType.TEXT))
    assert type(reply) is str and reply == CONFIRMATION
    await asyncio.sleep(0)
    assert runner.spoken == ["model_switch"]  # the ack itself still plays in a bound call


@pytest.mark.asyncio
async def test_spoken_reply_without_an_ack_stays_plain():
    runner = _Runner()

    async def no_ack(event):
        return "❌ Unknown model"

    runner._handle_model_command_locked = no_ack
    reply = await runner._handle_model_command(_event())
    assert type(reply) is str
