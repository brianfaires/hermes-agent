"""Background results announced in a Discord call (``voice/announcer.py``).

A reply to an internal turn (a finished background worker) reaching ``_deliver_voice_reply`` while
the bot is in the call waits for a pause (the bot silent, nobody talking, for a moment), then plays
after a short cue; several play one at a time, in the order they arrived. The delivery returns once
the result starts, so its text posts as it is spoken.
"""

import asyncio
import time

import pytest
from hypothesis import given, strategies as st

from gateway.call_policy.announcements import AnnouncementQueue
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.discord_voice_call_fakes import CHAT, GID, call, talk


def _runner(adapter):
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: adapter}
    return runner


def _result_event():
    source = SessionSource(platform=Platform.DISCORD, chat_id=str(CHAT), user_id="u1", chat_type="group")
    return MessageEvent(text="[background task finished]", message_type=MessageType.TEXT, source=source, internal=True)


@pytest.mark.asyncio
async def test_a_result_arriving_while_someone_talks_waits_for_the_pause_then_plays():
    adapter, receiver, mixer = call()
    talking = asyncio.ensure_future(talk(receiver, 1.0))
    await asyncio.sleep(0.1)  # health: allow HX013 -- they are mid-sentence when the result lands
    delivered = asyncio.ensure_future(_runner(adapter)._deliver_voice_reply(_result_event(), ["0.4"]))
    await talking
    stopped_talking = time.monotonic()
    assert not mixer.children  # held while they talked
    await asyncio.wait_for(delivered, 5)  # returns as it starts, so the text posts with the speech
    (spoken,) = mixer.children
    assert spoken.name == "announcement" and spoken.start - stopped_talking >= 0.5
    assert spoken.queued > 0.4  # the cue, then the result


@pytest.mark.asyncio
async def test_two_results_play_one_at_a_time_in_order():
    adapter, _receiver, mixer = call()
    runner = _runner(adapter)
    first = asyncio.ensure_future(runner._deliver_voice_reply(_result_event(), ["0.6"]))
    await asyncio.sleep(0)
    second = asyncio.ensure_future(runner._deliver_voice_reply(_result_event(), ["0.1"]))
    await asyncio.wait_for(asyncio.gather(first, second), 8)
    longer, shorter = mixer.children
    assert longer.queued > shorter.queued  # arrival order
    assert shorter.start >= longer.start + longer.queued  # never layered over the first


@pytest.mark.asyncio
async def test_with_announcements_off_a_result_plays_at_once_as_before():
    adapter, _receiver, mixer = call(announcements=False)
    played = []

    async def play(gid, path):
        played.append(path)
        return True

    adapter.play_in_voice_channel = play
    await _runner(adapter)._deliver_voice_reply(_result_event(), ["0.2"])
    assert played == ["0.2"] and not mixer.children


@given(st.lists(st.booleans(), max_size=80))
def test_results_are_released_in_order_only_after_a_quiet_stretch(busy):
    """Ticks 50 ms apart; with 0.2 s to wait, a release needs this tick and the four before it
    quiet, and none of them spent on the previous release."""
    queue = AnnouncementQueue(quiet_seconds=0.2)
    for item in range(3):
        queue.add(item)
    released = []
    for i, now_busy in enumerate(busy):
        got = queue.next_ready(i * 0.05, bot_speaking=now_busy, someone_talking=False)
        if got is not None:
            last = released[-1][0] if released else -1
            assert i - 4 > last and not any(busy[i - 4:i + 1]) and i >= 4
            released.append((i, got))
    assert [item for _, item in released] == list(range(len(released)))
    assert queue.drain() == list(range(len(released), 3)) and not len(queue)
