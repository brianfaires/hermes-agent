"""Session-only semantic summaries; model, speech and transport boundaries are synthetic."""

from contextlib import nullcontext

import pytest


@pytest.mark.asyncio
async def test_complete_source_is_semantically_rewritten_for_speech(summary_lane, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    raw = ('Background detail. ' * 1000 + '\n```python\nretries = 7\n```\n'
           '| Owner | Deadline |\n| Jo | Friday |\nDo not deploy: approval was withdrawn.')
    paraphrase = ('Jo must finish by Friday and the retry count is seven. ' * 100
                  + 'Deployment must wait because approval was withdrawn.')
    model = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content=paraphrase))]))
    monkeypatch.setattr('agent.auxiliary_client.async_call_llm', model)

    await speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', 3), raw, {}, None)

    assert model.await_count == 1
    assert model.call_args.kwargs['task'] == 'voice_summary'
    assert model.call_args.kwargs['messages'][-1] == {'role': 'user', 'content': raw}
    adapter._synthesize_auto_tts.assert_awaited_once_with(paraphrase, source)


@pytest.fixture(autouse=True)
def summary_model(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    model = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        finish_reason='stop', message=SimpleNamespace(content='A semantic summary.'))]))
    monkeypatch.setattr('agent.auxiliary_client.async_call_llm', model)
    return model


@pytest.mark.asyncio
@pytest.mark.parametrize('text', [
    'Short answer.', '    print("hello")', '\tprint("hello")',
    '```python\nretries = 7\n```', '`retries = 7`',
    '| Owner | Deadline |\n| Jo | Friday |',
    '- First.\n    - Second.\n- Third.',
])
async def test_meaningful_text_uses_semantic_path(summary_lane, summary_model, text):
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    await speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', 3), text, {}, None)
    assert summary_model.call_args.kwargs['messages'][-1]['content'] == text
    adapter._synthesize_auto_tts.assert_awaited_once_with('A semantic summary.', source)


@pytest.mark.asyncio
@pytest.mark.parametrize('text,notice', [
    ('', False), ('  ', False), (None, False), ([], False),
    ('[SILENT]', False), ('(empty)', False),
    ('MEDIA:/tmp/audio.ogg [[audio_as_voice]]', True), ('![image](https://example.test/a.png)', True),
])
async def test_no_text_never_calls_model_or_tts(summary_lane, summary_model, text, notice):
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    await speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', 3), text, {}, None)
    summary_model.assert_not_awaited()
    adapter._synthesize_auto_tts.assert_not_awaited()
    assert adapter.send.await_count == int(notice)


def test_preference_is_persistent_and_exact_session_bound(tmp_path):
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore

    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='synthetic', user_id='user')
    entry = store.get_or_create_session(source)
    key, sid = entry.session_key, entry.session_id
    assert not store.voice_summary_enabled(key, sid)
    assert store.set_voice_summary(key, sid, True)
    restored = SessionStore(tmp_path / 'sessions', GatewayConfig())
    assert restored.voice_summary_enabled(key, sid)
    replacement = store.reset_session(key)
    assert replacement.session_id != sid
    assert not store.set_voice_summary(key, sid, True)
    assert not store.voice_summary_enabled(key, replacement.session_id)
    assert not store.voice_summary_enabled(key, sid)


@pytest.mark.asyncio
async def test_summary_command_never_changes_full_voice_mode(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore
    from gateway.platforms.event import MessageEvent
    from gateway.slash_commands import GatewaySlashCommandsMixin

    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='synthetic', user_id='user')
    entry = store.get_or_create_session(source)
    runner = SimpleNamespace(
        session_store=store,
        async_session_store=SimpleNamespace(get_or_create_session=AsyncMock(return_value=entry)),
    )
    # No voice-mode collaborators exist: summary commands must return before touching them.
    for arg in ('on', 'status', 'off', 'nonsense', 'on extra', ''):
        reply = await GatewaySlashCommandsMixin._handle_voice_command(
            runner, MessageEvent(text='/voice summary ' + arg, source=source))
        if arg in ('on', 'status', 'off'):
            expected = 'off' if arg == 'off' else 'on'
            assert reply == f'Spoken summaries: {expected} (session-only).'
        else:
            assert 'Usage:' in reply
    assert not store.voice_summary_enabled(entry.session_key, entry.session_id)


def _voice_runner(tmp_path, store):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._voice_mode = {}
    runner._VOICE_MODE_PATH = tmp_path / 'gateway_voice_mode.json'
    runner.session_store = store
    return runner


@pytest.mark.asyncio
async def test_voice_off_is_one_off_switch_for_voice_and_summaries(tmp_path):
    """/voice off clears the session's summary opt-in too, and a later /voice tts does not revive
    it: off means off until /voice summary on is sent again."""
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource, SessionStore

    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='synthetic', user_id='user')
    entry = store.get_or_create_session(source)
    key, sid = entry.session_key, entry.session_id
    runner = _voice_runner(tmp_path, store)

    async def voice(arg):
        return await runner._handle_voice_command(MessageEvent(text='/voice ' + arg, source=source))

    await voice('tts')
    await voice('summary on')
    assert store.voice_summary_enabled(key, sid)

    reply = await voice('off')
    assert set(runner._voice_mode.values()) == {'off'}
    assert not store.voice_summary_enabled(key, sid)
    assert 'summaries are off' in reply
    assert store.peek_session_id(key) == sid  # cleared in place, not by rotating the conversation

    await voice('tts')
    assert set(runner._voice_mode.values()) == {'all'}
    assert not store.voice_summary_enabled(key, sid)
    assert await voice('summary status') == 'Spoken summaries: off (session-only).'

    await voice('summary on')
    assert store.voice_summary_enabled(key, sid)


