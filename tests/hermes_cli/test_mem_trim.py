"""Tests for the long-lived gateway heap-trim helper."""

import mmap
import time
from unittest.mock import Mock

import pytest

from hermes_cli import mem_trim


@pytest.fixture(autouse=True)
def _reset_trim_state(monkeypatch):
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_last_alloc_trim_monotonic", 0.0)
    monkeypatch.setattr(mem_trim, "_probe_done", True)
    monkeypatch.setattr(mem_trim, "_malloc_trim", None)
    monkeypatch.setattr(mem_trim, "_trim_call_count", 0)


def test_config_kill_switch_overrides_force_from_config_file(monkeypatch, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text(
        "context:\n  memory_trim:\n    enabled: false\n",
        encoding="utf-8",
    )
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    token = set_hermes_home_override(hermes_home)

    try:
        assert mem_trim.trim_memory(force=True) is False
        trim.assert_not_called()
    finally:
        reset_hermes_home_override(token)




def test_gc_collect_runs_even_without_platform_primitive(monkeypatch):
    # No page-release primitive (macOS, musl): the rate-limited gc.collect() still runs;
    # only the success flag stays False.
    collect = Mock()
    monkeypatch.setattr(mem_trim.gc, "collect", collect)

    assert mem_trim.trim_memory(force=True, reason="test") is False
    collect.assert_called_once()


def test_collect_memory_snapshot_parses_linux_proc_status(monkeypatch):
    # No ``sys.platform`` pin: the only platform check lives inside
    # ``_read_proc_status``, which is replaced below — the subject here is
    # the /proc/self/status parser, which is host-independent.
    monkeypatch.setattr(
        mem_trim,
        "_read_proc_status",
        lambda: "Name:\tpython\nVmRSS:\t1234 kB\nRssAnon:\t567 kB\n",
    )
    monkeypatch.setattr(mem_trim.threading, "active_count", lambda: 9)

    assert mem_trim.collect_memory_snapshot(history_bytes=42) == {
        "rss_kib": 1234,
        "rss_anon_kib": 567,
        "thread_count": 9,
        "history_bytes": 42,
    }


def test_success_collects_then_trims(monkeypatch):
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="turn", cooldown_seconds=60) is True
    assert calls == ["gc", ("trim", 0)]
    assert mem_trim._last_trim_monotonic == 100.0


def test_collect_false_skips_gc_but_still_trims(monkeypatch):
    """Regression for issue #146375: collect=False must drop the full gc.collect() (the
    multi-second, GIL-holding call that stalls an in-process dashboard's event loop) while
    still asking the allocator to release free pages."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="post-compression", cooldown_seconds=60, collect=False) is True
    assert calls == [("trim", 0)]  # no "gc" entry


def test_collect_defaults_to_true_for_every_existing_caller(monkeypatch):
    """Callers that predate #146375 and never pass collect= must keep running the full
    collection -- this parameter is additive, not a behavior change for them."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(
        mem_trim, "_malloc_trim", lambda pad: calls.append(("trim", pad)) or 1
    )
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="turn", cooldown_seconds=60) is True
    assert calls == ["gc", ("trim", 0)]


def test_cooldown_suppresses_repeated_collection(monkeypatch):
    collect = Mock()
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim.gc, "collect", collect)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 95.0)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(cooldown_seconds=60) is False
    collect.assert_not_called()
    trim.assert_not_called()
    assert mem_trim.trim_memory(force=True, cooldown_seconds=60) is True


def test_config_cooldown_controls_rate_limit(monkeypatch):
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 1.0)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(
        "hermes_cli.config.load_config_readonly",
        lambda: {
            "context": {
                "memory_trim": {"enabled": True, "cooldown_seconds": 120.0}
            }
        },
    )

    assert mem_trim.trim_memory() is False
    trim.assert_not_called()




def test_libc_failure_is_fail_open_and_rate_limited(monkeypatch):
    trim = Mock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)

    assert mem_trim.trim_memory(reason="test", cooldown_seconds=60) is False
    assert mem_trim._last_trim_monotonic == 100.0
    assert mem_trim.trim_memory(cooldown_seconds=60) is False
    assert trim.call_count == 1


