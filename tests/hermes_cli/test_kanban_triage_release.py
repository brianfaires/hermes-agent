"""Releasing a card from ``triage`` as-is (``release_triage_task``).

Block-loop detection routes a card to ``triage``; ``promote``/``unblock`` used to
refuse it and ``specify`` rewrites the body, so no supported path returned the
card to the pool unchanged. The release keeps title/body/assignee, re-gates on
parents, needs a reason, and records it as an ``unblocked`` event + comment.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_respawn_guard as krg
from hermes_cli.kanban_triage_release import release_triage_task


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "rook")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _claim(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


def _loop_to_triage(conn, tid):
    """Drive ``tid`` through the real unblock-loop breaker into ``triage``."""
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason="need creds", kind="capability")
    assert kb.unblock_task(conn, tid)
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason="need creds", kind="capability")
    assert kb.get_task(conn, tid).status == "triage"


def _cli_unblock(ids, reason=None):
    return kanban_cli._cmd_unblock(argparse.Namespace(task_ids=list(ids), reason=reason))


def test_release_keeps_card_and_records_reason(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="Original title", body="Original body", assignee="ang")
        _loop_to_triage(conn, tid)
        before = kb.get_task(conn, tid)

        assert release_triage_task(conn, tid, actor="rook", reason="creds granted") == "ready"

        after = kb.get_task(conn, tid)
        assert (after.status, after.title, after.body, after.assignee) == (
            "ready", "Original title", "Original body", "ang")
        assert after.current_run_id is None
        # Loop memory survives (as with unblock): the same cause returns it to triage.
        assert (after.block_kind, after.block_recurrences) == (before.block_kind, before.block_recurrences)
        ev = [e for e in kb.list_events(conn, tid) if e.kind == "unblocked"][-1]
        assert ev.payload == {"from_status": "triage", "status": "ready", "resume_status": "ready",
                              "actor": "rook", "reason": "creds granted"}
        assert not [e for e in kb.list_events(conn, tid) if e.kind in ("specified", "edited")]
        comment = kb.list_comments(conn, tid)[-1]
        assert comment.author == "rook" and "creds granted" in comment.body

        # It runs again, and a same-cause re-block goes straight back to triage.
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.block_task(conn, tid, reason="still no creds", kind="capability")
        assert kb.get_task(conn, tid).status == "triage"


def test_release_is_parent_gated_and_not_sticky(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = kb.create_task(conn, title="child", body="keep me", parents=[parent], triage=True)
        assert kb.get_task(conn, child).status == "triage"

        assert release_triage_task(conn, child, actor="rook", reason="spec is fine") == "todo"
        assert kb.get_task(conn, child).body == "keep me"
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "todo"

        _claim(conn, parent)
        assert kb.complete_task(conn, parent, result="done")
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "ready"


def test_release_returns_reviewer_lane_card_to_review(kanban_home: Path) -> None:
    """A review run that loops into triage goes back to review, not to ready where
    the reviewer assignee would be spawned as the implementer."""
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="impl", body="as is", assignee="worker")
        _claim(conn, tid)
        assert kb.request_review(conn, tid, summary="done", reviewer="ang")
        for _ in range(2):
            assert kb.claim_review_task(conn, tid, claimer="ang") is not None
            assert kb.block_task(conn, tid, reason="need a decision", kind="needs_input")
            if kb.get_task(conn, tid).status == "blocked":
                assert kb.unblock_task(conn, tid)
                assert kb.get_task(conn, tid).status == "review"
        assert kb.get_task(conn, tid).status == "triage"

        assert release_triage_task(conn, tid, actor="rook", reason="decided") == "review"
        t = kb.get_task(conn, tid)
        assert (t.status, t.assignee, t.body) == ("review", "ang", "as is")


def test_release_refuses_blank_reason_and_non_triage(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", triage=True)
        with pytest.raises(ValueError):
            release_triage_task(conn, tid, actor="rook", reason="   ")
        assert kb.get_task(conn, tid).status == "triage"

        todo = kb.create_task(conn, title="plain")
        status = kb.get_task(conn, todo).status
        assert release_triage_task(conn, todo, actor="rook", reason="x") is None
        assert kb.get_task(conn, todo).status == status
        assert release_triage_task(conn, "t_missing", actor="rook", reason="x") is None


def test_release_grants_pr_continuation(kanban_home: Path) -> None:
    """The release is a deliberate re-queue: the respawn guard lets the owner
    continue an open PR named in an earlier comment (as after an unblock)."""
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="ang")
        kb.add_comment(conn, tid, "ang", "PR: https://github.com/o/r/pull/7")
        _loop_to_triage(conn, tid)
        release_triage_task(conn, tid, actor="rook", reason="CI fixed upstream")
        assert krg.check_respawn_guard(conn, tid) is None


def test_promote_points_triage_at_release(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", triage=True)
        ok, err = kb.promote_task(conn, tid, actor="rook")
        assert not ok and "unblock --reason" in err


def test_cli_unblock_releases_triage_only_with_reason(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with kbc.connect_closing() as conn:
        triaged = kb.create_task(conn, title="t", body="as is", triage=True)
        blocked = kb.create_task(conn, title="b")
        kb.block_task(conn, blocked, reason="wait")

    assert _cli_unblock([triaged]) == 1
    assert "pass --reason" in capsys.readouterr().err
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, triaged).status == "triage"

    assert _cli_unblock([triaged, blocked], reason="reviewed, release as-is") == 0
    out = capsys.readouterr().out
    assert f"Released {triaged} from triage → ready" in out
    assert f"Unblocked {blocked}" in out
    with kbc.connect_closing() as conn:
        t = kb.get_task(conn, triaged)
        assert (t.status, t.body) == ("ready", "as is")
        assert kb.get_task(conn, blocked).status == "ready"
        assert kb.list_comments(conn, triaged)[-1].author == "rook"


def test_tool_unblock_releases_triage(kanban_home: Path) -> None:
    from tools import kanban_tools as kt

    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", body="as is", assignee="ang", triage=True)
        blocked = kb.create_task(conn, title="b")
        kb.block_task(conn, blocked, reason="wait")

    refused = json.loads(kt._handle_unblock({"task_id": tid}))
    assert "reason" in refused["error"]

    out = json.loads(kt._handle_unblock({"task_id": tid, "reason": "release as-is"}))
    assert out == {"ok": True, "task_id": tid, "status": "ready", "released_from": "triage"}

    out = json.loads(kt._handle_unblock({"task_id": blocked, "reason": "answered"}))
    assert out["ok"] is True and out["status"] == "ready"
    with kbc.connect_closing() as conn:
        t = kb.get_task(conn, tid)
        assert (t.status, t.body, t.assignee) == ("ready", "as is", "ang")
        assert kb.list_comments(conn, tid)[-1].author == "rook"
        assert "answered" in kb.list_comments(conn, blocked)[-1].body
