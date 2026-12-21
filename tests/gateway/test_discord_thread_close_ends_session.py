"""Archiving, closing or locking a Discord thread ends the Hermes session bound to it.

Adapter half: ``on_thread_update`` turns an open thread's archive/lock into ``thread_closed``,
whether or not a plugin subscribes. Runner half: ``thread_closed`` runs /new's conversation
boundary on every route of that thread (shared or per-user), with no reply and no actor check.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, build_session_key
from tests.gateway.test_discord_platform_events import _adapter, _capture, _thread_obj


def _thread(*, archived=False, locked=False, name="t", owner_id=777):
    t = _thread_obj(name=name, owner_id=owner_id)
    t.archived = archived
    t.locked = locked
    return t


@pytest.fixture
def no_subscriber(monkeypatch):
    monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda _name: False)


class TestAdapterThreadClosed:
    def test_archive_fires_thread_closed_without_subscriber(self, no_subscriber):
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(), _thread(archived=True)))

        assert len(seen) == 1
        event, source = seen[0]
        assert event == {
            "platform": "discord",
            "event_type": "thread_closed",
            "payload": {"thread_id": "321", "parent_chat_id": "555", "archived": True, "locked": False},
        }
        assert (source.chat_id, source.thread_id, source.chat_type) == ("321", "321", "thread")
        assert source.parent_chat_id == "555"  # channel-scoped profile routes can match

    def test_lock_fires_thread_closed(self, no_subscriber):
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(), _thread(locked=True)))

        assert [e["payload"]["locked"] for e, _ in seen] == [True]

    def test_lock_of_archived_thread_does_not_fire_again(self, no_subscriber):
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(archived=True), _thread(archived=True, locked=True)))

        assert seen == []

    def test_unarchive_and_other_updates_do_not_fire(self, no_subscriber):
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(archived=True), _thread()))
        asyncio.run(a._on_platform_thread_update(_thread(), _thread()))

        assert seen == []

    def test_rename_and_archive_in_one_update_fire_both(self, monkeypatch):
        monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda _name: True)
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(name="a"), _thread(name="b", archived=True)))

        assert [e["event_type"] for e, _ in seen] == ["thread_renamed", "thread_closed"]

    def test_missing_owner_drops(self, no_subscriber):
        a = _adapter()
        seen = _capture(a)

        asyncio.run(a._on_platform_thread_update(_thread(), _thread(archived=True, owner_id=None)))

        assert seen == []


def _thread_source(thread_id="321", user_id="777") -> SessionSource:
    return SessionSource(platform=Platform.DISCORD, chat_id=thread_id, chat_type="thread",
                         thread_id=thread_id, user_id=user_id)


def _entry(source: SessionSource, session_id: str, *, per_user=False) -> SessionEntry:
    key = build_session_key(source, thread_sessions_per_user=per_user)
    return SessionEntry(session_key=key, session_id=session_id, created_at=datetime.now(),
                        updated_at=datetime.now(), origin=source, platform=Platform.DISCORD,
                        chat_type="thread")


def _runner(entries, *, per_user=False):
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="***")})
    runner.config.thread_sessions_per_user = per_user
    store = MagicMock()
    store._entries = {e.session_key: e for e in entries}
    store.list_sessions.side_effect = lambda *a, **k: list(store._entries.values())
    store._generate_session_key.side_effect = lambda s: build_session_key(s, thread_sessions_per_user=per_user)
    store._has_active_processes_safe.return_value = False
    runner.session_store = store
    runner._running_agents = {}
    runner._end_route_conversation = AsyncMock(
        side_effect=lambda source, key, **_: (store._entries[key].session_id,
                                              SimpleNamespace(session_id="fresh-" + key[-3:]), 0))
    runner._fire_plugin_session_reset = AsyncMock()
    return runner


class TestRunnerEndsThreadSessions:
    def test_closed_thread_ends_its_shared_session_only(self):
        mine, other = _entry(_thread_source(), "s-mine"), _entry(_thread_source("3210"), "s-other")
        runner = _runner([mine, other])

        ended = asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False))

        assert ended == 1
        runner._end_route_conversation.assert_awaited_once()
        origin, key = runner._end_route_conversation.await_args.args
        assert key == mine.session_key and origin is mine.origin
        runner._fire_plugin_session_reset.assert_awaited_once()

    def test_per_user_thread_sessions_all_end(self):
        a = _entry(_thread_source(user_id="1"), "s-a", per_user=True)
        b = _entry(_thread_source(user_id="2"), "s-b", per_user=True)
        elsewhere = _entry(_thread_source("999", user_id="1"), "s-x", per_user=True)
        runner = _runner([a, b, elsewhere], per_user=True)

        ended = asyncio.run(runner._end_closed_thread_sessions(_thread_source(user_id="777"), locked=True))

        assert ended == 2
        keys = {c.args[1] for c in runner._end_route_conversation.await_args_list}
        assert keys == {a.session_key, b.session_key}

    def test_archive_mid_turn_keeps_session_but_lock_ends_it(self):
        mine = _entry(_thread_source(), "s-mine")
        runner = _runner([mine])
        runner._running_agents[mine.session_key] = object()

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False)) == 0
        runner._end_route_conversation.assert_not_awaited()

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=True)) == 1

    def test_archive_keeps_session_with_background_work(self, monkeypatch):
        mine = _entry(_thread_source(), "s-mine")
        runner = _runner([mine])
        runner.session_store._has_active_processes_safe.return_value = True

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False)) == 0

        runner.session_store._has_active_processes_safe.return_value = False
        monkeypatch.setattr("agent.subagents.background.has_live_for_session",
                            lambda **kw: kw == {"session_key": mine.session_key, "parent_session_id": "s-mine"})
        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False)) == 0
        runner._end_route_conversation.assert_not_awaited()

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=True)) == 1

    def test_already_ended_unused_session_is_not_churned(self):
        fresh = _entry(_thread_source(), "s-fresh")
        fresh.is_fresh_reset = True
        runner = _runner([fresh])

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=True)) == 0
        runner._end_route_conversation.assert_not_awaited()

    def test_end_messages_are_not_posted_into_the_closed_thread(self):
        runner = _runner([_entry(_thread_source(), "s-mine")])

        asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False))

        assert runner._end_route_conversation.await_args.kwargs == {"deliver_end_messages": False}

    def test_no_bound_session_is_a_no_op(self):
        runner = _runner([_entry(_thread_source("888"), "s-other")])

        assert asyncio.run(runner._end_closed_thread_sessions(_thread_source(), locked=False)) == 0
        runner._end_route_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_thread_close_runs_new_session_boundary_end_to_end():
    """The real /new boundary runs: the route rotates and its session-scoped overrides go."""
    from gateway.run import GatewayRunner

    source = _thread_source()
    entry = _entry(source, "s-mine")
    key = entry.session_key
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="***")})
    runner.adapters = {Platform.DISCORD: MagicMock(send=AsyncMock())}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner._session_model_overrides = {key: {"model": "gpt-4o"}}
    runner._pending_model_notes = {}
    runner._background_tasks = set()
    fresh = SessionEntry(session_key=key, session_id="s-fresh", created_at=datetime.now(),
                         updated_at=datetime.now(), origin=source, platform=Platform.DISCORD, chat_type="thread")
    runner.session_store = MagicMock()
    runner.session_store._entries = {key: entry}
    runner.session_store.list_sessions.return_value = [entry]
    runner.session_store.reset_session.return_value = fresh
    runner.session_store._has_active_processes_safe.return_value = False
    runner.session_store._profile_home_for_key.return_value = None
    runner._finalize_session_off_loop = AsyncMock(return_value=["goodbye from a plugin"])
    runner._deliver_session_end_messages = AsyncMock()
    runner.session_store._generate_session_key.side_effect = lambda s: build_session_key(s)
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._session_db = None
    runner._agent_cache_lock = None
    runner._is_user_authorized = lambda _source: True

    assert await runner._end_closed_thread_sessions(source, locked=False) == 1

    runner.session_store.reset_session.assert_called_once_with(key)
    assert key not in runner._session_model_overrides
    runner.adapters[Platform.DISCORD].send.assert_not_awaited()  # no reply into the closed thread
    runner._finalize_session_off_loop.assert_awaited_once()
    runner._deliver_session_end_messages.assert_not_awaited()  # posting would reopen the thread


@pytest.mark.asyncio
async def test_new_still_posts_session_end_messages():
    """Only the thread-close path holds end messages back; /new's default delivers them."""
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner._finalize_session_off_loop = AsyncMock(return_value=["bye"])
    runner._deliver_session_end_messages = AsyncMock()
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    runner.session_store = MagicMock()
    runner.session_store._profile_home_for_key.return_value = None
    runner._async_profile_scope_for_source = MagicMock(return_value=_null_async_scope())
    source = _thread_source()

    await runner._fire_session_reset_hooks(source, "k", "old", "new")

    runner._deliver_session_end_messages.assert_awaited_once_with(["bye"], source=source, session_key="k")


