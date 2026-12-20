"""Quick-snapshot rotation when a DB is missing from the new snapshot (#68805).

A DB that failed to capture or was too big to copy leaves the new snapshot
incomplete. Rotation must keep the newest older snapshot that holds that DB
(the only recovery copy) and still prune everything else, so an oversized
state.db never stops rotation for good.
"""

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