@pytest.mark.asyncio
async def test_voice_off_without_a_session_creates_none(tmp_path):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource, SessionStore

    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='fresh', user_id='user')
    runner = _voice_runner(tmp_path, store)

    await runner._handle_voice_command(MessageEvent(text='/voice off', source=source))

    assert set(runner._voice_mode.values()) == {'off'}
    assert store.peek_session_id(runner._session_key_for_source(source)) is None


def _summary_session(tmp_path, platform_name='TELEGRAM', chat_id='synthetic'):
    """A session with spoken summaries on, and a runner whose voice mode is 'all' for it."""
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore

    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    source = SessionSource(platform=getattr(Platform, platform_name), chat_id=chat_id, user_id='user')
    entry = store.get_or_create_session(source)
    store.set_voice_summary(entry.session_key, entry.session_id, True)
    runner = _voice_runner(tmp_path, store)
    runner._voice_mode[runner._voice_key_for_source(source)] = 'all'
    return runner, store, source, entry.session_key, entry.session_id


@pytest.mark.asyncio
async def test_bare_voice_toggling_off_clears_summaries_but_toggling_on_keeps_them(tmp_path):
    from gateway.platforms.event import MessageEvent

    runner, store, source, key, sid = _summary_session(tmp_path)

    await runner._handle_voice_command(MessageEvent(text='/voice', source=source))
    assert set(runner._voice_mode.values()) == {'off'}
    assert not store.voice_summary_enabled(key, sid)

    store.set_voice_summary(key, sid, True)  # summaries on while voice is off: toggling on keeps them
    await runner._handle_voice_command(MessageEvent(text='/voice', source=source))
    assert set(runner._voice_mode.values()) == {'voice_only'}
    assert store.voice_summary_enabled(key, sid)


def _voice_channel_adapter():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    return SimpleNamespace(
        is_in_voice_channel=lambda guild_id: True, leave_voice_channel=AsyncMock(),
        _voice_input_callback=None, _on_voice_disconnect=None, _voice_mode_getter=None,
        _auto_tts_disabled_chats=set(), _auto_tts_enabled_chats=set())


@pytest.mark.asyncio
async def test_voice_leave_clears_summaries(tmp_path):
    from types import SimpleNamespace
    from gateway.platforms.event import MessageEvent

    runner, store, source, key, sid = _summary_session(tmp_path, 'DISCORD', '123')
    adapter = _voice_channel_adapter()
    runner._delivery_adapter_for = lambda _source: adapter
    event = MessageEvent(text='/voice leave', source=source,
                         raw_message=SimpleNamespace(guild_id=111))

    await runner._handle_voice_command(event)

    adapter.leave_voice_channel.assert_awaited_once_with(111)
    assert set(runner._voice_mode.values()) == {'off'}
    assert not store.voice_summary_enabled(key, sid)
    assert store.peek_session_id(key) == sid


def test_voice_channel_timeout_clears_the_joined_conversations_summaries(tmp_path):
    """The adapter's inactivity timeout reports only the text channel id; the join-time wiring
    carries the conversation, so the summaries it clears are that conversation's, and a timeout
    reported for another channel clears nothing."""
    runner, store, source, key, sid = _summary_session(tmp_path, 'DISCORD', '123')
    adapter = _voice_channel_adapter()
    runner._wire_voice_session(adapter, source)

    adapter._on_voice_disconnect('456')
    assert store.voice_summary_enabled(key, sid)

    adapter._on_voice_disconnect('123')
    assert not store.voice_summary_enabled(key, sid)
    assert store.peek_session_id(key) == sid


