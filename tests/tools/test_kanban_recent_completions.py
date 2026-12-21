"""Bounded interval reporting through the native Kanban list interface."""
import base64
import json
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import kanban_recent_completions as recent
from tools import kanban_tools as kt


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(key, raising=False)
    conn = kbc.connect()
    yield conn
    conn.close()


def seed(conn, task_id, completed_at, priority=0, status="done", assignee="alice", tenant="one"):
    conn.execute(
        "INSERT INTO tasks (id,title,status,created_at,completed_at,priority,assignee,tenant) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (task_id, task_id, status, 1, completed_at, priority, assignee, tenant),
    )


def listing(**args):
    return json.loads(kt._handle_list(args))


def test_recent_completions_are_not_masked_by_old_priority_cards(board):
    for i in range(205):
        seed(board, f"old-{i:03}", 99, priority=100)
    for i in range(4):
        seed(board, f"recent-{i}", 100 + i)
    legacy = listing(status="done", limit=200)
    assert all(t["id"].startswith("old-") for t in legacy["tasks"])
    result = listing(completed_since=100, completed_until=104)
    assert "error" not in result, result
    assert [t["id"] for t in result["tasks"]] == ["recent-3", "recent-2", "recent-1", "recent-0"]
    assert result["next_cursor"] is None
    assert result["promoted"] == 0


def test_pages_are_exhaustive_with_ties_bounds_and_filters(board):
    for i in range(213):
        seed(board, f"recent-{i:03}", 100 + i // 80)
    seed(board, "before", 99)
    seed(board, "until", 103)
    seed(board, "reopened", 101, status="todo")
    seed(board, "archived", 101, status="archived")
    seed(board, "other-assignee", 101, assignee="bob")
    seed(board, "other-tenant", 101, tenant="two")
    interval = dict(completed_since=100, completed_until=103, assignee="ALICE", tenant="one")
    assert listing(**interval)["count"] == 50
    capped = listing(**interval, limit=200)
    assert capped["count"] == 200 and capped["next_cursor"]
    assert "error" in listing(**interval, limit=201)
    args = dict(**interval, limit=37)
    ids = []
    cursors = []
    while True:
        result = listing(**args)
        assert "error" not in result, result
        assert result["count"] <= 37
        ids.extend(t["id"] for t in result["tasks"])
        if result["next_cursor"] is None:
            assert not result["truncated"]
            break
        assert result["truncated"]
        assert result["next_cursor"] not in cursors
        cursors.append(result["next_cursor"])
        args["cursor"] = result["next_cursor"]
    assert ids == [f"recent-{i:03}" for i in range(212, -1, -1)]
    assert len(set(ids)) == 213
    assert listing(completed_since=200, completed_until=201)["tasks"] == []
    # Deletion between pages can leave a valid continuation with no remaining rows.
    board.execute("DELETE FROM tasks WHERE id LIKE 'recent-%' AND id < 'recent-028'")
    end = listing(**args)
    assert end["tasks"] == []
    assert end["next_cursor"] is None


def test_explicit_nulls_are_absent_filters(board):
    """Model-emitted nulls for the interval keys keep a plain list working, like the other filters."""
    seed(board, "plain", 100)
    result = listing(completed_since=None, completed_until=None, cursor=None)
    assert "error" not in result, result
    assert [t["id"] for t in result["tasks"]] == ["plain"]
    paged = listing(completed_since=100, completed_until=200, cursor=None)
    assert [t["id"] for t in paged["tasks"]] == ["plain"]


@pytest.mark.parametrize("args", [
    {"completed_since": 100}, {"completed_until": 200}, {"cursor": "bad"},
    *({"completed_since": v, "completed_until": 200} for v in [True, 1.0, "1", -1, 2**63, None]),
    *({"completed_since": 100, "completed_until": v} for v in [False, 200.0, "200", -1, 2**63, None, 100, 99]),
    {"completed_since": 100, "completed_until": 200, "status": "ready"},
    {"completed_since": 100, "completed_until": 200, "status": None},
    {"completed_since": 100, "completed_until": 200, "include_archived": True},
    {"completed_since": 100, "completed_until": 200, "cursor": "!"},
    {"completed_since": 100, "completed_until": 200, "cursor": "x" * 2049},
])
def test_invalid_arguments_never_open_a_board(monkeypatch, args):
    def forbidden(*a, **kw):
        pytest.fail("invalid input opened a database")
    monkeypatch.setattr(kbc, "connect", forbidden)
    monkeypatch.setattr(recent, "connect_readonly", forbidden)
    assert "error" in listing(**args)


def test_cursors_reject_scope_and_payload_changes(board, monkeypatch):
    seed(board, "a", 100)
    seed(board, "b", 100)
    args = dict(completed_since=100, completed_until=200, assignee="alice", tenant="one", limit=1)
    token = listing(**args)["next_cursor"]
    payload = json.loads(base64.urlsafe_b64decode(token))
    def forbidden(*a, **kw):
        pytest.fail("invalid cursor opened a database")
    monkeypatch.setattr(recent, "connect_readonly", forbidden)
    for changed in ({"board": "other"}, {"completed_since": 99}, {"completed_until": 201},
                    {"assignee": "bob"}, {"tenant": "two"}):
        assert "error" in listing(**(args | changed), cursor=token)
    for changed in ([], {}, payload + [0], [True, *payload[1:]], [2, *payload[1:]],
                    [1, payload[1], 99, "a"], [1, payload[1], 200, "a"],
                    [1, payload[1], True, "a"], [1, payload[1], 100.0, "a"],
                    [1, payload[1], "100", "a"], [1, payload[1], 100, 123],
                    [1, payload[1], 100, ""], [1, payload[1], 100, "a" * 257]):
        bad = base64.urlsafe_b64encode(json.dumps(changed).encode()).decode()
        assert "error" in listing(**args, cursor=bad)


def snapshot(conn):
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
    return {r[0]: conn.execute('SELECT * FROM "' + r[0].replace('"', '""') + '"').fetchall() for r in tables}


def test_readonly_cold_path_preserves_every_table_and_skips_initializers(board, monkeypatch):
    seed(board, "done", 100)
    seed(board, "promotable", None, status="todo")
    before = snapshot(board)
    statements = []
    original_connect = sqlite3.connect
    def traced_connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(kbc.sqlite3, "connect", traced_connect)
    path = kb.kanban_db_path()
    files_before = set(path.parent.iterdir())
    kbc._INITIALIZED_PATHS.clear()
    def forbidden(*a, **kw):
        pytest.fail("read-only reporting reached a write-capable lifecycle")
    monkeypatch.setattr(kbc, "connect", forbidden)
    monkeypatch.setattr(kb, "init_db", forbidden)
    monkeypatch.setattr(kb, "recompute_ready", forbidden)
    result = listing(completed_since=100, completed_until=101)
    assert "error" not in result, result
    assert result["promoted"] == 0
    assert snapshot(board) == before
    assert set(path.parent.iterdir()) == files_before
    assert all(sql.startswith(("SELECT", "PRAGMA query_only=ON")) for sql in statements)
    conn = recent.connect_readonly()
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE tasks SET status='ready'")
    finally:
        conn.close()


def test_missing_and_uninitialized_boards_are_not_created_or_initialized(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "boards"))
    before = set(tmp_path.rglob("*"))
    assert "error" in listing(completed_since=1, completed_until=2, board="absent")
    assert set(tmp_path.rglob("*")) == before
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(path))
    before = path.read_bytes()
    files = set(tmp_path.rglob("*"))
    assert "error" in listing(completed_since=1, completed_until=2)
    assert path.read_bytes() == before
    assert set(tmp_path.rglob("*")) == files


