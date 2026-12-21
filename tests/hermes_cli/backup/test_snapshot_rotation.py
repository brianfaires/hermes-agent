"""Quick-snapshot rotation when a DB is missing from the new snapshot (#68805).

Any DB an older snapshot holds but the new one lacks (gone from HERMES_HOME,
failed to capture, copy raised OSError such as ENOSPC, or too big to copy)
leaves the new snapshot incomplete. Rotation must keep the newest older
snapshot that holds that DB (the only recovery copy) and still prune
everything else, so an oversized state.db never stops rotation for good.
"""

import errno
import json
import sqlite3
from unittest.mock import patch

import pytest

from hermes_cli.backup import create_quick_snapshot, list_quick_snapshots
from tests.hermes_cli.test_backup import _advance_backup_clock


@pytest.fixture
def hermes_home(tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model:\n  provider: openrouter\n")
    (home / "cron").mkdir()
    (home / "cron" / "jobs.json").write_text('{"jobs": []}\n')
    conn = sqlite3.connect(str(home / "state.db"))
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, data TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', 'hello world')")
    conn.commit()
    conn.close()
    return home


def _snapshot(home, label, **kw):
    _advance_backup_clock()
    snap_id = create_quick_snapshot(label=label, hermes_home=home, **kw)
    assert snap_id is not None
    return snap_id


def _ids(home):
    return [s["id"] for s in list_quick_snapshots(limit=100, hermes_home=home)]


def test_oversized_db_keeps_older_complete_snapshot(hermes_home):
    """keep=1 with state.db over the size cap must not prune the older
    snapshot holding the only recoverable state.db."""
    first = _snapshot(hermes_home, "complete")
    assert (hermes_home / "state-snapshots" / first / "state.db").exists()

    second = _snapshot(hermes_home, "oversized", max_file_size=1024, keep=1)
    second_dir = hermes_home / "state-snapshots" / second
    assert not (second_dir / "state.db").exists()
    meta = json.loads((second_dir / "manifest.json").read_text())
    assert "state.db" in meta["oversized_skipped"]

    assert _ids(hermes_home) == [second, first]


def test_oversized_db_still_rotates_when_no_older_snapshot_holds_it(hermes_home):
    """No older snapshot holds state.db, so there is nothing to protect:
    keep=1 rotates the older generations out as usual."""
    ids = [_snapshot(hermes_home, f"big{i}", max_file_size=1024, keep=1) for i in range(3)]
    assert _ids(hermes_home) == [ids[-1]]
    assert not (hermes_home / "state-snapshots" / ids[-1] / "state.db").exists()


def test_oversized_db_keeps_only_newest_older_copy_of_it(hermes_home):
    """Rotation spares exactly the newest older snapshot holding state.db;
    older holders and generations lacking it are pruned (bounded at keep + 1)."""
    old_holder = _snapshot(hermes_home, "old")
    new_holder = _snapshot(hermes_home, "new")
    big = [_snapshot(hermes_home, f"big{i}", max_file_size=1024, keep=1) for i in range(3)]

    assert _ids(hermes_home) == [big[-1], new_holder]
    assert old_holder not in _ids(hermes_home)


def test_failed_db_keeps_newest_older_copy_and_rotates_rest(hermes_home):
    """A DB that fails to capture spares the newest older snapshot holding it
    and nothing else."""
    holder = _snapshot(hermes_home, "holder")
    lacking = _snapshot(hermes_home, "lacking", max_file_size=1024, keep=5)
    with patch("hermes_cli.backup._snapshot_db", return_value=False):
        failed = _snapshot(hermes_home, "failed", keep=1)

    assert _ids(hermes_home) == [failed, holder]
    assert lacking not in _ids(hermes_home)


def _snap_dir(home, snap_id):
    return home / "state-snapshots" / snap_id


def test_absent_db_keeps_newest_older_copy_and_rotates_rest(hermes_home):
    """state.db gone from HERMES_HOME: the newest older holder survives keep=1,
    older holders and generations lacking it rotate out."""
    old_holder = _snapshot(hermes_home, "old")
    new_holder = _snapshot(hermes_home, "new")
    (hermes_home / "state.db").unlink()
    gone = [_snapshot(hermes_home, f"gone{i}", keep=1) for i in range(3)]

    assert not (_snap_dir(hermes_home, gone[-1]) / "state.db").exists()
    assert _ids(hermes_home) == [gone[-1], new_holder]
    assert old_holder not in _ids(hermes_home)


def test_absent_board_db_keeps_newest_older_copy(hermes_home):
    """A DB under a directory entry (a Kanban board) is covered too."""
    board = hermes_home / "kanban" / "boards" / "work"
    board.mkdir(parents=True)
    conn = sqlite3.connect(str(board / "kanban.db"))
    conn.execute("CREATE TABLE tasks (id TEXT)")
    conn.commit()
    conn.close()
    holder = _snapshot(hermes_home, "holder")
    (board / "kanban.db").unlink()
    gone = _snapshot(hermes_home, "gone", keep=1)

    assert _ids(hermes_home) == [gone, holder]


def test_copy_oserror_keeps_newest_older_copy_and_drops_partial(hermes_home):
    """A DB copy that raises (ENOSPC mid-write) is a failed DB: its truncated
    file is not published, and the newest older holder survives keep=1."""
    holder = _snapshot(hermes_home, "holder")
    lacking = _snapshot(hermes_home, "lacking", max_file_size=1024, keep=5)

    def _disk_full(src, dst):
        dst.write_bytes(b"SQLite format 3\x00 truncated")
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch("hermes_cli.backup._snapshot_db", side_effect=_disk_full):
        failed = _snapshot(hermes_home, "enospc", keep=1)

    failed_dir = _snap_dir(hermes_home, failed)
    assert not (failed_dir / "state.db").exists()
    meta = json.loads((failed_dir / "manifest.json").read_text())
    assert meta["failed_dbs"] == ["state.db"]
    assert "state.db" not in meta["files"]
    assert _ids(hermes_home) == [failed, holder]
    assert lacking not in _ids(hermes_home)


def test_unlisted_db_file_in_older_snapshot_is_not_a_holder(hermes_home):
    """Only DBs a snapshot's manifest lists count as recoverable copies; a stray
    truncated file an older build left behind protects nothing."""
    stray = _snapshot(hermes_home, "stray", max_file_size=1024)
    (_snap_dir(hermes_home, stray) / "state.db").write_bytes(b"truncated")
    (hermes_home / "state.db").unlink()
    newest = _snapshot(hermes_home, "newest", keep=1)

    assert _ids(hermes_home) == [newest]


def test_complete_snapshot_rotates_normally(hermes_home):
    """Nothing missing: keep=1 leaves only the new snapshot."""
    for i in range(3):
        last = _snapshot(hermes_home, f"full{i}", keep=1)
    assert _ids(hermes_home) == [last]


def test_malformed_older_manifest_holds_nothing(hermes_home):
    """An older manifest whose ``files`` is not a mapping is not restorable and
    must not break the new snapshot's rotation."""
    bad = _snapshot(hermes_home, "bad")
    manifest = _snap_dir(hermes_home, bad) / "manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "files": 5}))
    (hermes_home / "state.db").unlink()
    newest = _snapshot(hermes_home, "newest", keep=1)

    assert _ids(hermes_home) == [newest]
