"""Bounded reconciliation of a realistic portfolio, through the executable CLI handler."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import worktree_gc
from hermes_cli import kanban_db as kb
from persistence_assembly import open_persistence, profile_scope
from tests.hermes_cli.test_worktree_reconcile import (
    apply_saved, cli, git, inventory as inventory_fixture, request_retirement,
)

pytestmark = pytest.mark.platforms("linux")
inventory = inventory_fixture


def historical_board(conn):
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO tasks(id,title,status,created_at,body) VALUES (?,?,'done',1,?)",
        ((f"old-{i}", "Historical task", "Unrelated accepted work") for i in range(1391)),
    )
    conn.executemany(
        "INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
        ((f"old-{i % 1391}", "Historical review completed") for i in range(7293)),
    )
    conn.executemany(
        "INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'status_changed',?,1)",
        ((f"old-{i % 1391}", '{"status":"done","reason":"accepted"}') for i in range(54031)),
    )
    conn.executemany(
        "INSERT INTO task_runs(task_id,status,started_at,ended_at,summary) VALUES (?,'done',1,2,?)",
        ((f"old-{i % 1391}", "Completed historical attempt") for i in range(2183)),
    )
    conn.commit()


def report(inventory, receipt, capsys, expected_exit=0):
    repo, trees, *_ = inventory
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == expected_exit
    value = json.loads(capsys.readouterr().out)
    assert json.loads(receipt.read_text())["report"] == value
    return value


def test_large_board_accounts_for_late_prose_and_complete_history(inventory, tmp_path, monkeypatch, capsys):
    repo, trees, checkout, conn, owner = inventory
    escaped = trees / 'feature_%_"é\\\ncheckout'
    git(repo, "worktree", "move", str(checkout), str(escaped))
    inventory = (repo, trees, escaped, conn, owner)
    checkout = escaped
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    record = request_retirement(inventory)
    historical_board(conn)
    for task in ("late-comment", "late-event", "late-summary", "late-metadata", "checkout-history"):
        conn.execute("INSERT INTO tasks(id,title,status,created_at) VALUES (?,?,'done',1)", (task, task))
    conn.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
                 ("late-comment", f"Preserve {checkout} for its successor"))
    conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'note',?,1)",
                 ("late-event", json.dumps({"retain": record.branch.removeprefix("refs/heads/")})))
    conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'checkout_adopted',?,1)",
                 ("checkout-history", f"Preserve {checkout}"))
    conn.executemany(
        "INSERT INTO task_runs(task_id,status,started_at,ended_at,summary,metadata) VALUES (?,?,1,2,?,?)",
        [("late-summary", "unknown-state", f"Keep {checkout}", None),
         ("late-metadata", "running", None, json.dumps({"path": str(checkout)}))],
    )
    conn.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
                 (owner, "Keep original evidence even though this comment does not name a path"))
    conn.commit()
    value = report(inventory, tmp_path / "large.json", capsys)
    assert value["errors"] == []
    target = next(t for t in value["targets"] if t["path"] == str(checkout))
    reasons = "\n".join(target["reasons"])
    assert target["action"] == "retain"
    for task in ("late-comment", "late-event", "late-summary", "late-metadata"):
        assert f"other-owner:{record.owner.db}#{task}" in reasons
    assert f"legacy-prose-hold:{record.owner.db}#{owner}:" in reasons
    assert f"active-or-unknown-run:{record.owner.db}#late-summary" in reasons
    assert "checkout-history" not in reasons
    assert report(inventory, tmp_path / "stable.json", capsys)["fingerprint"] == value["fingerprint"]
    conn.execute("UPDATE task_events SET payload='changed unrelated history' WHERE task_id='old-0'")
    conn.commit()
    assert report(inventory, tmp_path / "drift.json", capsys)["fingerprint"] != value["fingerprint"]


def test_late_owners_and_structural_links_survive_large_task_portfolio(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli.kanban_db_workspace import adopt_checkout, transfer_checkout

    _, _, checkout, conn, former = inventory
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO tasks(id,title,status,created_at) VALUES (?,?,'done',1)",
                     ((f"a-{i:05}", "Unrelated historical task") for i in range(11000)))
    conn.executemany("INSERT INTO task_runs(task_id,status,started_at,ended_at) VALUES (?,'done',1,2)",
                     ((f"a-{i:05}",) for i in range(11000)))
    conn.commit()
    owner = kb.create_task(conn, title="Successor")
    holder = kb.create_task(conn, title="Independent holder")
    record = adopt_checkout(conn, former, checkout)
    record = transfer_checkout(conn, former, conn, owner, expected_revision=record.revision, reason="Succession")
    record = transfer_checkout(conn, owner, conn, holder, expected_revision=record.revision, reason="Shared", share=True)
    structural = kb.create_task(conn, title="Nested workspace", workspace_path=str(checkout / "pkg"))
    branch = kb.create_task(conn, title="Branch owner", workspace_kind="worktree", branch_name="wt/feature")
    component = "feature"
    conn.execute("INSERT INTO tasks(id,title,status,created_at) VALUES (?,'Path component','done',1)", (component,))
    kb.add_comment(conn, former, "fixture", "Preserve former owner's original evidence")
    conn.execute("INSERT INTO task_runs(task_id,status,started_at) VALUES (?,'running',3)", (owner,))
    value = report(inventory, tmp_path / "owners.json", capsys)
    reasons = "\n".join(next(t for t in value["targets"] if t["path"] == str(checkout))["reasons"])
    for prefix, task in (("active-owner", owner), ("active-former-owner", former),
                         ("other-owner", holder), ("other-owner", structural),
                         ("other-owner", branch), ("other-owner", component)):
        assert f"{prefix}:{record.owner.db}#{task}" in reasons
    assert f"legacy-prose-hold:{record.owner.db}#{former}:" in reasons
    assert f"active-or-unknown-run:{record.owner.db}#{owner}" in reasons


def test_unrelated_history_drift_prevents_applying_large_board_report(inventory, tmp_path, monkeypatch, capsys):
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    historical_board(conn)
    receipt = tmp_path / "before-unrelated-write.json"
    before = report(inventory, receipt, capsys)
    assert next(t for t in before["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"
    conn.execute("UPDATE task_runs SET summary='unrelated revised result' WHERE task_id='old-0'")
    assert apply_saved(inventory, receipt, before) == 1
    assert json.loads(receipt.read_text())["actions"][-1]["error"] == "report-drift"
    assert checkout.is_dir()


@pytest.mark.parametrize("failure", ["entries", "bytes", "sqlite-value", "schema", "inaccessible"])
def test_relevant_board_inventory_still_fails_closed(inventory, tmp_path, monkeypatch, capsys, failure):
    _, _, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    if failure in {"entries", "bytes", "sqlite-value"}:
        count, size = {"entries": (10001, 20), "bytes": (20, 900000), "sqlite-value": (1, 1048577)}[failure]
        conn.execute("BEGIN")
        conn.executemany("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
                         ((owner, "Preserve " + "x" * size) for _ in range(count)))
        conn.commit()
    elif failure == "schema":
        conn.execute("ALTER TABLE task_runs RENAME COLUMN status TO unknown_status")
    else:
        real_connect = sqlite3.connect

        def inaccessible(path, *args, **kwargs):
            if "?mode=ro" in str(path):
                raise sqlite3.OperationalError("injected inaccessible fixture store")
            return real_connect(path, *args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", inaccessible)
    value = report(inventory, tmp_path / "bounded.json", capsys, expected_exit=1)
    expected = {"entries": "Inventory budget exhausted", "bytes": "Inventory budget exhausted",
                "sqlite-value": "string or blob too big", "schema": "Unknown board schema",
                "inaccessible": "injected inaccessible fixture store"}[failure]
    assert any("board-inventory" in error and expected in error for error in value["errors"])
    assert all(t["action"] == "retain" for t in value["targets"])
    assert checkout.is_dir()


def session_portfolio(home, unrelated):
    with open_persistence(profile_scope(home=home), eager=True):
        pass
    with sqlite3.connect(home / "state.db") as conn:
        conn.executemany(
            "INSERT INTO sessions(id,source,started_at,ended_at,end_reason,cwd,message_count) "
            "VALUES (?,'cli',1,?,?,?,1)",
            ((f"history-{i}", None if i % 2 else 2, None if i % 2 else "user_exit",
              str(unrelated / f"project-{i}")) for i in range(9000)),
        )
        conn.executemany(
            "INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,'user',?,1)",
            ((f"history-{i}", "Unrelated historical transcript " * 40) for i in range(9000)),
        )


def session_cases(home, paths):
    from persistence.authority.subagents import SubagentState, SubagentWrite
    from tests.fixtures.storage_seed import seed_admission, seed_messages, seed_session

    with open_persistence(profile_scope(home=home)) as store:
        for i, path in enumerate(paths[:15]):
            cwd = str(path / "pkg")
            seed_session(store, f"case-{i}", "cli", cwd=cwd.replace("/", "\\") if i == 3 else cwd, chat_id=f"chat-{i}",
                         end_reason=None if i in {1, 4} else "user_exit",
                         pinned=i in {3, 5}, archived=i == 3)
        seed_messages(store, "case-3", {"role": "user", "content": "Retained pinned history"})
        seed_messages(store, "case-4", {"role": "user", "content": "Compression ancestor"})
        store.sessions.end("case-4", "compression")
        seed_admission(store, "case-10", "pending")
        seed_admission(store, "case-11", "finished", status="terminal", outcome="completed")
        for i, state, pinned, expires, document in (
            (15, "resumable", True, 1, {"pin_paths": [str(paths[15])]}),
            (16, "superseded", True, None, {"pin_paths": [str(paths[16])]}),
            (17, "running", True, None, {"cwd": str(paths[17])}),
            (18, "running", False, None, {"cwd": str(paths[18])}),
            (19, "claimed", True, None, {"worktree": {"path": str(paths[19])}}),
            (20, "resumable", True, None, {"cwd": str(paths[20])}),
        ):
            store.coordination.put_subagent(subagent_id=f"delegate-{i}", expected=None, write=SubagentWrite(
                state=SubagentState(state), pinned=pinned, stop_cause=None, owner_pid=None,
                owner_started_at=None, document=document, expires_at=expires))
    with sqlite3.connect(home / "state.db") as conn:
        conn.executemany("INSERT INTO state_meta(key,value) VALUES (?,?)", [
            ("loop:case-6", '{"status":"active"}'),
            ("heartbeat:case-7", '{"status":"stopped"}'),
            ("goal:case-8", '{broken'),
            ("goal:case-9", '{}'),
        ])
    jobs = [{"id": "workdir", "enabled": True, "workdir": str(paths[12] / "pkg")},
            {"id": "chat", "enabled": True, "origin": {"platform": "local", "chat_id": "chat-13"}},
            {"id": "paused", "enabled": False, "origin": {"platform": "local", "chat_id": "chat-14"}}]
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    return jobs


def test_session_portfolio_with_82_paths_uses_native_consumer_results(inventory, tmp_path, monkeypatch, capsys):
    from persistence.sqlite.housekeeping.maintenance import read_retained_tree, read_served_tree

    repo, trees, checkout, _, _ = inventory
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    paths = [repo, checkout]
    for i in range(80):
        path = trees / f"candidate-{i}"
        if i == 79:
            path.symlink_to(paths[3], target_is_directory=True)
        else:
            path.mkdir()
        paths.append(path)
    home = Path(os.environ["HERMES_HOME"])
    session_portfolio(home, tmp_path / "unrelated")
    jobs = session_cases(home, paths)
    reads = set()
    real_connect = sqlite3.connect

    def metadata_only(path, *args, **kwargs):
        conn = real_connect(path, *args, **kwargs)
        if "state.db?mode=ro" in str(path):
            def authorize(action, table, column, *_):
                if action == sqlite3.SQLITE_READ:
                    reads.add((table, column))
                    if table == "messages" or column in {"system_prompt", "model_config", "origin_json"}:
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(sqlite3, "connect", metadata_only)
    value = report(inventory, tmp_path / "sessions.json", capsys)
    assert value["errors"] == []
    assert {"sessions", "state_meta", "session_admissions", "resumable_subagents"} <= {t for t, _ in reads}
    with sqlite3.connect(home / "state.db") as conn:
        for path in paths:
            facts = read_served_tree(conn, str(path))
            expected = read_retained_tree(conn, str(path)) or facts.served
            target = next(t for t in value["targets"] if t["path"] == str(path))
            assert any(r.startswith("session-binding:") for r in target["reasons"]) == expected
            expected_job = any(job.get("enabled") and job.get("origin", {}).get("chat_id") in facts.chat_ids
                               for job in jobs) or path == paths[12]
            assert any(r.startswith("session-job-binding:") for r in target["reasons"]) == expected_job
            assert any(r.startswith("delegate-binding:") for r in target["reasons"]) == (path in {paths[16], paths[17], paths[19]})


@pytest.mark.parametrize("failure", ["entries", "bytes", "schema"])
def test_relevant_session_inventory_still_fails_closed(inventory, tmp_path, monkeypatch, capsys, failure):
    checkout = inventory[2]
    monkeypatch.setattr(worktree_gc.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    home = Path(os.environ["HERMES_HOME"])
    with open_persistence(profile_scope(home=home), eager=True):
        pass
    with sqlite3.connect(home / "state.db") as conn:
        count, size = (10001, 10) if failure == "entries" else (100, 200000)
        conn.executemany("INSERT INTO sessions(id,source,started_at,cwd,chat_id) VALUES (?,'cli',1,?,?)",
                         ((f"bound-{i}", str(checkout), "c" * size) for i in range(count)))
        if failure == "schema":
            conn.execute("ALTER TABLE sessions RENAME COLUMN ended_at TO unknown_end")
    value = report(inventory, tmp_path / "sessions-bounded.json", capsys, expected_exit=1)
    expected = "no such column" if failure == "schema" else "Inventory budget exhausted"
    assert any("consumer-inventory" in error and expected in error for error in value["errors"])
    assert all(t["action"] == "retain" for t in value["targets"])
