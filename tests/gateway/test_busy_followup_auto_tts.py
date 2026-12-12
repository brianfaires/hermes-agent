"""A voice follow-up admitted while its chat is busy is read aloud like any other voice reply.

Voice input that interrupts a running turn is admitted to the session FIFO through
``dispatch_shared_busy``; its observer sends the reply through ``session_ingress.deliver_response``.
That path posted the text but never ran the adapter's auto-TTS, which only
``_process_message_background`` did, while the runner skips its own voice reply for voice input on
the premise that the adapter speaks it. So in a voice-mode Discord VC the reply after an
interrupted turn was posted silently.
"""
import asyncio

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.test_shared_busy_receive_loop import Adapter, _statuses, _wait_for


class VoiceAdapter(Adapter):
    """Records auto-TTS playback (Discord's override plays it in the joined voice channel)."""

    def __init__(self):
        super().__init__()
        self.platform = Platform.DISCORD  # Telegram would caption the voice note instead of posting text
        self.played = []

    async def play_tts(self, chat_id, audio_path, **kwargs):
        self.played.append(audio_path)
        return SendResult(success=True, message_id=f'voice-{len(self.played)}')


@pytest.mark.asyncio
async def test_voice_reply_after_interrupted_turn_is_spoken(monkeypatch, tmp_path):
    """Real GatewayRunner, adapter, SessionAuthority and drain over SQLite; the agent turn is a
    stand-in. Turn one is cut short (an interrupted turn answers nothing) by voice input two, which
    the busy path admits to the FIFO; two's reply must be synthesized and played, then posted."""
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result

    monkeypatch.setenv('DISCORD_ALLOWED_USERS', 'fixture-user')
    runner = GatewayRunner(GatewayConfig())
    adapter = VoiceAdapter()
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='vc-text', chat_type='group', user_id='fixture-user')
    adapter._auto_tts_enabled_chats.add('vc-text')  # /voice on for this chat
    synthesized = []

    async def synthesize(text, _source=None):
        path = tmp_path / f'tts-{len(synthesized)}.ogg'
        path.write_bytes(b'OggS')
        synthesized.append(text)
        return [str(path)], str(path)
    monkeypatch.setattr(adapter, '_synthesize_auto_tts', synthesize)
    interrupted = asyncio.Event()

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        event._hermes_run_generation = run_generation
        runner._bind_adapter_run_generation(adapter, quick_key, run_generation)
        if event.text == 'one':
            await interrupted.wait()
            return ''  # the interrupted turn: response=0 chars
        execution_result.get()['result'] = {'final_response': 'reply to two', 'messages': []}
        return 'reply to two'
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    def voice(text, message_id):
        return MessageEvent(text=text, source=source, message_id=message_id,
                            message_type=MessageType.VOICE)

    await adapter.handle_message(voice('one', 'v1'))
    await _wait_for(lambda: _statuses(authority).get('one') == 'started')
    await asyncio.wait_for(adapter.handle_message(voice('two', 'v2')), 5)
    interrupted.set()
    await _wait_for(lambda: 'reply to two' in adapter.sent and not adapter._background_tasks, 15)
    assert synthesized == ['reply to two']
    assert len(adapter.played) == 1, 'the follow-up reply was posted without being spoken'
    assert adapter.sent == ['reply to two']