def _null_async_scope():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def scope():
        yield

    return scope()


class TestPlatformEventBoundary:
    def _runner(self):
        from gateway.run import GatewayRunner

        runner = object.__new__(GatewayRunner)
        runner._end_closed_thread_sessions = AsyncMock(return_value=1)
        runner._is_user_authorized = lambda _source: False  # the bot owns its auto-threads
        return runner

    def test_thread_closed_ends_sessions_without_an_authorized_actor(self, no_subscriber):
        runner = self._runner()
        a = _adapter()
        a.set_platform_event_handler(runner._handle_gateway_platform_event)

        asyncio.run(a._on_platform_thread_update(_thread(), _thread(locked=True)))

        runner._end_closed_thread_sessions.assert_awaited_once()
        source = runner._end_closed_thread_sessions.await_args.args[0]
        assert source.thread_id == "321"
        assert runner._end_closed_thread_sessions.await_args.kwargs == {"locked": True}

    def test_end_failure_is_contained_and_hooks_stay_gated(self, monkeypatch):
        runner = self._runner()
        runner._end_closed_thread_sessions = AsyncMock(side_effect=RuntimeError("boom"))
        invoked = MagicMock()
        monkeypatch.setattr("hermes_cli.lifecycle.has_hook", lambda _name: True)
        monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoked)
        event = {"platform": "discord", "event_type": "thread_closed",
                 "payload": {"thread_id": "321", "parent_chat_id": None, "archived": True, "locked": False}}

        asyncio.run(runner._handle_gateway_platform_event(event, _thread_source()))  # no raise

        invoked.assert_not_called()  # unauthorized owner: no plugin publication

    def test_other_events_do_not_end_sessions(self):
        runner = self._runner()
        event = {"platform": "discord", "event_type": "thread_renamed", "payload": {}}

        asyncio.run(runner._handle_gateway_platform_event(event, _thread_source()))

        runner._end_closed_thread_sessions.assert_not_awaited()


def test_secondary_bot_event_runs_in_its_routed_runtime_scope(monkeypatch):
    """A secondary bot routed to another runtime profile ends that runtime's sessions (#139726)."""
    from contextlib import contextmanager
    from pathlib import Path

    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: Path("/profiles/bot"))
    runner._canonicalize = lambda source, **_: SimpleNamespace(runtime_home=Path("/profiles/runtime"))
    scopes = []

    @contextmanager
    def scope(home, *_secrets, **_prepared):
        scopes.append(home)
        yield

    monkeypatch.setattr("gateway.run._profile_runtime_scope", scope)
    runner._handle_gateway_platform_event = AsyncMock()
    handler = runner._make_profile_platform_event_handler("bot")

    asyncio.run(handler({"platform": "discord", "event_type": "thread_closed", "payload": {}}, _thread_source()))

    assert set(scopes) == {Path("/profiles/runtime")}  # prepared off the loop, then bound
    runner._handle_gateway_platform_event.assert_awaited_once()
