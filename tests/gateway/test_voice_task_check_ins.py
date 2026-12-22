"""A long background task gets one short spoken check-in in the call.

The LED research ran for minutes with the call silent about it (2026-12-21). Once a task started from
the call's chat has run a minute, the call hears "Still working on that in the background." once, at
a pause of a few seconds, with no chime; a task that finished first is not mentioned.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import voice_call
from gateway.call_policy.task_check_ins import CHECK_IN_AFTER_SECONDS, TaskCheckIns
from tests.gateway.discord_voice_call_fakes import BYTES_PER_SECOND, CHAT, GID, call, pcm_seconds

_KEY = f"agent:main:discord:group:{CHAT}:42"


def test_each_task_is_owed_one_check_in_once_it_has_run_a_minute():
    check_ins = TaskCheckIns()
    assert check_ins.due({"a": 100.0}, 100.0 + CHECK_IN_AFTER_SECONDS - 1) == []
    assert check_ins.due({"a": 100.0, "b": 150.0}, 100.0 + CHECK_IN_AFTER_SECONDS) == ["a"]
    assert check_ins.due({"a": 100.0, "b": 150.0}, 400.0) == ["b"]  # "a" never again
    assert check_ins.due({"a": 100.0, "b": 150.0}, 900.0) == []


@pytest.mark.asyncio
async def test_a_check_in_waits_for_a_longer_pause_and_plays_with_no_chime():
    adapter, _receiver, mixer = call()
    assert adapter.voice_announcer.check_in(GID, pcm_seconds(0.5), lambda: True)
    await asyncio.sleep(1.5)  # health: allow HX013 -- quiet long enough for a result, not a check-in
    assert not mixer.children
    for _ in range(60):
        if mixer.children:
            break
        await asyncio.sleep(0.1)  # health: allow HX013 -- waiting out the check-in's quiet stretch
    (spoken,) = mixer.children
    lead = len(adapter._lead_silence_bytes()) / BYTES_PER_SECOND
    assert spoken.queued == pytest.approx(lead + 0.5, abs=0.01)  # the words alone: no chime ahead


@pytest.mark.asyncio
async def test_a_check_in_for_a_task_that_finished_meanwhile_is_dropped():
    adapter, _receiver, mixer = call()
    assert adapter.voice_announcer.check_in(GID, pcm_seconds(0.5), lambda: False)
    await asyncio.sleep(3.6)  # health: allow HX013 -- past the quiet stretch it would have played at
    assert not mixer.children


@pytest.mark.asyncio
async def test_with_check_ins_off_nothing_is_synthesized_or_said():
    adapter, _receiver, _mixer = call()
    adapter.voice_announcer.join(GID, True, check_ins=False)  # discord.voice_task_check_ins: false
    adapter._voice_ack_audio = SimpleNamespace(pcm=AsyncMock())
    assert await adapter.voice_task_check_in(GID, "Still working on that in the background.", lambda: True) is False
    adapter._voice_ack_audio.pcm.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_call_hears_one_check_in_for_a_long_task_from_its_chat(monkeypatch):
    now = time.time()
    records = [
        {"delegation_id": "long", "status": "running", "session_key": _KEY, "dispatched_at": now - 61},
        {"delegation_id": "young", "status": "running", "session_key": _KEY, "dispatched_at": now - 5},
        {"delegation_id": "elsewhere", "status": "running", "session_key": "agent:main:discord:group:999:42",
         "dispatched_at": now - 600},
    ]
    monkeypatch.setattr("agent.subagents.background.list_async_delegations", lambda: [dict(r) for r in records])
    monkeypatch.setattr(voice_call, "_CHECK_IN_POLL_SECONDS", 0.01)
    said = []

    async def check_in(guild_id, phrase, still_wanted):
        said.append((guild_id, phrase, still_wanted))
        return True

    adapter = SimpleNamespace(is_in_voice_channel=lambda gid: True, _voice_text_channels={GID: CHAT},
                              voice_task_check_in=check_in)
    loop = asyncio.ensure_future(voice_call._task_check_in_loop(adapter, GID, str(CHAT), None))
    await asyncio.sleep(0.2)  # health: allow HX013 -- many polls
    adapter._voice_text_channels = {}  # the call left
    await asyncio.wait_for(loop, 1)
    ((guild, phrase, still_wanted),) = said
    assert (guild, phrase) == (GID, "Still working on that in the background.")
    assert still_wanted() is True
    records[0]["status"] = "completed"
    assert still_wanted() is False
