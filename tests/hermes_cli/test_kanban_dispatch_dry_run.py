"""A dispatch dry run is a preview: it reports what a real pass would do and leaves the
board, the workers and the observers alone.

It used to skip only the spawn step, so stale cards were reclaimed (their workers killed)
and ``todo`` cards promoted by a command that promised to change nothing.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_ops
from hermes_cli.plugins import get_plugin_manager

LONG_AGO = 7 * 24 * 3600


@pytest.fixture
def conn(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as c:
        yield c


@pytest.fixture
def sleeper():
    """Start real processes that stand in for live workers."""
    procs = []

    def start():
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        procs.append(proc)
        return proc

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


def _rows(conn) -> dict[str, list[tuple]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {t: [tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"')] for t in tables}


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _running(conn, title: str, pid: int, **columns) -> str:
    tid = kb.create_task(conn, title=title, assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    kbd._set_worker_pid(conn, tid, pid)
    for column, value in columns.items():
        conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, tid))
    return tid


def _promotable(conn) -> str:
    tid = kb.create_task(conn, title="parent finished", assignee="coder")
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (tid,))
    return tid


def test_dry_run_leaves_stale_and_promotable_cards_alone(conn):
    past = int(time.time()) - LONG_AGO
    stale = _running(conn, "stale", _dead_pid(), claim_expires=past)
    todo = _promotable(conn)
    before = _rows(conn)

    result = kbd.dispatch_once(conn, dry_run=True)

    assert _rows(conn) == before
    assert (result.reclaimed, result.promoted) == (1, 1)
    # The preview follows the pass through: both cards would then be started.
    assert {row[0] for row in result.spawned} == {stale, todo}


def test_dry_run_reports_what_the_next_real_pass_does(conn, sleeper):
    """Every reclaim path at once, three of them holding a live worker."""
    past = int(time.time()) - LONG_AGO
    wedged, overdue, lingering = sleeper(), sleeper(), sleeper()
    _running(conn, "wedged", wedged.pid, claim_expires=past, last_heartbeat_at=past)
    late = _running(conn, "overdue", overdue.pid, max_runtime_seconds=1)
    conn.execute("UPDATE task_runs SET started_at = ? WHERE task_id = ?", (past, late))
    crashed = _running(conn, "crashed", _dead_pid())
    orphan = _running(conn, "orphan", _dead_pid(), claim_lock=None)
    finished = _running(conn, "finished", lingering.pid)
    assert kb.complete_task(conn, finished, result="done", force=True)
    conn.execute("UPDATE task_runs SET ended_at = ? WHERE task_id = ?", (past, finished))
    _promotable(conn)

    told: list[str] = []
    manager = get_plugin_manager()
    saved = {k: list(v) for k, v in manager._hooks.items()}
    for hook in ("on_kanban_worker_stale_claim", "on_kanban_worker_exited"):
        manager._hooks.setdefault(hook, []).append(lambda hook=hook, **kw: told.append(hook))
    before = _rows(conn)
    try:
        preview = kbd.dispatch_once(conn, dry_run=True, max_spawn=0)

        assert _rows(conn) == before
        assert told == []
        assert [p.poll() for p in (wedged, overdue, lingering)] == [None, None, None]

        real = kbd.dispatch_once(conn, max_spawn=0)
    finally:
        manager._hooks = saved

    assert asdict(preview) == asdict(real)
    assert real.reclaimed == 1 and real.promoted == 1
    assert (real.timed_out, real.crashed) == ([late], [crashed])
    assert (real.reconciled_orphans, real.reaped_terminal_workers) == ([orphan], [finished])
    assert sorted(told) == ["on_kanban_worker_exited", "on_kanban_worker_stale_claim"]
    assert all(p.wait(timeout=10) is not None for p in (wedged, overdue, lingering))


def test_dry_run_previews_an_auto_block_of_a_worktree_card(conn, tmp_path):
    """The checkout receipt written with an auto-block needs a board that has a path."""
    tid = _running(conn, "last try", _dead_pid(), workspace_kind="worktree",
                   workspace_path=str(tmp_path / "wt"), max_retries=1)
    before = _rows(conn)

    assert kbd.dispatch_once(conn, dry_run=True).auto_blocked == [tid]
    assert _rows(conn) == before


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_labels_a_dry_run_as_would_do(conn, capsys, as_json):
    past = int(time.time()) - LONG_AGO
    _running(conn, "stale", _dead_pid(), claim_expires=past)
    orphan = _running(conn, "orphan", _dead_pid(), claim_lock=None)
    _promotable(conn)
    before = _rows(conn)

    kanban_ops._cmd_dispatch(argparse.Namespace(dry_run=True, max=None, failure_limit=5, json=as_json))

    out = capsys.readouterr().out
    assert _rows(conn) == before
    if as_json:
        payload = json.loads(out)
        assert payload["dry_run"] is True
        assert (payload["reclaimed"], payload["promoted"]) == (1, 1)
        assert payload["reconciled_orphans"] == [orphan]
        return
    lines = out.splitlines()
    assert lines[0].startswith("Dry run: nothing was changed.")
    assert "Would reclaim: 1" in lines and "Would promote: 1" in lines
    assert any(line.startswith("Would requeue") and orphan in line for line in lines)
    assert not any(line.startswith(("Reclaimed", "Promoted", "Spawned")) for line in lines)


def test_cli_does_not_preview_a_board_another_dispatcher_holds(conn, capsys, monkeypatch):
    monkeypatch.setattr(kbd, "dispatch_once", lambda *a, **k: kbd.DispatchResult(skipped_locked=True))

    kanban_ops._cmd_dispatch(argparse.Namespace(dry_run=True, max=None, failure_limit=5, json=False))

    out = capsys.readouterr().out
    assert "A real pass would do this" not in out
    assert "another dispatcher holds this board's lock" in out