def test_compact_redacted_output_and_admission(board, monkeypatch):
    seed(board, "done", 100)
    board.execute("UPDATE tasks SET title=?, body=?, result=? WHERE id='done'", (
        "api_key=sk-" + "a" * 48 + " " + "x" * 10000, "BODY" * 100000, "RESULT" * 100000))
    output = kt._handle_list({"completed_since": 100, "completed_until": 101})
    result = json.loads(output)
    assert "error" not in result, result
    assert "sk-" + "a" * 48 not in output
    assert "BODY" not in output and "RESULT" not in output
    assert len(output) < 2000
    monkeypatch.setenv("HERMES_KANBAN_TASK", "done")
    assert "orchestrator-only" in listing(completed_since=100, completed_until=101)["error"]


def test_explicit_boards_and_implicit_switches_bind_cursor_scope(board, monkeypatch):
    seed(board, "default-a", 100)
    seed(board, "default-b", 100)
    args = dict(completed_since=100, completed_until=101, limit=1)
    cursor = listing(**args)["next_cursor"]
    kb.create_board("other")
    with kbc.connect(board="other") as other:
        seed(other, "other-a", 100)
        seed(other, "other-b", 100)
    other.close()
    result = listing(**args, board="other")
    assert result["tasks"][0]["id"] == "other-b"
    assert "error" in listing(**args, board="other", cursor=cursor)
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "other")
    assert listing(**args)["tasks"][0]["id"] == "other-b"
    assert "error" in listing(**args, cursor=cursor)
    assert listing(**args, board="default")["tasks"][0]["id"] == "default-b"


def test_delegated_admission_stays_hidden(board, monkeypatch):
    from agent.delegation_context import delegated_child_context

    monkeypatch.setattr(kt, "_profile_has_kanban_toolset", lambda: True)
    assert kt._check_kanban_orchestrator_mode()
    with delegated_child_context():
        assert not kt._check_kanban_orchestrator_mode()
        monkeypatch.setenv("HERMES_KANBAN_TASK", "parent")
        assert "orchestrator-only" in listing(completed_since=100, completed_until=101)["error"]
