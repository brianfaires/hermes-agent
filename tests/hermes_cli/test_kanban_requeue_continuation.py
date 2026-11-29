"""A deliberate re-queue (unblock or promote) grants the owner one continuation on its existing PR."""
import hermes_bootstrap  # noqa: F401

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as dispatch


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("{}\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="Deliver existing PR", assignee="default",
                              workspace_kind="dir", workspace_path=str(tmp_path))
        claimed = kb.claim_task(conn, task)
        kb.add_comment(conn, task, "default", "Published https://github.com/example/fixture/pull/9")
        # Second-granularity clocks: put the PR comment strictly before the re-queue under test.
        with kb.write_txn(conn):
            conn.execute("UPDATE task_comments SET created_at = created_at - 60 WHERE task_id = ?", (task,))
        yield conn, task, claimed.current_run_id


def test_unblock_after_the_pr_grants_one_continuation(scenario):
    conn, task, run = scenario
    assert kb.schedule_task(conn, task, expected_run_id=run)
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"  # parked, not yet re-queued
    assert kb.unblock_task(conn, task, expected_scheduled_run_id=run, note="CI failed; fix the PR")
    assert dispatch.check_respawn_guard(conn, task) is None
    kb.add_comment(conn, task, "default", "still working")  # benign events keep the grant
    assert dispatch.check_respawn_guard(conn, task) is None
    assert kb.claim_task(conn, task) is not None  # the continuation is used up by its claim
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"


def test_a_crash_reclaim_without_requeue_stays_guarded(scenario):
    conn, task, _run = scenario
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"
