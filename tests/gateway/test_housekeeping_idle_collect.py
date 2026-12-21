"""Timer-lane trims run the full collection only while nobody is waiting (#139763).

The gateway housekeeping tick dropped its forced ``gc.collect()`` because a full pass over a
multi-million-object heap holds the GIL for 250-750 ms and froze every live session once a minute.
Python 3.14's incremental collector only advances on allocation, so a quiet gateway would then keep
closed agents' reference cycles (and their pages) forever. The tick collects once the process has
been turn-free for ``IDLE_COLLECT_AFTER_SECONDS``: once per quiet period, again after a later
agent close, and never while a turn runs.

That collection holds the GIL for its whole walk, so it must never walk a swapped heap: under cgroup
memory.high every page it faulted back in paid direct reclaim, and a 0.7 s pass took 10-71 s with the
control socket (2 s client timeout) unanswered throughout (t_9d419ab4). Swapped mappings are paged in off
the GIL first, and the period's collection is skipped when the heap does not stay resident.
"""

import asyncio
import threading

import pytest

from agent import review_idle_queue
from hermes_cli import heap_page_in, mem_trim


@pytest.fixture
def clock(monkeypatch):
    queue = review_idle_queue.ReviewIdleQueue()
    now = [1000.0]
    queue._now = lambda: now[0]
    monkeypatch.setattr(review_idle_queue, "QUEUE", queue)
    collects = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda *a: collects.append(now[0]) or 0)
    monkeypatch.setattr(mem_trim, "_malloc_trim", lambda pad: 1)
    monkeypatch.setattr(mem_trim, "_probe_done", True)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_last_alloc_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 0.0, 1, 0.0))
    monkeypatch.setattr(mem_trim, "_idle_collected_for", None)
    monkeypatch.setattr(mem_trim, "_agent_closed_since_idle_collect", False)
    monkeypatch.setattr(heap_page_in, "_swap_kib", lambda: 0)  # resident heap unless a test swaps it out
    return queue, now, collects


def _tick():
    from gateway import run as gateway_run
    gateway_run._housekeeping_memory_trim()


def test_housekeeping_collects_once_per_quiet_period_and_never_during_a_turn(clock):
    queue, now, collects = clock
    queue.note_turn_started()
    now[0] += mem_trim.IDLE_COLLECT_AFTER_SECONDS * 3
    _tick()
    assert collects == []  # a turn is live: no freeze, however long it runs

    queue.note_turn_finished()
    now[0] += mem_trim.IDLE_COLLECT_AFTER_SECONDS - 1
    _tick()
    assert collects == []  # quiet, but not for long enough

    now[0] += 2
    _tick()
    _tick()
    assert len(collects) == 1  # the quiet period's one collection

    mem_trim.note_agent_closed()  # idle-cache eviction later in the same quiet period
    _tick()
    _tick()
    assert len(collects) == 2


def test_a_new_turn_starts_a_new_quiet_period(clock):
    queue, now, collects = clock
    queue.note_turn_started()
    queue.note_turn_finished()
    now[0] += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    _tick()
    queue.note_turn_started()
    queue.note_turn_finished()
    now[0] += 1
    _tick()
    assert len(collects) == 1  # just talked: the next collection waits for a full quiet window
    now[0] += mem_trim.IDLE_COLLECT_AFTER_SECONDS
    _tick()
    assert len(collects) == 2


def _quiet_long_enough(queue, now):
    queue.note_turn_started()
    queue.note_turn_finished()
    now[0] += mem_trim.IDLE_COLLECT_AFTER_SECONDS * 2


def test_a_heap_that_will_not_stay_resident_is_not_walked(clock, monkeypatch, caplog):
    queue, now, collects = clock
    paged = []
    monkeypatch.setattr(heap_page_in, "_swap_kib", lambda: 300_000)  # reclaim keeps pushing it back out
    monkeypatch.setattr(heap_page_in, "_populate", lambda ranges, deadline: paged.append(ranges))
    trims = []
    monkeypatch.setattr(mem_trim, "_malloc_trim", lambda pad: trims.append(pad) or 1)
    _quiet_long_enough(queue, now)

    with caplog.at_level("INFO", logger="hermes_cli.mem_trim"):
        _tick()
    assert paged and collects == []
    assert trims == [0]  # the allocator release still runs
    assert "idle full collection skipped" in caplog.text and "swap_kib=300000" in caplog.text


def test_a_paged_in_heap_is_collected(clock, monkeypatch):
    queue, now, _collects = clock
    order = []
    swap = iter([40_000, 0])
    monkeypatch.setattr(heap_page_in, "_swap_kib", lambda: next(swap))
    monkeypatch.setattr(heap_page_in, "_populate", lambda ranges, deadline: order.append("page-in"))
    monkeypatch.setattr(mem_trim.gc, "collect", lambda *a: order.append("collect") or 0)
    _quiet_long_enough(queue, now)

    _tick()
    assert order == ["page-in", "collect"]


@pytest.mark.platforms("posix")
def test_control_socket_answers_while_the_heap_pages_in(clock, monkeypatch, tmp_path):
    """While the page-in runs (held open here past the client timeout, as a throttled swap-in would be), a
    ship-main ``identify`` read still gets its answer, and the walk starts only after the page-in. The real
    madvise path is covered in tests/hermes_cli/test_mem_trim.py."""
    from gateway.control_socket import GatewayControlServer, identify_gateway

    queue, now, collects = clock
    paging, release = threading.Event(), threading.Event()
    swap = iter([400_000, 0])
    monkeypatch.setattr(heap_page_in, "_swap_kib", lambda: next(swap))
    monkeypatch.setattr(heap_page_in, "_populate", lambda ranges, deadline: paging.set() or release.wait(30))
    home = tmp_path / "home"
    home.mkdir()
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    server = GatewayControlServer(home)
    assert asyncio.run_coroutine_threadsafe(server.start(), loop).result(30)
    _quiet_long_enough(queue, now)
    tick = threading.Thread(target=_tick)
    try:
        tick.start()
        assert paging.wait(10)
        assert identify_gateway(home, timeout=2.0) is not None
        assert collects == []  # still paging in: nothing walked yet
    finally:
        release.set()
        tick.join(10)
        asyncio.run_coroutine_threadsafe(server.stop(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(10)
    assert len(collects) == 1
