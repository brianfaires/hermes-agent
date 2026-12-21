"""``session.active_list`` reads ``waiting`` while a viewer request holds the turn.

A TUI kept a session working in the background (``/new`` mid-turn) and polls this verb to tell the
user when that session needs an answer. Clarify batches, sudo, secret and vault prompts are viewer
requests (``gateway.session_server_requests``), not shared controls, so a status read from the
controls alone said ``working`` while the turn sat blocked on the question.
"""
import asyncio
import threading

import pytest

from tests.gateway.test_authority_active_list import owner as listing_owner

listing = listing_owner  # the active-list fixture, under a name the gateway conftest's `owner` does not shadow


class _Peer:
    def __init__(self):
        self.frames = []

    def write(self, frame, **_):
        self.frames.append(frame)
        return True

    def close(self):
        pass


@pytest.fixture
def no_prompt_observers(monkeypatch):
    """Keep the sudo request from starting the plugin-observer worker.

    ``sudo`` is a person's prompt, so asking it hands ``on_session_prompt`` to
    ``gateway.session_prompt_hooks``' daemon worker. That worker's first call discovers and imports
    every plugin (a ``plugin-load:*`` thread each), which takes seconds; this test is done in about
    two, so the worker was still importing while the process exited. It was the one thread still
    working at exit when this file's pytest process occasionally never exited in CI. Nothing here
    observes prompts, so the worker never starts.
    """
    from gateway import session_prompt_hooks
    monkeypatch.setattr(session_prompt_hooks, '_enqueue', lambda *args, **kwargs: None)


@pytest.mark.asyncio
async def test_a_turn_blocked_on_a_viewer_request_reads_waiting(listing, no_prompt_observers):
    from gateway.session_server_requests import ask_viewer, withdraw

    await listing.submit('hi')
    events = listing.authority.sessions['chat'].event_stream
    peer = _Peer()
    events.fanout.attach(peer)
    assert (await listing.active())['chat']['status'] == 'working'

    asked = threading.Thread(target=ask_viewer, args=(events, 'chat', 'sudo', {'command': 'id'}),
                             kwargs={'timeout': 10}, daemon=True)
    asked.start()
    for _ in range(200):
        if peer.frames:
            break
        await asyncio.sleep(0.01)
    assert peer.frames, 'the sudo request never reached the viewer'

    try:
        assert (await listing.active())['chat']['status'] == 'waiting'
    finally:
        withdraw(events, 'chat', 'sudo')
        asked.join(5)
    assert (await listing.active())['chat']['status'] == 'working'