@pytest.mark.asyncio
async def test_summary_delivery_continues_chunks_cleans_paths_and_deduplicates(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.voice_summary import SummaryTurn, speak_summary

    paths = [tmp_path / name for name in ('first.ogg', 'second.ogg', 'requested.ogg')]
    for path in paths:
        path.write_bytes(b'synthetic')
    runner = SimpleNamespace(
        session_store=SimpleNamespace(voice_summary_enabled=lambda key, sid: True),
        _async_profile_scope_for_source=lambda source: nullcontext(),
        _is_session_run_current=lambda key, generation: generation == 3,
    )
    adapter = SimpleNamespace(
        _synthesize_auto_tts=AsyncMock(return_value=([str(p) for p in paths[:2]], str(paths[2]))),
        send_voice=AsyncMock(side_effect=[RuntimeError('synthetic failure'), SimpleNamespace(success=True)]),
    )
    source = SimpleNamespace(chat_id='synthetic', thread_id='thread')
    turn = SummaryTurn('key', 'sid', 3)
    await speak_summary(runner, adapter, source, turn, 'First. Second. Third.', {'thread_id': 'thread'}, 'reply')
    assert adapter.send_voice.await_count == 2
    assert adapter.send_voice.call_args.kwargs == {
        'chat_id': 'synthetic', 'audio_path': str(paths[1]),
        'metadata': {'thread_id': 'thread'}, 'reply_to': 'reply',
    }
    assert not any(path.exists() for path in paths)
    await speak_summary(runner, adapter, source, turn, 'First. Second.', {}, None)
    assert adapter._synthesize_auto_tts.await_count == 1


@pytest.mark.asyncio
async def test_summary_rechecks_identity_before_each_chunk(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.voice_summary import SummaryTurn, speak_summary

    paths = [tmp_path / 'one.ogg', tmp_path / 'two.ogg']
    for path in paths:
        path.write_bytes(b'synthetic')
    enabled = True

    async def send(**kwargs):
        nonlocal enabled
        enabled = False

    runner = SimpleNamespace(
        session_store=SimpleNamespace(voice_summary_enabled=lambda key, sid: enabled),
        _async_profile_scope_for_source=lambda source: nullcontext(),
        _is_session_run_current=lambda key, generation: True,
    )
    adapter = SimpleNamespace(
        _synthesize_auto_tts=AsyncMock(return_value=([str(p) for p in paths], None)),
        send_voice=AsyncMock(side_effect=send),
    )
    await speak_summary(runner, adapter, SimpleNamespace(chat_id='synthetic'),
                        SummaryTurn('key', 'sid', 1), 'Answer.', {}, None)
    assert adapter.send_voice.await_count == 1
    assert not any(path.exists() for path in paths)


@pytest.fixture
def summary_lane():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.session import SessionSource
    from gateway.voice_summary import SummaryScope, SummaryTurn, summary_scope

    class Adapter(BasePlatformAdapter):
        async def connect(self, **kwargs):
            return True

        async def disconnect(self):
            return None

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            return SendResult(success=True, message_id='sent')

        async def get_chat_info(self, chat_id):
            return {'id': chat_id}

    source = SessionSource(platform=Platform.TELEGRAM, chat_id='synthetic', user_id='user', thread_id='thread')
    runner = SimpleNamespace(
        session_store=SimpleNamespace(voice_summary_enabled=lambda key, sid: sid == 'sid'),
        _async_profile_scope_for_source=lambda source: nullcontext(),
        _is_session_run_current=lambda key, generation: generation == 3,
    )
    adapter = Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    adapter.gateway_runner = runner
    adapter.send = AsyncMock(return_value=SendResult(success=True))
    adapter._synthesize_auto_tts = AsyncMock(return_value=([], None))
    adapter.send_voice = AsyncMock(return_value=SendResult(success=True))
    token = summary_scope.set(SummaryScope(SummaryTurn('key', 'sid', 3)))
    try:
        yield runner, adapter, source
    finally:
        summary_scope.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize('success', [True, False])
@pytest.mark.parametrize('authority', [True, False])
async def test_final_text_confirms_once_and_awaits_callbacks(summary_lane, success, authority):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.session_ingress import deliver_response
    from gateway.voice_summary import SummaryTurn, arm_final_summary

    runner, adapter, source = summary_lane
    event = MessageEvent(text='synthetic', source=source, message_id='inbound')
    turn = SummaryTurn('key', 'sid', 3)
    arm_final_summary(runner, event, turn)
    order = []

    async def send(*args, **kwargs):
        order.append('text')
        return SendResult(success=success), adapter

    async def synth(*args):
        order.append('summary')
        return [], None

    async def callback():
        order.append('callback')

    adapter.send_final_ledgered = AsyncMock(side_effect=send)
    adapter._synthesize_auto_tts.side_effect = synth
    adapter.register_post_delivery_callback('key', callback, generation=3)
    if authority:
        adapter._extract_response_content = AsyncMock(return_value=SimpleNamespace(text_content='Answer.', media_files=[]))
        adapter._deliver_attachments = AsyncMock()
        await deliver_response(adapter, event, 'key', 'Answer.')
    else:
        await adapter._send_final_text(event, 'key', 'Answer.', {}, False, 0, lambda result: None)
    await adapter._fire_post_delivery_callback('key', 3)
    assert order == (['text', 'summary', 'callback'] if success else ['text', 'callback'])
    # A later text replay cannot revive the best-effort summary handoff.
    await adapter._send_final_text(event, 'key', 'Answer.', {}, False, 0, lambda result: None)
    assert adapter._synthesize_auto_tts.await_count == int(success)


@pytest.mark.asyncio
@pytest.mark.parametrize('flags', [{'failed': True}, {'interrupted': True}, {'already_sent': True, 'delivery_uncertain': True}, {}])
async def test_only_eligible_normal_result_arms_summary(summary_lane, flags):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.platforms.event import MessageEvent
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.voice_summary import SummaryTurn, take_final_summary, summary_scope

    runner, adapter, source = summary_lane
    runner._delivery_adapter_for = lambda source: adapter
    runner._should_send_voice_reply = lambda *args, **kwargs: False
    runner._deliver_media_from_response = AsyncMock(return_value=False)
    runner._ledger_uncertain_streamed_final = AsyncMock()
    runner._event_thread_metadata = lambda *args: {}
    event = MessageEvent(text='synthetic', source=source, message_id='inbound')
    turn = SummaryTurn('key', 'sid', 3)
    summary_scope.get().turn = turn
    result = dict(flags)
    await GatewayTurnPersistenceMixin._hmwa_deliver_turn_response(
        runner, event, source, SimpleNamespace(session_id='sid'), 'key', 3,
        result, [], 'Answer.', '', False)
    assert (take_final_summary(runner, event, 'key') is turn) == (not flags)
    assert '_voice_summary_turn' not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('uncertain,matched,failed', [(False, True, False), (True, True, False), (False, None, False), (False, True, True)])
async def test_stream_requires_certain_matching_final(summary_lane, uncertain, matched, failed):
    from types import SimpleNamespace
    from gateway.run_turn import GatewayTurnMixin
    from gateway.voice_summary import SummaryTurn

    runner, adapter, source = summary_lane
    runner._delivery_adapter_for = lambda source: adapter
    runner._run_agent_stream_confirmed_final_delivery = lambda *args, **kwargs: True
    stream = SimpleNamespace(final_content_delivered=True, final_response_sent=True,
                             delivery_uncertain=uncertain, delivered_final_matches=lambda text: matched)
    ctx = SimpleNamespace(stream_consumer_holder=[stream], source=source, session_key='key',
                          mute_notification_reply=False, _status_thread_metadata={}, event_message_id='reply')
    result = {'final_response': 'Answer.', 'failed': failed}
    await GatewayTurnMixin._run_agent_mark_streamed_delivery(runner, result, ctx)
    assert adapter._synthesize_auto_tts.await_count == int(not uncertain and matched is True and not failed)


@pytest.mark.asyncio
@pytest.mark.parametrize('success', [True, False, None])
async def test_reconcile_edit_requires_positive_receipt(summary_lane, success):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from gateway.platforms.base import SendResult
    from gateway.run_turn import GatewayTurnMixin
    from gateway.voice_summary import SummaryTurn

    runner, adapter, source = summary_lane
    consumer = SimpleNamespace(adapter=adapter, message_id='preview', metadata={})
    ctx = SimpleNamespace(mute_notification_reply=False, event_message_id='reply')
    result = {}
    receipt = None if success is None else SendResult(success=success)
    with patch('gateway.run_turn_final_reconcile.edit_preview_to_final', AsyncMock(return_value=receipt)):
        await GatewayTurnMixin._edit_streamed_final_with_summary(
            runner, consumer, source, result, 'Answer.', turn_ctx=ctx, sk='key',
            ok=('synthetic edit',), fail_result='%s %s', fail_exc='%s %s')
    assert adapter._synthesize_auto_tts.await_count == int(success is True)


@pytest.mark.asyncio
@pytest.mark.parametrize('text,success,failed', [('Answer.', True, False), ('Answer.', False, False), ('', True, False), ('Answer.', True, True)])
async def test_queued_send_requires_positive_text(summary_lane, text, success, failed):
    from types import MethodType
    from unittest.mock import AsyncMock, patch
    from gateway.platforms.base import SendResult
    from gateway.run_notifications import GatewayNotificationsMixin
    from gateway.voice_summary import SummaryTurn

    runner, adapter, source = summary_lane
    runner._deliver_media_from_response = AsyncMock()
    runner._send_queued_final_text = MethodType(GatewayNotificationsMixin._send_queued_final_text, runner)
    adapter.send_final_ledgered = AsyncMock(return_value=(SendResult(success=success), adapter))
    with patch('gateway.run._strip_response_attachments_for_direct_send', return_value=text):
        await GatewayNotificationsMixin._deliver_queued_first_response(
            runner, text, source, adapter, session_key='key', inbound_message_id='inbound',
            deliver_media=not failed, summary_turn=SummaryTurn('key', 'sid', 3))
    assert adapter._synthesize_auto_tts.await_count == int(bool(text) and success and not failed)


@pytest.mark.asyncio
async def test_cancellation_cleans_all_known_paths(summary_lane, tmp_path):
    import asyncio
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    paths = [tmp_path / name for name in ('one.ogg', 'two.ogg', 'requested.ogg')]
    for path in paths:
        path.write_bytes(b'synthetic')
    adapter._synthesize_auto_tts.return_value = ([str(p) for p in paths[:2]], str(paths[2]))
    adapter.send_voice.side_effect = asyncio.CancelledError
    turn = SummaryTurn('key', 'sid', 3)
    with pytest.raises(asyncio.CancelledError):
        await speak_summary(runner, adapter, source, turn, 'Answer.', {}, None)
    assert not any(path.exists() for path in paths)
    assert turn.attempted
    assert adapter.send_voice.await_count == 1


@pytest.mark.asyncio
async def test_superseded_synthesis_and_identical_distinct_turns(summary_lane):
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    for generation in (2, 3, 3):
        await speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', generation), 'Same answer.', {}, None)
    assert adapter._synthesize_auto_tts.await_count == 2
    assert adapter.send_voice.await_count == 0


def test_summary_isolation_across_profiles_threads_users_and_reset(tmp_path):
    from gateway.config import GatewayConfig, Platform
    from gateway.session import SessionSource, SessionStore

    store = SessionStore(tmp_path / 'sessions', GatewayConfig(multiplex_profiles=True, thread_sessions_per_user=True))
    entries = [store.get_or_create_session(SessionSource(
        platform=Platform.TELEGRAM, chat_id='synthetic', user_id=user, profile=profile,
        thread_id=thread, chat_type='group'))
        for profile, thread, user in [('one', 'a', 'u'), ('two', 'a', 'u'), ('one', 'b', 'u'), ('one', 'a', 'v')]]
    first = entries[0]
    assert store.set_voice_summary(first.session_key, first.session_id, True)
    assert all(not store.voice_summary_enabled(e.session_key, e.session_id) for e in entries[1:])
    replacement = store.reset_session(first.session_key)
    assert not store.voice_summary_enabled(first.session_key, replacement.session_id)
    assert not store.set_voice_summary(first.session_key, first.session_id, True)


@pytest.mark.asyncio
async def test_cancelled_synthesis_finishes_cleanup_without_sending(summary_lane, tmp_path):
    import asyncio
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    started, release = asyncio.Event(), asyncio.Event()
    worker = None
    path = tmp_path / 'late.ogg'

    async def synth(*args):
        nonlocal worker
        worker = asyncio.current_task()
        started.set()
        await release.wait()
        path.write_bytes(b'synthetic')
        return [str(path)], str(path)

    adapter._synthesize_auto_tts.side_effect = synth
    outer = asyncio.create_task(speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', 3), 'Answer.', {}, None))
    await started.wait()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    release.set()
    await worker
    assert not path.exists()
    adapter.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_confirmation_claims_once_and_rechecks_generation(summary_lane, tmp_path):
    import asyncio
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    started, release = asyncio.Event(), asyncio.Event()
    path = tmp_path / 'stale.ogg'
    path.write_bytes(b'synthetic')

    async def synth(*args):
        started.set()
        await release.wait()
        return [str(path)], None

    adapter._synthesize_auto_tts.side_effect = synth
    turn = SummaryTurn('key', 'sid', 3)
    outer = asyncio.create_task(speak_summary(runner, adapter, source, turn, 'Answer.', {}, None))
    await started.wait()
    await speak_summary(runner, adapter, source, turn, 'Answer.', {}, None)
    runner._is_session_run_current = lambda key, generation: False
    release.set()
    await outer
    assert adapter._synthesize_auto_tts.await_count == 1
    adapter.send_voice.assert_not_awaited()
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['confirmed', 'uncertain', 'declined', 'replaced'])
async def test_queued_stream_and_edit_exclude_uncertain_declined_replaced(summary_lane, kind):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from gateway.platforms.base import SendResult
    from gateway.run_notifications import GatewayNotificationsMixin
    from gateway.run_turn_final_reconcile import TURN_REPLACED
    from gateway.voice_summary import SummaryTurn

    runner, adapter, source = summary_lane
    runner._deliver_media_from_response = AsyncMock()
    runner._ledger_uncertain_streamed_final = AsyncMock()
    runner._send_queued_final_text = AsyncMock()
    stream = SimpleNamespace(message_id='preview', final_content_delivered=True,
                             delivery_uncertain=kind == 'uncertain', delivered_final_matches=lambda text: True)
    receipt = TURN_REPLACED if kind == 'replaced' else SendResult(success=False)
    with patch('gateway.run_turn_final_reconcile.edit_preview_to_final', AsyncMock(return_value=receipt)), \
         patch('gateway.relay.egress.declined_send', return_value=kind == 'declined'), \
         patch('gateway.run._strip_response_attachments_for_direct_send', return_value='Answer.'):
        await GatewayNotificationsMixin._deliver_queued_first_response(
            runner, 'Answer.', source, adapter, session_key='key', inbound_message_id='inbound',
            text_already_delivered=kind in {'confirmed', 'uncertain'}, stream_consumer=stream,
            summary_turn=SummaryTurn('key', 'sid', 3))
    assert adapter._synthesize_auto_tts.await_count == int(kind == 'confirmed')
    runner._send_queued_final_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_synthesis_error_keeps_text_and_ordered_async_callbacks(summary_lane):
    from unittest.mock import AsyncMock
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.voice_summary import SummaryTurn, arm_final_summary

    runner, adapter, source = summary_lane
    event = MessageEvent(text='synthetic', source=source, message_id='inbound')
    arm_final_summary(runner, event, SummaryTurn('key', 'sid', 3))
    adapter.send_final_ledgered = AsyncMock(return_value=(SendResult(success=True), adapter))
    adapter._synthesize_auto_tts.side_effect = RuntimeError('synthetic failure')
    order, results = [], []

    async def first():
        order.append('first')
        raise RuntimeError('synthetic cleanup failure')

    async def second():
        order.append('second')

    adapter.register_post_delivery_callback('key', first, generation=3)
    adapter.register_post_delivery_callback('key', second, generation=3)
    await adapter._send_final_text(event, 'key', 'Answer.', {}, False, 0, results.append)
    await adapter._fire_post_delivery_callback('key', 3)
    assert results[0].success is True
    assert order == ['first', 'second']


@pytest.mark.asyncio
@pytest.mark.parametrize('silent', [False, True])
async def test_queued_first_response_passes_turn_identity_before_callback(summary_lane, silent):
    from types import MethodType, SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from gateway.platforms.base import SendResult
    from gateway.run_notifications import GatewayNotificationsMixin
    from gateway.run_turn import GatewayTurnMixin
    from gateway.voice_summary import SummaryTurn

    runner, adapter, source = summary_lane
    runner._run_agent_stream_confirmed_final_delivery = lambda *args, **kwargs: False
    runner._is_intentional_silence = lambda result, text: text == '[SILENT]'
    runner._silence_allowed_for_source = lambda *args: True
    runner._record_room_silence_decision = AsyncMock()
    runner._deliver_media_from_response = AsyncMock()
    runner._send_queued_final_text = MethodType(GatewayNotificationsMixin._send_queued_final_text, runner)
    runner._deliver_queued_first_response = MethodType(GatewayNotificationsMixin._deliver_queued_first_response, runner)
    adapter.send_final_ledgered = AsyncMock(return_value=(SendResult(success=True), adapter))
    order = []

    async def synth(*args):
        order.append('summary')
        return [], None

    async def callback():
        order.append('callback')

    adapter._synthesize_auto_tts.side_effect = synth
    runner._pop_post_delivery_callback = lambda *args: callback
    ctx = SimpleNamespace(source=source, session_key='key', session_id='sid', run_generation=3,
                          stream_consumer_holder=[None], mute_notification_reply=False,
                          persist_user_display_kind=None, reply_expected=None,
                          _status_thread_metadata={}, event_message_id='reply', inbound_message_id='inbound')
    result = {'final_response': '[SILENT]' if silent else 'Answer.'}
    with patch('gateway.run._strip_response_attachments_for_direct_send', side_effect=lambda text, adapter: text):
        await GatewayTurnMixin._run_agent_deliver_first_response(runner, ctx, adapter, result, result, None)
    assert order == (['callback'] if silent else ['summary', 'callback'])


@pytest.fixture
def summary_pipeline(summary_lane):
    """Synthetic I/O around the real outer handler, shaping, capture and delivery methods."""
    from types import MethodType, SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.run_turn import GatewayTurnMixin
    from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
    from gateway.run_notifications import GatewayNotificationsMixin
    from gateway.platforms.base import _reply_anchor_for_event

    runner, adapter, source = summary_lane
    for name in ('_hmwa_shape_agent_response', '_hmwa_deliver_turn_response',
                 '_deliver_turn_response_then_limit_offer', '_hmwa_agent_error_reply'):
        setattr(runner, name, MethodType(getattr(GatewayTurnPersistenceMixin, name), runner))
    runner._is_intentional_silence = GatewayTurnPersistenceMixin._is_intentional_silence
    runner._reply_anchor_for_event = _reply_anchor_for_event
    runner._STATUS_HINTS = GatewayTurnPersistenceMixin._STATUS_HINTS
    runner._silence_allowed_for_source = lambda *args: False
    runner._delivery_adapter_for = lambda source: adapter
    runner._should_send_voice_reply = lambda *args, **kwargs: False
    runner._clear_restart_failure_count = AsyncMock()
    runner.async_session_store = SimpleNamespace(clear_resume_pending=AsyncMock(), has_input_owner=AsyncMock(return_value=True))
    runner._hmwa_stop_typing_for_turn = AsyncMock()
    runner._hmwa_close_failed_turn = AsyncMock()
    runner._hmwa_pause_typing_after_silence = lambda *args: None
    runner._hmwa_prepend_reasoning = lambda result, text, source, silent: text
    runner._usage_window_chat_wording = lambda result, text: text
    runner._hmwa_runtime_footer_line = lambda *args: ''
    runner._hmwa_post_turn_hooks = AsyncMock()
    runner._hmwa_classify_turn_failure = lambda *args: (False, False, False)
    runner._hmwa_compression_exhaustion_reset = AsyncMock(side_effect=lambda result, text, entry, *args, **kwargs: (text, entry))
    runner._hmwa_persist_turn_transcript = AsyncMock()
    runner._record_room_silence_decision = AsyncMock()
    runner._note_bot_reply = lambda *args: None
    runner._hmwa_add_failed_turn_notice = lambda text, notice: text + '\n' + notice
    runner._clear_session_env = lambda tokens: None
    runner._get_proxy_url = lambda: 'synthetic-agent-boundary'
    runner._run_agent_stream_confirmed_final_delivery = GatewayTurnMixin._run_agent_stream_confirmed_final_delivery
    runner._send_queued_final_text = MethodType(GatewayNotificationsMixin._send_queued_final_text, runner)
    runner._deliver_queued_first_response = MethodType(GatewayNotificationsMixin._deliver_queued_first_response, runner)
    runner._deliver_media_from_response = AsyncMock()
    runner._pop_post_delivery_callback = lambda *args: None
    return runner, adapter, source


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('scenario', ['success', 'queued_merge', 'hook_failure', 'persistence_failure'])
async def test_f1_capture_to_strict_settlement(summary_pipeline, enabled, scenario):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import _preserve_queued_followup_history_offset
    from gateway.run_turn import GatewayTurnMixin
    from gateway.run_turn_runner import TurnRunner
    from gateway.session_results import execution_result, prepare_result
    from gateway.voice_summary import current_summary_turn, summary_scope, take_final_summary
    from persistence.sqlite.authority._runtime import _json
    from persistence.sqlite.conversation._store.terminal import encode_result, load_result

    runner, adapter, source = summary_pipeline
    runner.session_store.voice_summary_enabled = lambda key, sid: enabled
    entry = SimpleNamespace(session_id='sid')
    prepared = SimpleNamespace(history=[], message_text='synthetic', context_prompt='',
                               title_user_message=None, persist_user_message=None, persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner='owner', persistence_session_id='sid')
    setup = (source, entry, 'key', prepared, [], {}, (None, source))
    event = MessageEvent(text='synthetic', source=source, message_id='inbound')
    adapter.send_final_ledgered = AsyncMock(return_value=(SendResult(success=True), adapter))
    leaves, turns, returned = [], [], []

    async def model_boundary(**kwargs):
        # Real TurnRunner.run_sync performs capture. Only model execution is replaced.
        turn_runner = object.__new__(TurnRunner)
        turn_runner._runner = runner
        turn_runner._ctx = SimpleNamespace(source=source, session_key=None, session_id=None)
        answer = 'First answer.' if not leaves else 'Leaf answer.'
        result = {'final_response': answer, 'completed': True, 'history_offset': len(leaves),
                  'messages': [{'role': 'user', 'content': kwargs['message']},
                               {'role': 'assistant', 'content': answer}]}
        turn_runner._run_sync_scoped = lambda: result
        captured = turn_runner.run_sync()
        leaves.append(captured)
        turns.append(current_summary_turn())
        return captured

    runner._run_agent_via_proxy = model_boundary

    async def run(**kwargs):
        first = await GatewayTurnMixin._run_agent_inner(runner, **kwargs)
        result = first
        if scenario == 'queued_merge':
            ctx = SimpleNamespace(source=source, session_key='key', session_id='sid', run_generation=3,
                                  stream_consumer_holder=[None], mute_notification_reply=False,
                                  persist_user_display_kind=None, reply_expected=None,
                                  _status_thread_metadata={}, event_message_id='reply', inbound_message_id='inbound')
            await GatewayTurnMixin._run_agent_deliver_first_response(runner, ctx, adapter, first, first, None)
            leaf = await GatewayTurnMixin._run_agent_inner(runner, **{**kwargs, 'message': 'followup'})
            result = _preserve_queued_followup_history_offset(first, leaf)
            assert result is not leaf
        returned.append(result)
        return result

    runner._run_agent = run
    if scenario == 'hook_failure':
        runner._hmwa_post_turn_hooks.side_effect = RuntimeError('synthetic hook failure')
    if scenario == 'persistence_failure':
        runner._hmwa_persist_turn_transcript.side_effect = RuntimeError('synthetic persistence failure')
    captured = {}
    capture_token = execution_result.set(captured)
    previous_scope = summary_scope.get()
    try:
        with patch('gateway.run_turn_setup_guard.run_preagent_setup', AsyncMock(return_value=(setup, None))), \
             patch('gateway.run._strip_response_attachments_for_direct_send', side_effect=lambda text, adapter: text):
            reply = await GatewayTurnMixin._handle_message_with_agent(runner, event, source, 'key', 3)
        assert summary_scope.get() is previous_scope
        assert captured['result'] is leaves[-1]
        # The real projection, terminal codec and strict authority JSON encoder must all accept
        # captured aliases, merged returns, and error-path capture without late sanitizing pops.
        for result in [*leaves, *returned, captured['result']]:
            outcome, projected = prepare_result({'payload': {'text': 'synthetic'}}, reply, 'completed', {'result': result})
            decoded = load_result(_json(encode_result(projected)))
            assert outcome == 'completed'
            assert decoded['result']['final_response'] == result['final_response']
            assert '_voice_summary_turn' not in decoded['result']
        if scenario.endswith('failure'):
            assert reply != leaves[-1]['final_response']
            assert take_final_summary(runner, event, 'key') is None
            assert adapter._synthesize_auto_tts.await_count == 0
        else:
            assert reply == leaves[-1]['final_response']
            armed = take_final_summary(runner, event, 'key')
            assert armed is turns[-1]
            if scenario == 'queued_merge':
                assert turns[0] is not turns[1]
                assert turns[0].attempted is enabled
                assert not turns[1].attempted
                assert adapter._synthesize_auto_tts.await_count == int(enabled)
    finally:
        execution_result.reset(capture_token)


@pytest.mark.asyncio
@pytest.mark.parametrize('delivery', ['commentary', 'draft', 'declined', 'mismatch', 'uncertain'])
async def test_f2_real_consumer_durable_final(summary_lane, delivery):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.platforms.base import SendResult
    from gateway.run_turn import GatewayTurnMixin
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
    from gateway.voice_summary import certain_stream

    runner, adapter, source = summary_lane
    adapter.send = AsyncMock(return_value=SendResult(success=delivery != 'declined', message_id='commentary'))
    adapter.send_draft = AsyncMock(return_value=SendResult(success=True))
    consumer = GatewayStreamConsumer(adapter, source.chat_id, StreamConsumerConfig(cursor=''))
    if delivery == 'draft':
        consumer._draft_id = 1
        await consumer._send_draft_frame('Answer.')
    else:
        await consumer._send_commentary('Different.' if delivery == 'mismatch' else 'Answer.')
    if delivery == 'uncertain':
        consumer._delivery_uncertain = True
    assert not consumer.final_response_sent
    assert not consumer.final_content_delivered
    assert certain_stream(consumer, 'Answer.') is (delivery == 'commentary')
    runner._delivery_adapter_for = lambda source: adapter
    runner._run_agent_stream_confirmed_final_delivery = GatewayTurnMixin._run_agent_stream_confirmed_final_delivery
    ctx = SimpleNamespace(stream_consumer_holder=[consumer], source=source, session_key='key',
                          mute_notification_reply=False, _status_thread_metadata={}, event_message_id='reply')
    await GatewayTurnMixin._run_agent_mark_streamed_delivery(runner, {'final_response': 'Answer.'}, ctx)
    assert adapter._synthesize_auto_tts.await_count == int(delivery == 'commentary')


@pytest.mark.asyncio
@pytest.mark.parametrize('text,allowed', [('[SILENT]', False), ('[SILENT]', True), ('Answer.', False)])
async def test_f3_shape_then_positive_delivery(summary_pipeline, text, allowed):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent

    runner, adapter, source = summary_pipeline
    runner._silence_allowed_for_source = lambda *args: allowed
    entry = SimpleNamespace(session_id='sid')
    result = {'final_response': text, 'messages': [], 'completed': True}
    response, silent, messages = await runner._hmwa_shape_agent_response(
        result, source, [], entry, 'key', 'key', 3, 'sid', 'telegram', time.time())
    event = MessageEvent(text='synthetic', source=source, message_id='inbound')
    output = await runner._hmwa_deliver_turn_response(
        event, source, entry, 'key', 3, result, messages, response, '', silent)
    adapter.send_final_ledgered = AsyncMock(return_value=(SendResult(success=True), adapter))
    if output:
        await adapter._send_final_text(event, 'key', output, {}, False, 0, lambda result: None)
    if text == '[SILENT]' and not allowed:
        assert output and output != '[SILENT]'
        adapter.send_final_ledgered.assert_awaited_once()
    elif allowed:
        assert not output
        adapter.send_final_ledgered.assert_not_awaited()
    else:
        assert output == 'Answer.'
    assert adapter._synthesize_auto_tts.await_count == int(text == 'Answer.')


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [
    'exception', 'length', 'content_filter', 'incomplete', 'tool_calls', None,
    'empty', 'malformed', 'no_choices', 'refusal', 'tool_with_text', 'incomplete_status',
])
async def test_invalid_model_result_reports_generic_notice(summary_lane, summary_model, failure):
    from types import SimpleNamespace
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    message = SimpleNamespace(content='Partial answer.')
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop', message=message)])
    if failure == 'exception':
        summary_model.side_effect = RuntimeError('private provider detail')
    elif failure == 'empty':
        message.content = '  '
    elif failure == 'malformed':
        message.content = {'text': 'not a text response'}
    elif failure == 'no_choices':
        response.choices = []
    elif failure == 'refusal':
        message.refusal = 'private refusal detail'
    elif failure == 'tool_with_text':
        message.tool_calls = [{'id': 'unexpected'}]
    elif failure == 'incomplete_status':
        response.status = 'incomplete'
    else:
        response.choices[0].finish_reason = failure
    summary_model.return_value = response
    turn = SummaryTurn('key', 'sid', 3)
    await speak_summary(runner, adapter, source, turn, 'Full answer.', {'thread_id': 'thread'}, 'reply')
    await speak_summary(runner, adapter, source, turn, 'Full answer.', {}, None)
    assert summary_model.await_count == 1
    adapter._synthesize_auto_tts.assert_not_awaited()
    adapter.send_voice.assert_not_awaited()
    adapter.send.assert_awaited_once_with(
        chat_id=source.chat_id, content='Spoken summary unavailable; the full response is above.',
        metadata={'thread_id': 'thread'}, reply_to='reply')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['disabled', 'generation', 'session', 'cancel'])
