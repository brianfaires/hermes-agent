"""Fork: Discord ``/new`` under a channel listed in ``discord.new_session_thread_channels`` moves the fresh
session into a new thread under that channel; ``/reset`` (and the reset-policy plugin's text-free
reset) stay in place, as does ``/new`` anywhere not opted in.

Drives the REAL ``_handle_reset_command`` against a real multiplexed runtime (session store in the
test HERMES_HOME); only the Discord adapter is a fake recording what the gateway asks of it.
"""
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_runtime import initialize_gateway_runtime
from gateway.runtime_ownership import process_ownership
from gateway.session import SessionSource
from gateway.session_ingress_context import native_callback, register_transport_home
from persistence_assembly import close_stores_under

SUNNY = '1498'      # opted-in parent channel
ELSEWHERE = '2000'  # a channel that is not
NEW_THREAD = '9001'


class _Threads:
    def __init__(self):
        self.marked = []

    async def mark_async(self, thread_id):
        self.marked.append(thread_id)


class _FakeDiscord:
    def __init__(self, channels, fail=False):
        self.config = SimpleNamespace(extra={'new_session_thread_channels': channels})
        self.fail = fail
        self.opened, self.sent, self.turns = [], [], []
        self._threads = _Threads()

    async def create_session_thread(self, parent_chat_id, name):
        self.opened.append((parent_chat_id, name))
        if self.fail:
            raise RuntimeError('Missing Permissions')
        return NEW_THREAD

    async def create_handoff_thread(self, parent_chat_id, name):
        raise AssertionError('/new must not use the handoff opener: it posts a seed message on failure')

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, str(content)))

    async def handle_message(self, event):
        self.turns.append(event)


@pytest_asyncio.fixture
async def runtime(tmp_path, monkeypatch):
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
        runner._is_user_authorized_for_source = lambda *a, **k: True
        yield runner, root
    finally:
        for authority in list(getattr(runner, 'session_authorities', []) or []):
            close_stores_under(authority.persistence.scope.profile_dir)
        for _, home in homes:
            process_ownership.release(home)


def _bind(runner, adapter, **source_fields):
    runner.adapters = {Platform.DISCORD: adapter}
    source = SessionSource(platform=Platform.DISCORD, user_id='u1', user_name='brian', **source_fields)
    source._transport_adapter_ref = weakref.ref(adapter)
    return source


def _in_sunny_thread(runner, adapter):
    return _bind(runner, adapter, chat_id='5555', chat_type='thread', thread_id='5555', parent_chat_id=SUNNY)


async def _send(runner, root, source, text):
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id='m1')
    with native_callback(runner, event, root, None):
        return await runner._handle_reset_command(event)


def _thread_source(source):
    return SessionSource(platform=Platform.DISCORD, chat_id=NEW_THREAD, chat_type='thread', thread_id=NEW_THREAD,
                         parent_chat_id=SUNNY, user_id='u1', user_name='brian')


@pytest.mark.asyncio
async def test_new_in_sunny_thread_opens_a_new_thread_for_the_fresh_session(runtime):
    runner, root = runtime
    adapter = _FakeDiscord(f'{SUNNY},{ELSEWHERE}')
    source = _in_sunny_thread(runner, adapter)
    old = (await runner.async_session_store.get_or_create_session(source)).session_id

    reply = await _send(runner, root, source, '/new')

    assert [parent for parent, _ in adapter.opened] == [SUNNY]
    assert adapter.opened[0][1].startswith('Chat - ')
    assert adapter._threads.marked == [NEW_THREAD]  # follow-ups there need no @mention
    # The new-session notice goes into the new thread; the chat /new came from gets nothing more.
    assert [chat for chat, _ in adapter.sent] == [NEW_THREAD]
    assert reply is None
    # The previous conversation ended as with any /new; the thread starts its own fresh session.
    assert (await runner.async_session_store.get_or_create_session(source)).session_id != old
    thread_sid = (await runner.async_session_store.get_or_create_session(_thread_source(source))).session_id
    assert thread_sid != old


@pytest.mark.asyncio
async def test_new_with_a_prompt_runs_it_in_the_new_thread(runtime):
    runner, root = runtime
    adapter = _FakeDiscord([int(SUNNY)])  # YAML list of ints works like the CSV string
    source = _bind(runner, adapter, chat_id=SUNNY, chat_type='group')

    reply = await _send(runner, root, source, '/new plan my week')

    assert reply is None  # nothing back to the channel: Discord shows the new thread there
    assert [parent for parent, _ in adapter.opened] == [SUNNY]
    assert [chat for chat, _ in adapter.sent] == [NEW_THREAD]  # banner before the turn
    [turn] = adapter.turns
    assert (turn.text, turn.source.chat_id, turn.source.chat_type, turn.source.parent_chat_id) == (
        'plan my week', NEW_THREAD, 'thread', SUNNY)
    # The turn is answered by the bot that opened the thread.
    assert turn.source._transport_adapter_ref() is adapter


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['/reset', ''])  # '' = the reset-policy plugin's text-free reset
async def test_reset_stays_in_place(runtime, text):
    runner, root = runtime
    adapter = _FakeDiscord(SUNNY)
    source = _in_sunny_thread(runner, adapter)

    reply = await _send(runner, root, source, text)

    assert adapter.opened == [] and adapter.sent == []
    assert '<#' not in reply


