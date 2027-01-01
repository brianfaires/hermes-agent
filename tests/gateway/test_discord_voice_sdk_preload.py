"""Joining a call loads the voice provider's SDK in the background, so the first reply does not wait for it."""

import asyncio
import threading

import pytest

from tests.gateway.discord_voice_call_fakes import GID, call
from tests.waiting import async_wait_until
from tools import tts_tool


@pytest.fixture
def joined_call(monkeypatch):
    """``(adapter, use)``: ``use(provider, importer)`` sets the voice and what importing its SDK does."""
    adapter, _receiver, _mixer = call()
    adapter.voice_ack_audio.join = lambda *args: None  # the acks' own synthesis is not under test
    monkeypatch.setenv("ELEVENLABS_API_KEY", "jwt-token")

    def use(provider, importer):
        monkeypatch.setattr(tts_tool, "_load_tts_config", lambda: {"provider": provider})
        monkeypatch.setattr("speech.synthesis.streaming._load_tts_config", lambda: {"provider": provider})
        monkeypatch.setattr(tts_tool, "_import_elevenlabs", importer)

    return adapter, use


@pytest.mark.asyncio
async def test_joining_loads_the_sdk_off_the_loop_without_waiting_for_it(joined_call):
    adapter, use = joined_call
    release, importing = threading.Event(), []

    def slow_import():
        importing.append(threading.current_thread())
        release.wait(10)

    use("elevenlabs", slow_import)
    try:
        await asyncio.wait_for(adapter._voice_call_joined(GID), 5)
        await async_wait_until(lambda: importing, what="the SDK import started")
        assert importing[0] is not threading.main_thread()
        assert not adapter._voice_sdk_load.done()  # joined while it still loads
    finally:
        release.set()
    await adapter._voice_sdk_load


@pytest.mark.asyncio
async def test_a_failed_load_leaves_the_call_joined(joined_call):
    adapter, use = joined_call

    def broken_import():
        raise ImportError("no elevenlabs")

    use("elevenlabs", broken_import)
    await adapter._voice_call_joined(GID)
    await adapter._voice_sdk_load  # raises nothing


@pytest.mark.asyncio
async def test_another_voice_provider_does_not_load_elevenlabs(joined_call):
    adapter, use = joined_call
    imported = []
    use("edge", lambda: imported.append(True))
    await adapter._voice_call_joined(GID)
    await adapter._voice_sdk_load
    assert imported == []
