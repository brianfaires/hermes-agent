"""Page a process's swapped heap back in before a full collection (fork; ``mem_trim.trim_memory_when_idle``)."""

from __future__ import annotations

import ctypes
import re
import sys
import time
from pathlib import Path

# The full collection touches every tracked object with the GIL held, so each swapped-out heap page it reaches
# is a major fault taken while no other thread can run, the control socket's event loop included. In a cgroup
# at memory.high every swap-in also pays direct reclaim, which stretched a 0.7 s pass to 10-71 s. The walk
# therefore runs only on a resident heap: swapped mappings are paged back in first with
# madvise(MADV_POPULATE_READ), a libc call ctypes makes with the GIL released, and the quiet period's
# collection is skipped when the heap still does not stay in; a skip is final for that quiet period (the
# next one, or a later agent close, tries again). The 1 MiB allowance (256 pages, a few reclaim batches)
# tolerates stray swapped pages without reopening a multi-second walk.
_IDLE_COLLECT_MAX_SWAP_KIB = 1024
_PAGE_IN_DEADLINE_SECONDS = 20.0  # off the GIL, but it holds the calling timer thread
# Small chunks: memcg over-high reclaim inside one call runs under mmap_lock, which a GIL-holding thread's
# mmap/munmap would wait on; short calls leave most of it to the return to user space.
_PAGE_IN_CHUNK_BYTES = 256 << 10
_MADV_POPULATE_READ = 22  # Linux 5.14+
_SMAPS_HEADER = re.compile(r"([0-9a-f]+)-([0-9a-f]+) (\S{4}) ")


def _read_proc(name: str) -> str | None:
    """``/proc/self/<name>``; None off Linux or when it cannot be read."""
    if sys.platform != "linux":
        return None
    try:
        return Path("/proc/self", name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _swap_kib() -> int | None:
    """This process's swapped-out memory (``VmSwap``); None where it cannot be read (non-Linux)."""
    status = _read_proc("status")
    if status is None:
        return None
    for line in status.splitlines():
        if line.startswith("VmSwap:"):
            value = line.split()[1:2]
            return int(value[0]) if value and value[0].isdigit() else None
    return 0  # a kernel without swap accounting has nothing swapped


def _swapped_ranges(smaps: str) -> list[tuple[int, int]]:
    """Readable mappings holding swapped pages, from ``/proc/<pid>/smaps`` text."""
    ranges: list[tuple[int, int]] = []
    current: tuple[int, int] | None = None
    for line in smaps.splitlines():
        if header := _SMAPS_HEADER.match(line):
            current = (int(header[1], 16), int(header[2], 16)) if header[3].startswith("r") else None
        elif current is not None and line.startswith("Swap:") and line.split()[1:2] != ["0"]:
            ranges.append(current)
            current = None
    return ranges


def _populate(ranges: list[tuple[int, int]], deadline: float) -> None:
    """Fault ``ranges`` in off the GIL. Per-range failures (unmapped or reprotected since smaps was read; EINVAL
    from a pre-5.14 kernel) are left to the caller's swap re-check."""
    madvise = ctypes.CDLL(None, use_errno=True).madvise
    madvise.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    madvise.restype = ctypes.c_int
    for start, end in ranges:
        for chunk in range(start, end, _PAGE_IN_CHUNK_BYTES):
            if time.monotonic() >= deadline:
                return
            madvise(chunk, min(_PAGE_IN_CHUNK_BYTES, end - chunk), _MADV_POPULATE_READ)


def page_in_heap() -> tuple[bool, int | None, float]:
    """``(resident, swap_kib, page_in_ms)``: page swapped mappings back in, then report whether the swap left
    is small enough for a GIL-held walk. Unreadable swap (non-Linux) counts as resident."""
    swap_kib = _swap_kib()
    if swap_kib is None or swap_kib <= _IDLE_COLLECT_MAX_SWAP_KIB:
        return True, swap_kib, 0.0
    started = time.perf_counter()
    _populate(_swapped_ranges(_read_proc("smaps") or ""), time.monotonic() + _PAGE_IN_DEADLINE_SECONDS)
    swap_kib = _swap_kib()
    resident = swap_kib is not None and swap_kib <= _IDLE_COLLECT_MAX_SWAP_KIB
    return resident, swap_kib, (time.perf_counter() - started) * 1000