@pytest.mark.asyncio
@pytest.mark.parametrize('channels, fail', [
    ('', False),         # nothing opted in (the default)
    (ELSEWHERE, False),  # another channel opted in
    (SUNNY, True),       # opted in, but Discord refused the thread
])
async def test_new_stays_in_place_unless_opted_in_and_opened(runtime, channels, fail):
    runner, root = runtime
    adapter = _FakeDiscord(channels, fail=fail)
    source = _in_sunny_thread(runner, adapter)

    reply = await _send(runner, root, source, '/new')

    assert adapter.opened == ([(SUNNY, adapter.opened[0][1])] if fail else [])
    assert adapter.sent == [] and '<#' not in reply


@pytest.mark.asyncio
async def test_new_in_a_thread_it_just_auto_created_stays_there(runtime):
    runner, root = runtime
    adapter = _FakeDiscord(SUNNY)
    source = _in_sunny_thread(runner, adapter)
    source.auto_thread_created = True  # a typed "/new" in #sunny already got its own new thread

    await _send(runner, root, source, '/new')

    assert adapter.opened == []


class _Parent:
    def __init__(self, fail=False):
        self.calls, self.sent, self.fail = [], [], fail

    async def create_thread(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError('Missing Permissions')
        return SimpleNamespace(id=int(NEW_THREAD))

    async def send(self, *args, **kwargs):
        self.sent.append(args)
        return SimpleNamespace(create_thread=self.create_thread)


def _discord_adapter(parent):
    from gateway.config import PlatformConfig
    from tests.gateway.test_discord_slash_commands import DiscordAdapter

    adapter = DiscordAdapter(PlatformConfig(enabled=True, token='fake'))
    adapter._client = SimpleNamespace(get_channel=lambda channel_id: parent if channel_id == int(SUNNY) else None)
    adapter._is_forum_parent = lambda _parent: False
    return adapter


@pytest.mark.asyncio
async def test_discord_session_thread_is_public():
    """A message-less ``create_thread`` is private unless typed; the /new thread must be public."""
    import plugins.platforms.discord.adapter as discord_adapter

    parent = _Parent()
    assert await _discord_adapter(parent).create_session_thread(SUNNY, 'Chat - 2026-12-12 13:05') == NEW_THREAD
    [kwargs] = parent.calls
    assert kwargs['name'] == 'Chat - 2026-12-12 13:05'
    assert kwargs['type'] == discord_adapter.discord.ChannelType.public_thread


@pytest.mark.asyncio
async def test_discord_session_thread_refused_posts_no_seed_message():
    """Upstream's handoff opener falls back to posting a seed message in the channel; the /new opener
    raises instead (so /new resets in place) and posts nothing."""
    parent = _Parent(fail=True)
    with pytest.raises(RuntimeError):
        await _discord_adapter(parent).create_session_thread(SUNNY, 'Chat - 2026-12-12 13:05')
    assert len(parent.calls) == 1 and parent.sent == []


@pytest.mark.asyncio
async def test_discord_session_thread_under_a_forum_stays_in_place():
    """A forum post needs a starter message, so /new under a forum raises before posting anything."""
    parent = _Parent()
    adapter = _discord_adapter(parent)
    adapter._is_forum_parent = lambda _parent: True
    with pytest.raises(ValueError):
        await adapter.create_session_thread(SUNNY, 'Chat - 2026-12-12 13:05')
    assert parent.calls == [] and parent.sent == []


@pytest.mark.asyncio
async def test_new_on_a_secondary_profile_bot_opens_the_thread_on_that_bot(runtime):
    """Multiplexed: the thread, its banner and the prompt go through the bot that received /new (the
    beta profile's adapter), never the primary profile's adapter for the platform."""
    runner, root = runtime
    primary = _FakeDiscord(SUNNY)
    beta = _FakeDiscord(SUNNY)
    runner.adapters = {Platform.DISCORD: primary}
    runner._profile_adapters = {'beta': {Platform.DISCORD: beta}}
    source = SessionSource(platform=Platform.DISCORD, user_id='u1', user_name='brian', chat_id=SUNNY,
                           chat_type='group', profile='beta')
    source._transport_adapter_ref = weakref.ref(beta)

    await _send(runner, root, source, '/new hello')

    assert primary.opened == [] and primary.sent == [] and primary.turns == []
    assert [parent for parent, _ in beta.opened] == [SUNNY]
    assert [chat for chat, _ in beta.sent] == [NEW_THREAD]
    assert [turn.text for turn in beta.turns] == ['hello']
