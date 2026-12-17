"""A non-worker controller (Rook) can record an unassigned request; a dispatched worker can't."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from tools.registry import discover_builtin_tools, registry


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_HOME", "HERMES_KANBAN_WORKSPACES_ROOT",
                "HERMES_SESSION_KEY", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    discover_builtin_tools()
    kb.create_board("work")
    return "work"


def call(name, **args):
    return json.loads(registry.dispatch(name, args))


@pytest.mark.parametrize("extra", [{}, {"assignee": None}])
def test_controller_records_an_unassigned_request(board, extra):
    created = call("kanban_create", board=board, title="Request: triage", **extra)
    assert created.get("ok"), created
    with connect_closing(board=board) as conn:
        assert kb.get_task(conn, created["task_id"]).assignee is None


@pytest.mark.parametrize("bad", ["", "   ", 7])
def test_assignee_must_be_a_profile_name_or_null(board, bad):
    result = call("kanban_create", board=board, title="x", assignee=bad)
    assert "assignee must be a non-empty profile name or null" in result["error"]


def test_a_dispatched_worker_must_name_the_assignee(board, monkeypatch):
    parent = call("kanban_create", board=board, title="parent", assignee="ang")["task_id"]
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    result = call("kanban_create", board=board, title="child")
    assert "error" in result
    assert "without assignee" in result["error"] or "orchestrator-only" in result["error"]
    with connect_closing(board=board) as conn:
        assert [t.id for t in kb.list_tasks(conn)] == [parent]


def test_schema_allows_null_and_no_longer_requires_assignee():
    from tools.kanban_tools_schemas import KANBAN_CREATE_SCHEMA
    params = KANBAN_CREATE_SCHEMA["parameters"]
    assert params["properties"]["assignee"]["type"] == ["string", "null"]
    assert "assignee" not in params["required"]
