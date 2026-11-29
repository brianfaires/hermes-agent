"""Fork: ``/new <prompt>`` resets, then runs <prompt> as the new session's first turn.

The follow-up is the command event's own turn (the /retry re-send pattern), so it must
prepare natively with the command's provenance under a multiplexed session authority.
"""
import weakref
from pathlib import Path

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_runtime import initialize_gateway_runtime
from gateway.runtime_ownership import process_ownership
from gateway.session import SessionSource
from gateway.session_envelope import prepare_native
from gateway.session_ingress_context import native_callback, register_transport_home
from gateway.slash_commands_session import new_session_prompt
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import close_stores_under


class _FakeAdapter:
    """Weakref-able adapter stand-in; only identity-compared by the code under test."""


def _event(text, source):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id='m1')


@pytest_asyncio.fixture
async def runner_and_source(tmp_path, monkeypatch):
    root = tmp_path / '.hermes'
    root.mkdir(mode=0o700)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('HERMES_HOME', str(root))
    beta = root / 'profiles' / 'beta'
    beta.mkdir(parents=True, mode=0o700)
    (beta / 'config.yaml').write_text('{}')
    homes = [('default', root), ('beta', beta)]
    config = GatewayConfig()
    config.multiplex_profiles = True
    config._runtime_profile_homes = tuple(homes)
    runner = GatewayRunner(config)
    process_ownership.reserve([home for _, home in homes])
    try:
        await initialize_gateway_runtime(runner)
        register_transport_home(runner, None, root)
        adapter = _FakeAdapter()
        runner.adapters = {Platform.DISCORD: adapter}
        runner._is_user_authorized_for_source = lambda *a, **k: True
        source = SessionSource(platform=Platform.DISCORD, chat_id='c1', chat_type='dm',
                               user_id='u1', user_name='brian')
        source._transport_adapter_ref = weakref.ref(adapter)
        yield runner, source, root
    finally:
        for authority in list(getattr(runner, 'session_authorities', []) or []):
            close_stores_under(authority.persistence.scope.profile_dir)
        for _, home in homes:
            process_ownership.release(home)


def test_only_new_with_text_is_a_prompt():
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='c', chat_type='dm', user_id='u')
    assert new_session_prompt(_event('/new  hello there ', source)) == 'hello there'
    assert new_session_prompt(_event('/new', source)) == ''
    assert new_session_prompt(_event('/reset my title', source)) == ''


@pytest.mark.asyncio
async def test_new_prompt_runs_as_first_turn_of_the_new_session(runner_and_source):
    runner, source, root = runner_and_source
    old = (await runner.async_session_store.get_or_create_session(source)).session_id
    order = []

    async def ack(src, text, label):
        order.append(('banner', label))

    async def spy_handle_message(turn):
        try:
            payload = await prepare_native(runner, turn)
            proven = payload['native_text_v1'].get('provenance') is not None
        except AuthorityRefusal as exc:
            proven = exc.reason
        sid = (await runner.async_session_store.get_or_create_session(turn.source)).session_id
        order.append(('turn', turn.text, proven, sid != old))
        return 'agent reply'

    runner._send_command_ack = ack
    runner._handle_message = spy_handle_message
    event = _event('/new hello', source)
    with native_callback(runner, event, root, None):
        reply = await runner._handle_reset_command(event)

    assert reply == 'agent reply'
    assert order == [('banner', '/new'), ('turn', 'hello', True, True)]


@pytest.mark.asyncio
async def test_reset_with_title_sends_no_prompt(runner_and_source):
    runner, source, root = runner_and_source

    async def no_turn(turn):
        raise AssertionError('a titled /reset must not start a turn')

    runner._handle_message = no_turn
    event = _event('/reset my title', source)
    with native_callback(runner, event, root, None):
        reply = await runner._handle_reset_command(event)
    assert isinstance(reply, str) and reply


@pytest.mark.asyncio
async def test_prompted_new_skips_destructive_confirmation(runner_and_source):
    runner, source, _root = runner_and_source
    calls = []

    async def confirm(*a, **k):
        calls.append('confirm')
        return True, 'confirm?'

    async def reset(event):
        calls.append(('reset', event.text))
        return 'done'

    runner._hm_confirm_destructive = confirm
    runner._handle_reset_command = reset
    key = runner._session_key_for_source(source)
    assert await runner._hm_cmd_new(_event('/new hello', source), source, key) == (True, 'done')
    assert await runner._hm_cmd_new(_event('/new', source), source, key) == (True, 'confirm?')
    assert calls == [('reset', '/new hello'), 'confirm']
