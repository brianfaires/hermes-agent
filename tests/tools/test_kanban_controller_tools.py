"""Controller parity through registry dispatch and disposable real boards."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from tools.registry import discover_builtin_tools, registry


@pytest.fixture
def controller(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_HOME", "HERMES_KANBAN_WORKSPACES_ROOT",
                "HERMES_SESSION_KEY", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    discover_builtin_tools()
    kb.create_board("requests")
    return "requests"


def call(name, **args):
    return json.loads(registry.dispatch(name, args))


@pytest.mark.parametrize("assignment", [{}, {"assignee": None}])
def test_controller_creates_unassigned_request_idempotently(controller, assignment, monkeypatch):
    args = dict(title="request", board=controller, idempotency_key="request-1", **assignment)
    first = call("kanban_create", **args)
    assert first.get("ok"), first
    assert call("kanban_create", **args)["task_id"] == first["task_id"]
    with connect_closing(board=controller) as conn:
        assert kb.get_task(conn, first["task_id"]).assignee is None
    monkeypatch.setenv("HERMES_KANBAN_TASK", first["task_id"])
    assert "error" in call("kanban_create", **args)
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    from agent.delegation_context import delegated_child_context
    with delegated_child_context():
        assert "error" in call("kanban_create", **args)


def test_controller_routes_request_through_existing_kernels(controller, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import kanban_diagnostics as kd
    from hermes_cli.config import load_config

    tid = call("kanban_create", board=controller, title="rough", triage=True)["task_id"]
    target = dict(board=controller, task_id=tid)
    edited = call("kanban_edit", **target, title="specific request", body="details", priority=7)
    assert edited.get("ok"), edited
    assert edited["task"]["title"] == "specific request"
    assert call("kanban_assign", **target, profile="builder")["task"]["assignee"] == "builder"
    sub = call("kanban_notify_subscribe", **target, platform="discord", chat_id="chat",
               notifier_profile="coordinator", parent_chat_id="parent", guild_id="guild",
               delivery_mode="notify+wake")
    assert sub.get("subscription", {}).get("notifier_profile") == "coordinator", sub
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=json.dumps({"title": "specified", "body": "Acceptance criteria"})))])
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **kw: response)
    specified = call("kanban_specify", **target)
    assert specified.get("ok"), specified
    with connect_closing(board=controller) as conn:
        assert specified["task"]["status"] == kb.get_task(conn, tid).status
        assert kb.block_task(conn, tid, reason="approval", kind="needs_input")
        expected = [d.to_dict() for d in kd.compute_task_diagnostics(
            kb.get_task(conn, tid), kb.list_events(conn, tid), kb.list_runs(conn, tid),
            config=kd.config_from_runtime_config(load_config()), graph=kb.task_graph_context(conn, tid))]
    diagnostics = call("kanban_diagnostics", **target)
    assert diagnostics.get("tasks", [{}])[0].get("diagnostics") == expected, diagnostics
    assert call("kanban_promote", **target, dry_run=True)["task"]["status"] == "blocked"
    assert call("kanban_promote", **target, reason="approved")["task"]["status"] == "ready"
    assert call("kanban_archive", **target)["task"]["status"] == "archived"
    with connect_closing(board=controller) as conn:
        assert kb.get_task(conn, tid).status == "archived"


@pytest.mark.parametrize("tool,fields", [
    ("kanban_edit", {"title": "changed"}),
    ("kanban_assign", {"profile": "other"}),
    ("kanban_promote", {}), ("kanban_archive", {}),
    ("kanban_notify_subscribe", {"platform": "discord", "chat_id": "destination"}),
    ("kanban_specify", {}), ("kanban_diagnostics", {}),
])
def test_controller_operations_refuse_workers_delegates_and_unknown_args(
        controller, monkeypatch, tool, fields):
    from agent.delegation_context import delegated_child_context, DELEGATED_CHILD_ENV_MARKER
    from dataclasses import asdict
    tid = call("kanban_create", title="protected", board=controller, assignee="builder")["task_id"]
    args = dict(task_id=tid, board=controller, **fields)
    with connect_closing(board=controller) as conn:
        kb.claim_task(conn, tid)
        before = asdict(kb.get_task(conn, tid))
        events = kb.list_events(conn, tid)
        for run_id in ("", "-1"):
            monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
            monkeypatch.setenv("HERMES_KANBAN_RUN_ID", run_id)
            assert "orchestrator-only" in call(tool, **args)["error"]
        monkeypatch.delenv("HERMES_KANBAN_TASK")
        with delegated_child_context():
            assert "child" in call(tool, **args)["error"]
        monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, str(kb.boards_root()))
        assert "child" in call(tool, **args)["error"]
        monkeypatch.delenv(DELEGATED_CHILD_ENV_MARKER)
        assert "unknown parameter" in call(tool, **args, force=True)["error"]
        assert asdict(kb.get_task(conn, tid)) == before
        assert kb.list_events(conn, tid) == events


def test_edit_result_and_assignment_preserve_run_contracts(controller):
    tid = call("kanban_create", title="draft", board=controller, assignee="builder")["task_id"]
    args = dict(task_id=tid, board=controller)
    assert "error" in call("kanban_edit", **args, summary="lost")
    assert "error" in call("kanban_edit", **args, result="too soon")
    assert "error" in call("kanban_assign", **args)
    assert call("kanban_assign", **args, profile=None)["task"]["assignee"] is None
    with connect_closing(board=controller) as conn:
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        assert "error" in call("kanban_assign", **args, profile="other")
        assert kb.get_task(conn, tid).current_run_id == run_id
        kb.complete_task(conn, tid, result="original")
    edited = call("kanban_edit", **args, result="corrected", summary="handoff", metadata={"proof": True})
    assert edited.get("ok"), edited
    assert edited["task"]["result"] == "corrected"
    assert edited["run"]["summary"] == "handoff"
    assert edited["run"]["metadata"] == {"proof": True}


@pytest.mark.parametrize("with_secret", [True, False])
def test_edit_backfill_redacts_persisted_handoffs(controller, monkeypatch, with_secret):
    from dataclasses import asdict
    monkeypatch.setenv("HERMES_REDACT_SECRETS", "false")
    secret = "gh" + "p_" + "Z" * 40
    text = f"handoff {secret}" if with_secret else "plain handoff"
    fields = {"result": f"result: {text}", "summary": f"summary: {text}",
              "metadata": {"nested": [text], "plain": "unchanged"}}
    tid = call("kanban_create", title="backfill", board=controller, assignee="builder")["task_id"]
    with connect_closing(board=controller) as conn:
        kb.claim_task(conn, tid)
        assert kb.complete_task(conn, tid, result="original")
    edited = call("kanban_edit", task_id=tid, board=controller, **fields)
    assert edited.get("ok"), edited
    with connect_closing(board=controller) as conn:
        task = kb.get_task(conn, tid)
        run = kb.latest_run(conn, tid)
        events = kb.list_events(conn, tid)
    for record in (task, run, *events):
        assert secret not in json.dumps(asdict(record))
    assert task.result == edited["task"]["result"]
    assert run.summary == edited["run"]["summary"]
    assert run.metadata == edited["run"]["metadata"]
    assert run.metadata["plain"] == "unchanged"
    summary_event = next(event for event in reversed(events) if event.kind == "edited")
    assert summary_event.payload["summary"] == run.summary
    if not with_secret:
        assert task.result == fields["result"]
        assert run.summary == fields["summary"]
        assert run.metadata == fields["metadata"]


def test_subscription_preserves_owner_cursor_route_and_inheritance(controller):
    from gateway.session_context import set_session_vars, clear_session_vars
    from hermes_cli import kanban_db_notify as notify
    tokens = set_session_vars(platform="discord", chat_id="native", profile="controller", user_id="caller")
    try:
        created = call("kanban_create", title="request", board=controller, idempotency_key="origin")
        assert created["subscribed"]
        tid = created["task_id"]
        assert call("kanban_create", title="request", board=controller,
                    idempotency_key="origin")["task_id"] == tid
        args = dict(board=controller, task_id=tid, platform="discord", chat_id="approved",
                    thread_id="thread")
        first = call("kanban_notify_subscribe", **args, notifier_profile="coordinator",
                     delivery_mode="wake", parent_chat_id="parent", scope_id="scope")["subscription"]
        call("kanban_comment", board=controller, task_id=tid, body="new event")
        second = call("kanban_notify_subscribe", **args, notifier_profile="replacement",
                      guild_id="guild")["subscription"]
        for key in ("notifier_profile", "last_event_id", "delivery_mode", "user_id"):
            assert second[key] == first[key]
        assert second["user_id"] == "caller"
        assert second["delivery_metadata"] == {
            "parent_chat_id": "parent", "scope_id": "scope", "guild_id": "guild"}
        child = call("kanban_create", title="child", board=controller, parents=[tid], assignee="builder")
        with connect_closing(board=controller) as conn:
            inherited = next(s for s in notify.list_notify_subs(conn, child["task_id"])
                             if s["chat_id"] == "approved")
            for key in ("notifier_profile", "delivery_metadata", "delivery_mode", "user_id"):
                assert inherited[key] == second[key]
        assert "error" in call("kanban_notify_subscribe", **args, user_id="spoofed")
        assert "error" in call("kanban_notify_subscribe", **args, delivery_mode="invalid")
    finally:
        clear_session_vars(tokens)


def test_specify_is_scoped_to_explicit_board_even_concurrently(controller, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from types import SimpleNamespace
    kb.create_board("other")
    for board in (controller, "other"):
        with connect_closing(board=board) as conn:
            tid = kb.create_task(conn, title=board, triage=True)
            conn.execute("UPDATE tasks SET id = 't_collision' WHERE id = ?", (tid,))
            conn.commit()
    barrier = Barrier(2)

    def reply(**kw):
        prompt = kw["messages"][-1]["content"]
        title = "requests specified" if "Current title: requests" in prompt else "other specified"
        barrier.wait(timeout=20)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"title": title, "body": "acceptance"})))])

    monkeypatch.setattr("agent.auxiliary_client.call_llm", reply)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda board: call("kanban_specify", board=board,
                                                   task_id="t_collision"), (controller, "other")))
    assert [r["task"]["title"] for r in results] == ["requests specified", "other specified"]
    assert all(r["ok"] for r in results)


def test_archive_closes_running_task_and_releases_dependencies_on_selected_board(controller):
    from hermes_cli.kanban_db_workspace import set_workspace_path
    parent = call("kanban_create", title="parent", board=controller, assignee="builder")["task_id"]
    child = call("kanban_create", title="child", board=controller, parents=[parent],
                 assignee="builder")["task_id"]
    with kb.scoped_current_board(controller), connect_closing(board=controller) as conn:
        workspace = kb.workspaces_root() / parent
        workspace.mkdir(parents=True)
        (workspace / "scratch.txt").write_text("scratch")
        set_workspace_path(conn, parent, workspace)
        assert "error" in call("kanban_promote", board=controller, task_id=child)
        kb.claim_task(conn, parent)
    archived = call("kanban_archive", board=controller, task_id=parent)
    assert archived.get("ok"), archived
    assert archived["run"]["outcome"] == "reclaimed"
    assert workspace.exists(), "active children retain parent handoff artifacts"
    with connect_closing(board=controller) as conn:
        assert kb.get_task(conn, child).status == "ready"
        assert any(e.kind == "archive_worker_termination" for e in kb.list_events(conn, parent))
    assert call("kanban_archive", board=controller, task_id=child)["ok"]
    assert not workspace.exists()


def test_assignment_racing_claim_never_reclaims_the_winner(controller):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    tid = call("kanban_create", board=controller, title="race", assignee="builder")["task_id"]
    start = Barrier(2)

    def claim():
        with connect_closing(board=controller) as conn:
            start.wait(timeout=20)
            return kb.claim_task(conn, tid)

    def assign():
        start.wait(timeout=20)
        return call("kanban_assign", board=controller, task_id=tid, profile="replacement")

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = pool.submit(claim)
        assigned = pool.submit(assign)
        assert claimed.result()
        result = assigned.result()
    with connect_closing(board=controller) as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "running" and task.current_run_id is not None
        assert task.assignee == ("replacement" if result.get("ok") else "builder")
        assert len(kb.list_runs(conn, tid)) == 1


def test_board_diagnostics_are_bounded_and_read_only(controller):
    for index in range(3):
        call("kanban_create", title=f"request {index}", board=controller)
    result = call("kanban_diagnostics", board=controller, limit=2, severity="critical")
    assert result.get("ok"), result
    assert len(result["tasks"]) == 2 and result["truncated"]
    assert all(d["severity"] == "critical" for row in result["tasks"] for d in row["diagnostics"])
    assert "error" in call("kanban_diagnostics", board=controller, limit=201)
    assert "error" in call("kanban_diagnostics", board=controller, severity="none")
