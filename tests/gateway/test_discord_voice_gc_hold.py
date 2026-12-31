"""No full garbage collection starts by itself while a call's speech plays (``voice/gc_hold.py``)."""

import gc
from types import SimpleNamespace

import pytest

from plugins.platforms.discord.voice.mic_guard import MicGuard


@pytest.fixture
def full_collections():
    """Full collections that ran since the test began, with thresholds that make one due sooner."""
    before = gc.get_threshold()
    seen = []

    def note(phase, info):
        if phase == "start" and info["generation"] == 2:
            seen.append(info)

    gc.collect()
    gc.callbacks.append(note)
    gc.set_threshold(2000, 2, 2)
    yield seen
    gc.callbacks.remove(note)
    gc.set_threshold(*before)


def outlive_the_young_collections():
    """A turn's worth of new objects that stay: more than a quarter of the heap, so a full one is due."""
    return [[i] for i in range(len(gc.get_objects()))]


def guard():
    return MicGuard(SimpleNamespace(_voice_receivers={}, _voice_mixers={}))


@pytest.mark.asyncio
async def test_a_full_collection_waits_for_the_speech_to_end(full_collections):
    async with guard().bot_speaking(1, lambda: None):
        kept = outlive_the_young_collections()
        assert full_collections == []
    kept += outlive_the_young_collections()
    assert full_collections


@pytest.mark.asyncio
async def test_it_waits_for_the_last_of_two_speakers_and_comes_back_after_an_error(full_collections):
    normal = gc.get_threshold()
    calls = guard()
    with pytest.raises(RuntimeError):
        async with calls.bot_speaking(1, lambda: None):
            async with calls.bot_speaking(2, lambda: None):
                pass
            assert gc.get_threshold() != normal
            raise RuntimeError("the reply failed")
    assert gc.get_threshold() == normal