@pytest.mark.parametrize('fails', [False, True])
async def test_late_model_results_cannot_emit(summary_lane, summary_model, change, fails):
    import asyncio
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    entered, release = asyncio.Event(), asyncio.Event()
    response = summary_model.return_value

    async def model(**kwargs):
        entered.set()
        await release.wait()
        if fails:
            raise RuntimeError('private failure')
        return response

    summary_model.side_effect = model
    turn = SummaryTurn('key', 'sid', 3)
    task = asyncio.create_task(speak_summary(runner, adapter, source, turn, 'Answer.', {}, None))
    await entered.wait()
    # A concurrent final receipt cannot claim a second model request.
    await speak_summary(runner, adapter, source, turn, 'Answer.', {}, None)
    if change == 'cancel':
        task.cancel()
    elif change == 'generation':
        runner._is_session_run_current = lambda key, generation: False
    elif change == 'session':
        runner.session_store.voice_summary_enabled = lambda key, sid: sid == 'replacement'
    else:
        runner.session_store.voice_summary_enabled = lambda key, sid: False
    release.set()
    if change == 'cancel':
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    assert summary_model.await_count == 1
    adapter._synthesize_auto_tts.assert_not_awaited()
    adapter.send_voice.assert_not_awaited()
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_auxiliary_request_enters_source_scope_before_model(summary_lane, summary_model):
    from contextlib import asynccontextmanager
    from contextvars import ContextVar
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    bound = ContextVar('summary_test_profile', default=None)
    response = summary_model.return_value
    turn = SummaryTurn('key', 'sid', 3)
    observed = []

    @asynccontextmanager
    async def source_scope(actual_source):
        assert actual_source is source
        assert turn.attempted
        token = bound.set('source-profile')
        try:
            yield
        finally:
            bound.reset(token)

    async def model(**kwargs):
        observed.append(bound.get())
        return response

    runner._async_profile_scope_for_source = source_scope
    summary_model.side_effect = model
    await speak_summary(runner, adapter, source, turn, 'Answer.', {}, None)
    assert observed == ['source-profile']
    assert bound.get() is None
    adapter._synthesize_auto_tts.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['empty_synthesis', 'synthesis_error', 'send_error', 'declined_audio'])
async def test_speech_failure_reports_notice_and_cleans_files(summary_lane, tmp_path, failure):
    from gateway.platforms.base import SendResult
    from gateway.voice_summary import SummaryTurn, speak_summary

    runner, adapter, source = summary_lane
    path = tmp_path / 'summary.ogg'
    path.write_bytes(b'synthetic')
    adapter._synthesize_auto_tts.return_value = ([str(path)], str(path))
    if failure == 'empty_synthesis':
        adapter._synthesize_auto_tts.return_value = ([], str(path))
    elif failure == 'synthesis_error':
        path.unlink()
        adapter._synthesize_auto_tts.side_effect = RuntimeError('private detail')
    elif failure == 'send_error':
        adapter.send_voice.side_effect = RuntimeError('private detail')
    else:
        adapter.send_voice.return_value = SendResult(success=False)
    await speak_summary(runner, adapter, source, SummaryTurn('key', 'sid', 3), 'Answer.', {}, None)
    assert not path.exists()
    adapter.send.assert_awaited_once_with(
        chat_id=source.chat_id, content='Spoken summary unavailable; the full response is above.',
        metadata={}, reply_to=None)
