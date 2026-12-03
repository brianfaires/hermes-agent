"""A parked card (scheduled or todo) can become a human decision wait."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_db_schedule import release_due_scheduled


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _park(conn, tid: str, *, release_in: float) -> None:
    at = (datetime.now(UTC) + timedelta(seconds=release_in)).isoformat()
    assert kb.schedule_task(conn, tid, reason=json.dumps({"release_at": at, "why": "wait"}))
    assert kb.get_task(conn, tid).status == "scheduled"


def test_scheduled_card_blocks_as_needs_input_and_drops_its_release(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked work", assignee="ang")
        _park(conn, tid, release_in=60)
        assert kb.block_task(conn, tid, reason="Brian: approve the test slice?", kind="needs_input")
        task = kb.get_task(conn, tid)
        assert (task.status, task.block_kind) == ("blocked", "needs_input")
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='blocked' "
            "ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        assert json.loads(event["payload"])["source_status"] == "scheduled"
        assert release_due_scheduled(conn, now=time.time() + 3600) == []
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, tid).status == "blocked"


def test_todo_card_blocks_as_needs_input(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        tid = kb.create_task(conn, title="waiting child", parents=[parent])
        assert kb.get_task(conn, tid).status == "todo"
        assert kb.block_task(conn, tid, reason="needs a decision", kind="needs_input")
        assert kb.get_task(conn, tid).status == "blocked"


def test_parked_card_with_a_live_claim_is_refused(kanban_home: Path) -> None:
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="parked work")
        _park(conn, tid, release_in=60)
        conn.execute("UPDATE tasks SET claim_lock='host:1' WHERE id=?", (tid,))
        conn.commit()
        assert not kb.block_task(conn, tid, reason="x", kind="needs_input")
        assert kb.get_task(conn, tid).status == "scheduled"
