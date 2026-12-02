"""The dispatcher returns a parked card to work once its stated release time passes."""
import hermes_bootstrap

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from hermes_cli.kanban_db_schedule import release_due_scheduled

PAST = "2026-01-01T00:00:00Z"
FUTURE = "2099-01-01T00:00:00+00:00"


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    with kbc.connect_closing() as conn:
        yield conn


def park(conn, reason):
    task = kb.create_task(conn, title="Wait", assignee="default")
    assert kb.claim_task(conn, task)
    run = kb.get_task(conn, task).current_run_id
    assert kb.schedule_task(conn, task, reason=reason, expected_run_id=run)
    return task


@pytest.mark.parametrize("reason", [
    f"SCHEDULED_UNTIL={PAST} quota resets",
    json.dumps({"release_at": PAST, "why": "quota resets"}),
])
def test_due_release_time_returns_card_to_work(conn, reason):
    task = park(conn, reason)
    assert release_due_scheduled(conn) == [task]
    assert kb.get_task(conn, task).status == "ready"
    assert release_due_scheduled(conn) == []


@pytest.mark.parametrize("reason", [
    f"SCHEDULED_UNTIL={FUTURE}",
    json.dumps({"release_at": FUTURE}),
    "SCHEDULED_UNTIL=2026-01-01T00:00:00",
    "Parked by Rook: resume when review lands",
    None,
])
def test_card_without_a_due_offset_release_time_stays_parked(conn, reason):
    task = park(conn, reason)
    assert release_due_scheduled(conn) == []
    assert kb.get_task(conn, task).status == "scheduled"


def test_newest_park_reason_governs(conn):
    task = park(conn, f"SCHEDULED_UNTIL={PAST}")
    assert kb.schedule_task(conn, task, reason=f"SCHEDULED_UNTIL={FUTURE}")
    assert release_due_scheduled(conn) == []
    assert kb.get_task(conn, task).status == "scheduled"


def test_dispatch_tick_releases_due_cards(conn):
    task = park(conn, f"SCHEDULED_UNTIL={PAST}")
    result = kbd.dispatch_once(conn, dry_run=True)
    assert result.released_scheduled == [task]
    assert kb.get_task(conn, task).status == "ready"
