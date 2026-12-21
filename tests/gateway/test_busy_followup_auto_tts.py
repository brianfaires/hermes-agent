"""A voice follow-up admitted while its chat is busy is read aloud like any other voice reply.

Voice input that interrupts a running turn is admitted to the session FIFO through
``dispatch_shared_busy``; its observer sends the reply through ``session_ingress.deliver_response``.
That path posted the text but never ran the adapter's auto-TTS, which only
``_process_message_background`` did, while the runner skips its own voice reply for voice input on
the premise that the adapter speaks it. So in a voice-mode Discord VC the reply after an
interrupted turn was posted silently. A reply Grok Voice already spoke (``voice_reply_consumed``)
or streaming TTS already played stays unspoken on that path too.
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


async def _interrupted_then_followup(monkeypatch, tmp_path, finish_two=lambda event, adapter, key, gen: None):
    """Real GatewayRunner, adapter, SessionAuthority and drain over SQLite; the agent turn is a
    stand-in. Turn one is cut short (an interrupted turn answers nothing) by voice input two, which
    the busy path admits to the FIFO. ``finish_two`` runs inside turn two before it answers.
    Returns ``(adapter, synthesized texts)`` once the follow-up's observer has finished."""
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
    interrupted, finished = asyncio.Event(), asyncio.Event()

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        event._hermes_run_generation = run_generation
        runner._bind_adapter_run_generation(adapter, quick_key, run_generation)
        if event.text == 'one':
            await interrupted.wait()
            return ''  # the interrupted turn: response=0 chars
        finish_two(event, adapter, quick_key, run_generation)
        execution_result.get()['result'] = {'final_response': 'reply to two', 'messages': []}
        finished.set()
        return 'reply to two'
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    def voice(text, message_id):
        return MessageEvent(text=text, source=source, message_id=message_id,
                            message_type=MessageType.VOICE)

    await adapter.handle_message(voice('one', 'v1'))
    await _wait_for(lambda: _statuses(authority).get('one') == 'started')
    await asyncio.wait_for(adapter.handle_message(voice('two', 'v2')), 5)
    interrupted.set()
    await asyncio.wait_for(finished.wait(), 15)
    await _wait_for(lambda: not adapter._background_tasks, 15)
    return adapter, synthesized


@pytest.mark.asyncio
async def test_voice_reply_after_interrupted_turn_is_spoken(monkeypatch, tmp_path):
    """Two's reply must be synthesized and played, then posted."""
    adapter, synthesized = await _interrupted_then_followup(monkeypatch, tmp_path)

    assert synthesized == ['reply to two']
    assert len(adapter.played) == 1, 'the follow-up reply was posted without being spoken'
    assert adapter.sent == ['reply to two']
    assert not list(tmp_path.glob('tts-*.ogg')), 'the synthesized file is removed after playback'


def _grok_spoke(mirror):
    def finish(event, adapter, key, gen):
        # What ``run_turn_persistence`` does when the realtime voice model took the consult reply.
        event.voice_reply_consumed = True
        event.voice_text_mirror = mirror
    return finish


@pytest.mark.asyncio
async def test_busy_followup_grok_already_spoke_is_not_read_again(monkeypatch, tmp_path):
    """Grok Voice hand-off: the voice model said the answer, so the follow-up's sender neither reads
    it aloud over that nor posts it (no text mirror)."""
    adapter, synthesized = await _interrupted_then_followup(monkeypatch, tmp_path, _grok_spoke(False))

    assert synthesized == [] and adapter.played == []
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_busy_followup_grok_already_spoke_with_text_mirror_posts_text_only(monkeypatch, tmp_path):
    adapter, synthesized = await _interrupted_then_followup(monkeypatch, tmp_path, _grok_spoke(True))

    assert synthesized == [] and adapter.played == []
    assert adapter.sent == ['reply to two']


@pytest.mark.asyncio
async def test_busy_followup_streaming_tts_already_spoke_is_not_read_again(monkeypatch, tmp_path):
    """Streaming TTS played turn two's reply (keyed by its run generation); the follow-up's sender
    must find that by the same generation, not read the reply a second time."""
    def streamed(event, adapter, key, gen):
        adapter._mark_streaming_tts_completed_turn(key, gen)

    adapter, synthesized = await _interrupted_then_followup(monkeypatch, tmp_path, streamed)

    assert synthesized == [] and adapter.played == []
    assert adapter.sent == ['reply to two']
