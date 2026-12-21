"""A parked card returns to work once its stated release time passes, through the
``scheduled_until`` deadline timer, whichever form stated the time."""
import hermes_bootstrap

import datetime
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd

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


def epoch(stamp):
    return int(datetime.datetime.fromisoformat(stamp).timestamp())


@pytest.mark.parametrize("reason", [
    f"SCHEDULED_UNTIL={PAST} quota resets",
    json.dumps({"release_at": PAST, "why": "quota resets"}),
])
def test_due_release_time_returns_card_to_work(conn, reason):
    task = park(conn, reason)
    assert kb.get_task(conn, task).scheduled_until == epoch(PAST)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task).status == "ready"
    assert kb.list_events(conn, task_id=task)[-1].payload["reason"] == "scheduled deadline elapsed"


@pytest.mark.parametrize("reason", [
    f"SCHEDULED_UNTIL={FUTURE}",
    json.dumps({"release_at": FUTURE}),
    # The JSON alias is read exactly as Rook's orphan check reads it: no offset or
    # no time means no timer (Rook then follows up itself), never an error.
    json.dumps({"release_at": "2026-01-01T00:00:00"}),
    json.dumps({"release_at": "tomorrow"}),
    json.dumps({"release_at": "2026-01-01"}),
    json.dumps({"follow_up_at": PAST}),
    "Parked by Rook: resume when review lands",
    None,
])
def test_card_without_a_due_release_time_stays_parked(conn, reason):
    task = park(conn, reason)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task).status == "scheduled"


def test_newest_park_reason_governs(conn):
    task = park(conn, json.dumps({"release_at": PAST}))
    assert kb.schedule_task(conn, task, reason=f"SCHEDULED_UNTIL={FUTURE}")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task).status == "scheduled"
    assert kb.schedule_task(conn, task, reason=json.dumps({"release_at": PAST}))
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task).status == "ready"


def test_explicit_until_beats_a_json_release_at(conn):
    task = kb.create_task(conn, title="Wait", assignee="default")
    assert kb.schedule_task(conn, task, reason=json.dumps({"release_at": PAST}), until=FUTURE)
    assert kb.get_task(conn, task).scheduled_until == epoch(FUTURE)


def test_dispatch_tick_releases_due_cards(conn):
    task = park(conn, json.dumps({"release_at": PAST}))
    kbd.dispatch_once(conn, dry_run=True)
    assert kb.get_task(conn, task).status == "ready"


@pytest.mark.parametrize("reason", [
    json.dumps({"release_at": PAST, "owner": "default"}),
    f"SCHEDULED_UNTIL={PAST} recheck",
])
def test_card_parked_before_the_upgrade_releases(conn, reason):
    """A board parked by the old fork has no ``scheduled_until`` column; the upgrade's
    backfill arms the timer from the parking reason, JSON ``release_at`` included."""
    task = park(conn, reason)
    future_task = park(conn, json.dumps({"release_at": FUTURE}))
    conn.execute("ALTER TABLE tasks DROP COLUMN scheduled_until")
    kbc._migrate_add_optional_columns(conn)
    assert kb.get_task(conn, task).scheduled_until == epoch(PAST)
    assert kb.get_task(conn, future_task).scheduled_until == epoch(FUTURE)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task).status == "ready"
    assert kb.get_task(conn, future_task).status == "scheduled"