def test_force_floor_coalesces_burst_closes(monkeypatch):
    """A delegate batch closes N child agents back-to-back, each forcing a
    trim — the short force floor must coalesce the burst instead of stacking
    N uncooled full gc.collect() passes in the same process."""
    collect = Mock()
    trim = Mock(return_value=1)
    monkeypatch.setattr(mem_trim.gc, "collect", collect)
    monkeypatch.setattr(mem_trim, "_malloc_trim", trim)
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 0.0, 1, 0.0))
    monkeypatch.setattr(
        mem_trim,
        "collect_memory_snapshot",
        lambda: {"rss_kib": 4096, "rss_anon_kib": 3072, "thread_count": 3},
    )
    monkeypatch.setattr(mem_trim, "_last_trim_monotonic", 0.0)

    # t=100: first forced close runs.
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    assert mem_trim.trim_memory(force=True, reason="agent close") is True
    assert trim.call_count == 1

    # t=101..103: three more child closes inside the floor — all coalesced.
    for t in (101.0, 102.0, 103.0):
        monkeypatch.setattr(mem_trim.time, "monotonic", lambda t=t: t)
        assert mem_trim.trim_memory(force=True, reason="agent close") is False
    assert trim.call_count == 1, "burst closes must not stack forced trims"

    # t=106: past the floor — the parent's final close-trim still fires.
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 106.0)
    assert mem_trim.trim_memory(force=True, reason="agent close") is True
    assert trim.call_count == 2


def test_allocator_only_trim_does_not_suppress_a_forced_collection(monkeypatch):
    """An allocator-only housekeeping trim must not make a forced full collection right after it
    (slash worker command completion) return early inside the 5 s force floor."""
    calls = []
    monkeypatch.setattr(mem_trim.gc, "collect", lambda: calls.append("gc"))
    monkeypatch.setattr(mem_trim, "_malloc_trim", lambda pad: 1)
    monkeypatch.setattr(mem_trim.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(mem_trim, "_config_settings", lambda: (True, 60.0, 1, 0.0))

    assert mem_trim.trim_memory(reason="housekeeping", collect=False) is True
    assert mem_trim.trim_memory(force=True, reason="slash worker command completion") is True
    assert calls == ["gc"]


_SMAPS = """\
55d0c0a00000-55d0c0b00000 rw-p 00000000 00:00 0                          [heap]
Size:               1024 kB
Rss:                 512 kB
Swap:                256 kB
SwapPss:             256 kB
7f0000000000-7f0000100000 rw-p 00000000 00:00 0
Size:               1024 kB
Swap:                  0 kB
SwapPss:               0 kB
7f0000100000-7f0000200000 ---p 00000000 00:00 0
Swap:                 64 kB
7f0000200000-7f0000300000 r--p 00000000 08:02 1234                       /usr/lib/libpython3.so
Swap:                  8 kB
VmFlags: rd mr mw me
"""


def test_swapped_ranges_are_the_readable_mappings_holding_swap():
    # A mapping without swap and an unreadable guard region are never paged in.
    assert mem_trim._swapped_ranges(_SMAPS) == [
        (0x55D0C0A00000, 0x55D0C0B00000), (0x7F0000200000, 0x7F0000300000)]


def test_swap_kib_reads_vmswap(monkeypatch):
    monkeypatch.setattr(mem_trim, "_read_proc_status", lambda: "VmRSS:\t10 kB\nVmSwap:\t  39384 kB\n")
    assert mem_trim._swap_kib() == 39384
    monkeypatch.setattr(mem_trim, "_read_proc_status", lambda: None)
    assert mem_trim._swap_kib() is None  # unreadable: the idle collection runs as before


@pytest.mark.platforms("linux")
def test_this_hosts_proc_files_parse():
    assert isinstance(mem_trim._swap_kib(), int)
    assert all(0 < start < end for start, end in mem_trim._swapped_ranges(mem_trim._read_smaps()))


@pytest.mark.platforms("linux")
def test_populate_faults_a_real_mapping_in(tmp_path):
    """The real madvise(MADV_POPULATE_READ) path: a mapped, never-touched file becomes fully resident."""
    path = tmp_path / "pages.bin"
    path.write_bytes(bytes(4 << 20))

    def mapping() -> tuple[int, int, int]:
        lines = mem_trim._read_smaps().splitlines()
        row = next(i for i, line in enumerate(lines) if line.endswith(str(path)))
        start, end = (int(edge, 16) for edge in lines[row].split()[0].split("-"))
        rss_kib = next(int(line.split()[1]) for line in lines[row + 1:] if line.startswith("Rss:"))
        return start, end, rss_kib

    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ):
        start, end, rss_kib = mapping()
        assert rss_kib < (end - start) // 1024
        mem_trim._populate([(start, end)], time.monotonic() + 30)
        assert mapping()[2] == (end - start) // 1024
