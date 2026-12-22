"""The gateway's side of a call trace (``trace.py``): one per call, made when the bot joins and
handed to the adapter (``attach_voice_call_trace``), which feeds it the receiver's and the mixer's
marks and ends it when the call ends. The gateway adds the marks it owns (STT done, admitted, turn
start), counts synthesized characters, samples event-loop lag while the call lasts, and reads the
call's session cost at join and at leave for the call line.

The adapter is duck-typed: one without the trace methods gets no trace, and nothing here raises into
a call or a turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Optional

from gateway.call_policy.trace import CallTrace

logger = logging.getLogger("gateway.call_trace")

LAG_SAMPLE_SECONDS = 0.5

_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    """Run ``coro`` in the background, held until it finishes (the loop keeps only weak references)."""
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def call_trace_for(adapter: Any, guild_id: Optional[int]) -> Optional[CallTrace]:
    """The trace of the call in ``guild_id`` on ``adapter``, or None."""
    get = getattr(adapter, "voice_call_trace", None)
    trace = get(guild_id) if callable(get) and guild_id is not None else None
    return trace if isinstance(trace, CallTrace) else None


def mark_call(adapter: Any, guild_id: Optional[int], name: str) -> None:
    if (trace := call_trace_for(adapter, guild_id)) is not None:
        trace.mark(name)


def note_tts_chars(adapter: Any, chat_id: Any, count: int) -> None:
    """``count`` characters were synthesized for ``chat_id``'s call (no-op when it has none)."""
    get = getattr(adapter, "voice_call_trace_for_chat", None)
    trace = get(chat_id) if callable(get) else None
    if isinstance(trace, CallTrace):
        trace.add_tts_chars(count)


def note_turn_start(ctx: Any, runner: Any) -> None:
    """A turn bound to a call (``ctx._voice_ack_guild``) is about to call the model. The model's first
    output is stamped on the turn's hop trace (``agent.stream_diag``), read when the line is written."""
    guild = (getattr(ctx, "_voice_ack_guild", None) or [None])[0]
    if guild is None or getattr(ctx, "voice_consult_turn", False):
        return
    trace = call_trace_for(runner._delivery_adapter_for(ctx.source), guild)
    if trace is None:
        return
    from agent.stream_diag import TURN_TRACE
    hops = TURN_TRACE.get()
    trace.turn_started(lambda: hops.marks.get("first_delta") if hops is not None else None)


def start_call_trace(runner: Any, adapter: Any, guild_id: int, source: Any) -> Optional[CallTrace]:
    """Give the call that just joined in ``guild_id`` its trace; None when the adapter keeps none or
    the call already has one (a rejoin of a live call keeps its trace). ``source`` is the joining
    conversation, whose session pays for the call."""
    attach = getattr(adapter, "attach_voice_call_trace", None)
    if not callable(attach):
        return None
    loop = asyncio.get_running_loop()
    joined: dict[str, Any] = {}
    sampler: list[asyncio.Task] = []

    def on_end(ended: CallTrace) -> None:  # the adapter ends it on the loop thread; stay thread-safe
        loop.call_soon_threadsafe(lambda: _spawn(_finish(runner, source, ended, joined, sampler)))

    trace = CallTrace(f"guild={guild_id}", emit=logger.info, on_end=on_end)
    if attach(guild_id, trace) is not True:
        return None
    sampler.append(_spawn(_sample_loop_lag(trace)))
    _spawn(_note_join_cost(runner, source, joined))
    return trace


async def _sample_loop_lag(trace: CallTrace) -> None:
    """How late the loop wakes a short sleep is how long something blocked it."""
    loop = asyncio.get_running_loop()
    while not trace.ended:
        due = loop.time() + LAG_SAMPLE_SECONDS
        await asyncio.sleep(LAG_SAMPLE_SECONDS)
        trace.note_loop_lag(max(0.0, loop.time() - due))


async def _session_cost(runner: Any, source: Any, session_id: Optional[str] = None) -> tuple[Optional[str], float]:
    """``(session_id, estimated cost in USD)`` of ``source``'s current session (or ``session_id``),
    without creating one: ``(None, 0.0)`` when the chat has no session yet."""
    async with runner._async_profile_scope_for_source(source):
        if session_id is None:
            session_id = await runner.async_session_store.peek_session_id(runner._session_key_for_source(source))
        if not session_id:
            return None, 0.0
        row = await runner.persistence.aio.sessions.get(session_id)
    return session_id, float(getattr(row, "estimated_cost_usd", None) or 0.0)


async def _note_join_cost(runner: Any, source: Any, joined: dict[str, Any]) -> None:
    try:
        joined["session_id"], joined["cost"] = await _session_cost(runner, source)
    except Exception:  # health: allow BLE001 -- a cost read never affects the call; the line says "-"
        logger.debug("Voice call trace: session cost at join unreadable", exc_info=True)


async def _finish(runner: Any, source: Any, trace: CallTrace, joined: dict[str, Any],
                  sampler: list[asyncio.Task]) -> None:
    """Write the call line with the model spend since join. A session that rotated during the call
    (``/new``, compression) counts the old session's growth plus the new one's whole cost."""
    for task in sampler:
        task.cancel()
    cost: Optional[float] = None
    with contextlib.suppress(Exception):  # health: allow BLE001 -- unreadable cost logs as "-", never fails the leave
        if "cost" in joined:
            session_id, now = await _session_cost(runner, source)
            cost = now - joined["cost"]
            if joined["session_id"] is not None and session_id != joined["session_id"]:
                _same, before_rotation = await _session_cost(runner, source, joined["session_id"])
                cost = before_rotation - joined["cost"] + now
    trace.finish(cost)
