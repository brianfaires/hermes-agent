"""Voice events retain the admitted conversation, delivery bot and profile scope."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import asyncio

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
            async def speak(guild, event, *, user_turn_count=None, model='', owner=profile):
                self.spoken.append((owner, self.active.get(), guild, event, user_turn_count))
                return True
            self.adapters[profile] = SimpleNamespace(
                _voice_text_channels={1: 10}, voice_mixer_active=lambda guild: True,
                _auto_tts_disabled_chats=set(), play_voice_event_ack=speak)

        self.running = set()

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
