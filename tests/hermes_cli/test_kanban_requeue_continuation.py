"""A deliberate re-queue (unblock or promote) grants the owner one continuation on its existing PR."""
import hermes_bootstrap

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


def test_promote_after_the_pr_grants_one_continuation(scenario):
    conn, task, run = scenario
    assert kb.block_task(conn, task, reason="needs a rebase", expected_run_id=run)
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"
    with kb.write_txn(conn):
        kb._append_event(conn, task, "promoted", {"by": "fixture-controller"})
    assert dispatch.check_respawn_guard(conn, task) is None
    with kb.write_txn(conn):
        kb._append_event(conn, task, "blocked", {"reason": "blocked again"})
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"  # a non-benign event spends it


def test_cli_unblock_whose_reason_links_the_pr_grants_one_continuation(scenario):
    """The CLI unblock writes its UNBLOCK comment, here linking the PR, just before the unblock
    and usually in the same second: that comment is then the newest PR comment, yet the unblock
    after it is still a deliberate re-queue."""
    from hermes_cli import kanban as kc

    conn, task, run = scenario
    assert kb.schedule_task(conn, task, expected_run_id=run)
    kc.run_slash(f'unblock {task} --reason "CI failed on https://github.com/example/fixture/pull/9; fix it"')
    assert kb.get_task(conn, task).status == "ready"
    assert [c.body for c in kb.list_comments(conn, task)][-1].startswith("UNBLOCK: CI failed on https://")
    # Pin the same-second case the per-second clock makes common but not certain.
    with kb.write_txn(conn):
        stamp = conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id = ?", (task,)).fetchone()[0]
        conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ? AND body LIKE 'UNBLOCK:%'",
                     (stamp, task))
        conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ? AND kind IN ('commented', 'unblocked') "
                     "AND created_at >= ? - 5", (stamp, task, stamp))
    assert dispatch.check_respawn_guard(conn, task) is None
    assert kb.claim_task(conn, task) is not None
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"


def test_a_pr_comment_after_a_same_second_requeue_keeps_the_guard(scenario):
    conn, task, run = scenario
    assert kb.schedule_task(conn, task, expected_run_id=run)
    assert kb.unblock_task(conn, task)
    kb.add_comment(conn, task, "default", "Opened https://github.com/example/fixture/pull/10")
    with kb.write_txn(conn):
        stamp = conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id = ?", (task,)).fetchone()[0]
        conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ? AND body LIKE 'Opened%'", (stamp, task))
        conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ? AND kind IN ('commented', 'unblocked') "
                     "AND created_at >= ? - 5", (stamp, task, stamp))
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"


def test_a_requeue_before_the_newest_pr_comment_grants_nothing(scenario):
    conn, task, run = scenario
    assert kb.schedule_task(conn, task, expected_run_id=run)
    assert kb.unblock_task(conn, task)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = created_at - 120 WHERE task_id = ? "
                     "AND kind = 'unblocked'", (task,))
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"


def test_a_crash_reclaim_without_requeue_stays_guarded(scenario):
    conn, task, _run = scenario
    assert dispatch.check_respawn_guard(conn, task) == "active_pr"
