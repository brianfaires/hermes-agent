"""Swapped heap pages are found and faulted back in before a full collection."""

import mmap
import time

import pytest

from hermes_cli import heap_page_in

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
    assert heap_page_in._swapped_ranges(_SMAPS) == [
        (0x55D0C0A00000, 0x55D0C0B00000), (0x7F0000200000, 0x7F0000300000)]


def test_swap_kib_reads_vmswap(monkeypatch):
    monkeypatch.setattr(heap_page_in, "_read_proc", lambda name: "VmRSS:\t10 kB\nVmSwap:\t  39384 kB\n")
    assert heap_page_in._swap_kib() == 39384
    monkeypatch.setattr(heap_page_in, "_read_proc", lambda name: None)
    assert heap_page_in._swap_kib() is None  # unreadable: the idle collection runs as before


@pytest.mark.platforms("linux")
def test_this_hosts_proc_files_parse():
    assert isinstance(heap_page_in._swap_kib(), int)
    assert all(0 < start < end for start, end in heap_page_in._swapped_ranges(heap_page_in._read_proc("smaps")))


@pytest.mark.platforms("linux")
def test_populate_faults_a_real_mapping_in(tmp_path):
    """The real madvise(MADV_POPULATE_READ) path: a mapped, never-touched file becomes fully resident."""
    path = tmp_path / "pages.bin"
    path.write_bytes(bytes(4 << 20))

    def mapping() -> tuple[int, int, int]:
        lines = heap_page_in._read_proc("smaps").splitlines()
        row = next(i for i, line in enumerate(lines) if line.endswith(str(path)))
        start, end = (int(edge, 16) for edge in lines[row].split()[0].split("-"))
        rss_kib = next(int(line.split()[1]) for line in lines[row + 1:] if line.startswith("Rss:"))
        return start, end, rss_kib

    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ):
        start, end, rss_kib = mapping()
        assert rss_kib < (end - start) // 1024
        heap_page_in._populate([(start, end)], time.monotonic() + 30)
        assert mapping()[2] == (end - start) // 1024
