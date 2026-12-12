"""Voice events retain the admitted conversation, delivery bot and profile scope."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncio
import logging

import pytest

from gateway.config import Platform
from gateway import run_voice
from gateway.run_voice import GatewayVoiceMixin, play_voice_event_ack
from gateway.session import SessionSource
from gateway.slash_commands_model import GatewayModelCommandsMixin


class Runner(GatewayVoiceMixin):
    def __init__(self):
        self.active = ContextVar('test_voice_profile', default=None)
        self.spoken = []
        self.adapters = {}
        for profile in ('first', 'second'):
            async def speak(guild, event, *, user_turn_count=None, model='', owner=profile, **kwargs):
                self.spoken.append((owner, self.active.get(), guild, event, user_turn_count))
                return True
            self.adapters[profile] = SimpleNamespace(
                _voice_text_channels={1: 10}, voice_mixer_active=lambda guild: True,
                _auto_tts_disabled_chats=set(), _auto_tts_enabled_chats=set(), play_voice_event_ack=speak,
                _voice_input_callback=None, _on_voice_disconnect=None, _voice_mode_getter=None)

        self.running = set()
        self._voice_mode = {}
        self.saved = 0

    def _save_voice_modes(self):
        self.saved += 1

    def _adapter_profile_for_source(self, source):
        return source.profile

    def _session_key_for_source(self, source):
        return f'{source.profile}:{source.chat_id}'

    def _is_session_running(self, key):
        return key in self.running

    def _delivery_adapter_for(self, source):
        return self.adapters[source.profile]

    @asynccontextmanager
    async def _async_profile_scope_for_source(self, source):
        token = self.active.set(source.profile)
        try:
            yield
        finally:
            self.active.reset(token)


def source(profile='second', chat='10'):
    return SessionSource(platform=Platform.DISCORD, chat_id=chat, profile=profile)


@pytest.mark.asyncio
async def test_events_use_delivery_profile_and_binding():
    runner = Runner()
    assert await play_voice_event_ack(runner, source(), 'model_switch')
    assert runner.spoken == [('second', 'second', 1, 'model_switch', None)]
    assert runner.active.get() is None
    assert not await play_voice_event_ack(runner, source(chat='20'), 'join')
    runner.adapters['second']._auto_tts_disabled_chats.add('10')
    assert not await play_voice_event_ack(runner, source(), 'cancellation')
    assert len(runner.spoken) == 1


@pytest.mark.asyncio
async def test_join_notification_rejects_foreign_adapter_or_changed_binding():
    runner = Runner()
    assert not await runner._acknowledge_voice_join(
        runner.adapters['first'], 1, source().to_dict(), restarted=True)
    adapter = runner.adapters['second']
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True)
    assert runner.spoken == [('second', 'second', 1, 'restart_join', None)]
    adapter._voice_text_channels[1] = 20
    assert not await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)


@pytest.mark.asyncio
async def test_startup_join_ack_waits_for_adapter_publication():
    """Regression: a startup autojoin acks from inside connect(), before the runner publishes the
    adapter, so nothing delivered for the chat and the restart greeting was skipped."""
    runner = Runner()
    adapter = runner.adapters['second']
    published = asyncio.Event()

    def delivery(source):
        return adapter if published.is_set() else None

    runner._delivery_adapter_for = delivery
    ack = asyncio.ensure_future(
        runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True))
    await asyncio.sleep(0)
    assert not ack.done()
    published.set()
    assert await ack
    assert runner.spoken == [('second', 'second', 1, 'restart_join', None)]


@pytest.mark.asyncio
async def test_scope_await_cannot_adopt_a_new_binding():
    runner = Runner()

    @asynccontextmanager
    async def scope(origin):
        runner.adapters['second']._voice_text_channels[1] = 20
        yield

    runner._async_profile_scope_for_source = scope
    assert not await play_voice_event_ack(runner, source(), 'join')
    assert runner.spoken == []


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [None, 'refused'])
async def test_model_ack_only_after_successful_commit(monkeypatch, error):
    runner = Runner()
    runner._switch_cached_agent_model = MagicMock(return_value=error)
    runner._record_switch_metrics = MagicMock()
    runner._record_model_switch = AsyncMock(return_value=None)
    runner._model_switch_confirmation = AsyncMock(return_value='changed')
    monkeypatch.setattr('gateway.session_setting_commands.local_authority_live', lambda *a: (None, None))
    ctx = SimpleNamespace(one_turn=False, reasoning_effort='', persist_global=False)
    reply = await GatewayModelCommandsMixin._commit_model_switch_locked(
        runner, SimpleNamespace(new_model='openai/gpt-x'), ctx, source=source(), picker=False)
    assert reply == (error or 'changed')
    await asyncio.gather(*run_voice._event_ack_tasks)
    assert len(runner.spoken) == (0 if error else 1)
    if not error:
        assert runner.spoken[0][3] == 'model_switch'


@pytest.mark.asyncio
async def test_command_reply_does_not_wait_for_speech():
    runner = Runner()
    release = asyncio.Event()

    async def slow(guild, event, *, user_turn_count=None, model=''):
        await release.wait()
        runner.spoken.append(event)
        return True

    runner.adapters['second'].play_voice_event_ack = slow
    task = play_voice_event_ack(runner, source(), 'cancellation')
    await asyncio.sleep(0)
    assert not task.done() and runner.spoken == []
    release.set()
    assert await task and runner.spoken == ['cancellation']


@pytest.mark.asyncio
@pytest.mark.parametrize('restarted,idle_event', [(False, 'join'), (True, 'restart_join')])
async def test_join_while_session_mid_turn_speaks_busy(restarted, idle_event):
    runner = Runner()
    adapter = runner.adapters['second']
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=restarted)
    runner.running.add('second:10')
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=restarted)
    assert [s[3] for s in runner.spoken] == [idle_event, 'busy']


@pytest.mark.asyncio
async def test_auto_join_adopts_voice_session_over_persisted_voice_off():
    """Regression: a plugin auto-join onto a text channel with a persisted ``/voice off`` (written by
    every ``/voice leave`` and inactivity timeout) was silently mute: no join ack, no spoken replies."""
    runner = Runner()
    adapter = runner.adapters['second']
    runner._voice_mode['second:discord:10'] = 'off'
    adapter._auto_tts_disabled_chats.add('10')
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)
    assert runner.spoken == [('second', 'second', 1, 'join', None)]
    # Same session state as ``/voice join``: mode persisted, replies spoken, callbacks re-armed
    # (``/voice leave`` clears the transcript callback; timeout cleanup resets the mode to off).
    assert runner._voice_mode['second:discord:10'] == 'all' and runner.saved == 1
    assert '10' not in adapter._auto_tts_disabled_chats and '10' in adapter._auto_tts_enabled_chats
    assert adapter._voice_input_callback.keywords == {'adapter': adapter}
    assert adapter._on_voice_disconnect.keywords == {'adapter': adapter}
    assert adapter._voice_mode_getter('10') == 'all'


@pytest.mark.asyncio
async def test_rejected_join_changes_no_voice_state(caplog):
    runner = Runner()
    adapter = runner.adapters['second']
    adapter._voice_text_channels[1] = 20
    with caplog.at_level(logging.WARNING, logger='gateway.run'):
        assert not await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=False)
    assert runner._voice_mode == {} and adapter._voice_input_callback is None
    assert 'chat 10 is not bound to an active voice call in guild 1' in caplog.text


def _join_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and 'join acknowledgement' in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize('case,reason', [
    ('foreign_adapter', 'joining adapter does not deliver for chat 10'),
    ('no_call', 'chat 10 is not bound to an active voice call'),
    ('declined', 'the adapter did not play it'),
    ('raises', 'acknowledgement failed'),
    ('moved', 'the voice binding of guild 1 moved off chat 10'),
])
async def test_every_skipped_or_failed_join_ack_logs_warning_with_reason(caplog, case, reason):
    runner = Runner()
    adapter = runner.adapters['second']
    joining = runner.adapters['first'] if case == 'foreign_adapter' else adapter
    if case == 'no_call':
        adapter.voice_mixer_active = lambda guild: False

    async def declined(guild, event, **kwargs):
        return False

    async def raises(guild, event, **kwargs):
        raise RuntimeError('tts down')

    if case in ('declined', 'raises'):
        adapter.play_voice_event_ack = declined if case == 'declined' else raises
    if case == 'moved':
        @asynccontextmanager
        async def scope(origin):
            adapter._voice_text_channels[1] = 20
            yield
        runner._async_profile_scope_for_source = scope
    with caplog.at_level(logging.DEBUG, logger='gateway.run'):
        assert not await runner._acknowledge_voice_join(joining, 1, source().to_dict(), restarted=False)
    warnings = _join_warnings(caplog)
    assert len(warnings) == 1 and reason in warnings[0], warnings


@pytest.mark.asyncio
async def test_join_ack_asks_adapter_to_report_its_own_skips():
    runner = Runner()
    adapter = runner.adapters['second']
    seen = []

    async def speak(guild, event, **kwargs):
        seen.append(kwargs.get('report_skips'))
        return True

    adapter.play_voice_event_ack = speak
    assert await runner._acknowledge_voice_join(adapter, 1, source().to_dict(), restarted=True)
    assert await play_voice_event_ack(runner, source(), 'model_switch')
    assert seen == [True, None]  # routine events keep the adapter's old call signature


@pytest.mark.asyncio
async def test_routine_event_skips_stay_below_warning(caplog):
    runner = Runner()
    with caplog.at_level(logging.DEBUG, logger='gateway.run'):
        assert not await play_voice_event_ack(runner, source(chat='20'), 'model_switch')
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert 'no active voice call is bound to chat 20' in caplog.text
