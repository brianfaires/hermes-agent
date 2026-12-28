"""Bounded reconciliation of a realistic portfolio, through the executable CLI handler."""

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import worktree_reconcile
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


def after_board_snapshot(monkeypatch, db, write):
    """Commit on a second connection after the reader has begun selecting task rows."""
    real_connect = sqlite3.connect
    fired = []

    class SnapshotConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if sql.startswith("SELECT * FROM tasks WHERE") and not fired:
                fired.append(True)
                write()
            return cursor

    def connect(path, *args, **kwargs):
        if str(path) == Path(db).as_uri() + "?mode=ro":
            kwargs["factory"] = SnapshotConnection
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return fired


def test_wal_commit_during_report_preserves_consistent_snapshot(inventory, tmp_path, monkeypatch, capsys):
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    record = request_retirement(inventory)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    unrelated = kb.create_task(conn, title="Unrelated history")
    before = report(inventory, tmp_path / "before.json", capsys)
    with contextlib.closing(sqlite3.connect(record.owner.db)) as writer:
        def commit():
            writer.execute("INSERT INTO task_comments(task_id,author,body,created_at) "
                           "VALUES (?,'fixture','Unrelated concurrent comment',1)", (unrelated,))
            writer.commit()

        fired = after_board_snapshot(monkeypatch, record.owner.db, commit)
        during = report(inventory, tmp_path / "during.json", capsys)
    assert fired == [True]
    assert during["errors"] == []
    assert during["boards"] == before["boards"]
    assert during["fingerprint"] == before["fingerprint"]
    assert next(t for t in during["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    assert apply_saved(inventory, tmp_path / "during.json", during) == 0
    saved = json.loads((tmp_path / "during.json").read_text())
    done = next(a for a in saved["actions"] if a["phase"] == "complete")
    assert (Path(done["checkout_custody"]) / "source.txt").read_text() == "source\n"
    assert not checkout.exists()


@pytest.mark.parametrize("when", ["report", "apply"])
@pytest.mark.parametrize("change,reason", [
    ("task", "other-owner:"), ("hold", "card-hold:"),
    # An idle card's words yield to the owner's explicit disposition, but still drift the report.
    ("comment", None), ("event", None),
    ("run", "active-or-unknown-run:"), ("unknown-run", "active-or-unknown-run:"),
    ("timestamp", None), ("schema", None),
])
def test_concurrent_relevant_write_requires_fresh_apply(
    inventory, tmp_path, monkeypatch, capsys, when, change, reason,
):
    repo, _, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    record = request_retirement(inventory)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    unrelated = kb.create_task(conn, title="Initially unrelated task")
    conn.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at) VALUES (?,'done',1,2)", (owner,))
    conn.commit()
    receipt = tmp_path / "before.json"
    before = report(inventory, receipt, capsys)
    writes = {
        "task": ("INSERT INTO tasks(id,title,status,created_at,workspace_path) "
                 "VALUES ('new-owner','New owner','done',1,?)", (str(checkout / "pkg"),)),
        "hold": ("INSERT INTO task_comments(task_id,author,body,created_at) "
                 "VALUES (?,'fixture','hold: checkout owner=ops until=2999-12-31 original evidence',1)", (owner,)),
        "comment": ("INSERT INTO task_comments(task_id,author,body,created_at) "
                    "VALUES (?,'fixture',?,1)", (unrelated, f"Keep {checkout}")),
        "event": ("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'note',?,1)",
                  (unrelated, json.dumps({"preserve": str(checkout)}))),
        "run": ("INSERT INTO task_runs(task_id,status,started_at,summary) VALUES (?,'running',1,?)",
                (unrelated, str(checkout))),
        "unknown-run": ("INSERT INTO task_runs(task_id,status,started_at,ended_at,metadata) "
                        "VALUES (?,'unknown-status',1,2,?)", (unrelated, json.dumps({"path": str(checkout)}))),
        "timestamp": ("UPDATE task_runs SET ended_at=3 WHERE task_id=?", (owner,)),
        "schema": ("CREATE INDEX snapshot_comments ON task_comments(body)", ()),
    }
    with contextlib.closing(sqlite3.connect(record.owner.db)) as writer:
        def commit():
            writer.execute(*writes[change])
            writer.commit()

        fired = after_board_snapshot(monkeypatch, record.owner.db, commit)
        if when == "report":
            receipt = tmp_path / "during.json"
            during = report(inventory, receipt, capsys)
            # Task selection, task rows and later history/schema reads must all be old.
            assert during == before
        assert apply_saved(inventory, receipt, before) == 1
    assert fired == [True]
    actions = json.loads(receipt.read_text())["actions"]
    expected = "report-drift" if when == "report" else "Board discovery or ownership changed since report"
    assert [a["error"] for a in actions] == [expected]
    assert checkout.is_dir()
    assert git(repo, "rev-parse", record.branch) == record.tip
    capsys.readouterr()
    fresh = report(inventory, tmp_path / "fresh.json", capsys)
    assert fresh["fingerprint"] != before["fingerprint"]
    target = next(t for t in fresh["targets"] if t["path"] == str(checkout))
    if reason:
        assert target["action"] == "retain"
        assert any(r.startswith(reason) for r in target["reasons"])
    else:
        assert target["action"] == "trash-checkout", target["reasons"]


@pytest.mark.parametrize("when", ["before-apply", "during-report"])
@pytest.mark.parametrize("change", ["replacement", "missing"])
def test_database_custody_change_retains_checkout(inventory, tmp_path, monkeypatch, capsys, when, change):
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    record = request_retirement(inventory)
    # Rename a real open DB without sidecars, preserving the old inode for the reader.
    assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    db = Path(record.owner.db)
    replacement = tmp_path / "replacement.db"
    with contextlib.closing(sqlite3.connect(replacement)) as copy:
        conn.backup(copy)
    receipt = tmp_path / "before.json"
    before = report(inventory, receipt, capsys)

    def replace_store():
        db.rename(tmp_path / "original.db")
        if change == "replacement":
            replacement.rename(db)

    if when == "during-report":
        fired = after_board_snapshot(monkeypatch, db, replace_store)
        during = report(inventory, tmp_path / "during.json", capsys, expected_exit=1)
        assert fired == [True]
        assert any("board-inventory" in error for error in during["errors"])
        assert during["boards"] == []
        assert all(t["action"] == "retain" for t in during["targets"])
    else:
        replace_store()
    assert apply_saved(inventory, receipt, before) == 1
    assert [a["error"] for a in json.loads(receipt.read_text())["actions"]] == ["report-drift"]
    assert checkout.is_dir()


@pytest.mark.parametrize("change", ["missing-schema", "new-board"])
def test_schema_or_discovery_change_rejects_saved_apply(inventory, tmp_path, monkeypatch, capsys, change):
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    record = request_retirement(inventory)
    receipt = tmp_path / "before.json"
    before = report(inventory, receipt, capsys)
    if change == "missing-schema":
        conn.execute("ALTER TABLE task_runs RENAME COLUMN status TO unknown_status")
    else:
        discovered = Path(record.owner.db).parent / "kanban" / "boards" / "new" / "kanban.db"
        discovered.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(discovered)) as copy:
            conn.backup(copy)
    assert apply_saved(inventory, receipt, before) == 1
    assert [a["error"] for a in json.loads(receipt.read_text())["actions"]] == ["report-drift"]
    assert checkout.is_dir()


def test_large_board_accounts_for_late_prose_and_complete_history(inventory, tmp_path, monkeypatch, capsys):
    repo, trees, checkout, conn, owner = inventory
    escaped = trees / 'feature_%_"é\\\ncheckout'
    git(repo, "worktree", "move", str(checkout), str(escaped))
    inventory = (repo, trees, escaped, conn, owner)
    checkout = escaped
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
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
                 (owner, "hold: checkout owner=ops until=2999-12-31 original evidence, no path named"))
    conn.commit()
    value = report(inventory, tmp_path / "large.json", capsys)
    assert value["errors"] == []
    target = next(t for t in value["targets"] if t["path"] == str(checkout))
    reasons = "\n".join(target["reasons"])
    assert target["action"] == "retain"
    # Finished cards' words never hold; a card with a live or unknown run still does.
    for task in ("late-summary", "late-metadata"):
        assert f"other-owner:{record.owner.db}#{task}" in reasons
    for task in ("late-comment", "late-event"):
        assert f"#{task}" not in reasons
    assert f"card-hold:{record.owner.db}#{owner}:" in reasons
    assert f"active-or-unknown-run:{record.owner.db}#late-summary" in reasons
    assert "checkout-history" not in reasons
    assert report(inventory, tmp_path / "stable.json", capsys)["fingerprint"] == value["fingerprint"]
    conn.execute("UPDATE task_events SET payload='changed unrelated history' WHERE task_id='old-0'")
    conn.commit()
    # Unrelated traffic is not semantic drift; a new reference in that same history is.
    assert report(inventory, tmp_path / "unrelated.json", capsys)["fingerprint"] == value["fingerprint"]
    conn.execute("UPDATE task_events SET payload=? WHERE task_id='old-0'", (f"Preserve {checkout}",))
    conn.commit()
    assert report(inventory, tmp_path / "drift.json", capsys)["fingerprint"] != value["fingerprint"]


def slow_prose_scan(monkeypatch, seconds):
    """The board's prose scan takes ``seconds`` of wall clock (a large board under load)."""
    skew = [0.0]
    clock = worktree_reconcile.time.monotonic
    scan = worktree_reconcile._board_task_ids

    def took_long(*args):
        skew[0] += seconds
        return scan(*args)

    monkeypatch.setattr(worktree_reconcile, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock() + skew[0]}))
    monkeypatch.setattr(worktree_reconcile, "_board_task_ids", took_long)


def test_slow_board_read_within_its_bound_still_reports(inventory, tmp_path, monkeypatch, capsys):
    """Regression: a 5 s board budget failed closed on the 30 MB live board, so nothing retired."""
    _, _, checkout, *_ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    slow_prose_scan(monkeypatch, 6)
    value = report(inventory, tmp_path / "slow.json", capsys)
    assert value["errors"] == []
    assert next(t for t in value["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"


def test_board_read_past_its_bound_fails_closed(inventory, tmp_path, monkeypatch, capsys):
    _, _, checkout, *_ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    slow_prose_scan(monkeypatch, 31)
    value = report(inventory, tmp_path / "stalled.json", capsys, expected_exit=1)
    assert [e for e in value["errors"] if e.startswith("board-inventory")]
    assert next(t for t in value["targets"] if t["path"] == str(checkout))["action"] == "retain"


def test_board_read_bound_grows_with_the_board(inventory, tmp_path, monkeypatch, capsys):
    """The prose scan reads the whole board, so a fixed deadline would fail closed once it grew enough."""
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    unrelated = kb.create_task(conn, title="Unrelated history")
    conn.executemany("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
                     ((unrelated, "x" * 1000000) for _ in range(20)))
    conn.commit()
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    slow_prose_scan(monkeypatch, 40)
    value = report(inventory, tmp_path / "grown-slow.json", capsys)
    assert value["errors"] == []
    assert next(t for t in value["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"


def test_unreadable_prose_value_fails_the_board_closed(inventory, tmp_path, monkeypatch, capsys):
    """A value the prose scan cannot read is never treated as 'mentions nothing'."""
    _, _, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'note',?,1)",
                 (owner, str(checkout).encode()))
    conn.commit()
    value = report(inventory, tmp_path / "blob.json", capsys, expected_exit=1)
    assert [e for e in value["errors"] if e.startswith("board-inventory")]
    assert next(t for t in value["targets"] if t["path"] == str(checkout))["action"] == "retain"


def test_late_owners_and_structural_links_survive_large_task_portfolio(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli.kanban_db_workspace import adopt_checkout, transfer_checkout

    _, _, checkout, conn, former = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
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
    kb.add_comment(conn, former, "fixture", "hold: checkout owner=ops until=2999-12-31 former owner's original evidence")
    conn.execute("INSERT INTO task_runs(task_id,status,started_at) VALUES (?,'running',3)", (owner,))
    value = report(inventory, tmp_path / "owners.json", capsys)
    reasons = "\n".join(next(t for t in value["targets"] if t["path"] == str(checkout))["reasons"])
    for prefix, task in (("active-owner", owner), ("active-former-owner", former),
                         ("other-owner", holder), ("other-owner", structural),
                         ("other-owner", branch), ("other-owner", component)):
        assert f"{prefix}:{record.owner.db}#{task}" in reasons
    assert f"card-hold:{record.owner.db}#{former}:" in reasons
    assert f"active-or-unknown-run:{record.owner.db}#{owner}" in reasons


def test_newly_relevant_history_prevents_applying_large_board_report(inventory, tmp_path, monkeypatch, capsys):
    _, _, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    historical_board(conn)
    receipt = tmp_path / "before-relevant-write.json"
    before = report(inventory, receipt, capsys)
    assert next(t for t in before["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"
    conn.execute("UPDATE task_runs SET summary=? WHERE task_id='old-0'", (f"Preserve {checkout}",))
    conn.commit()
    assert apply_saved(inventory, receipt, before) == 1
    assert json.loads(receipt.read_text())["actions"][-1]["error"] == "report-drift"
    assert checkout.is_dir()


def test_board_history_past_the_entry_bound_still_reports_and_applies(inventory, tmp_path, monkeypatch, capsys):
    """Regression: 10,205 rows, mostly heartbeats and cards of long-gone checkouts, failed every report."""
    from hermes_cli.kanban_db_workspace import adopt_checkout

    repo, trees, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    gone = trees / "gone"
    git(repo, "worktree", "add", "-b", "wt/gone", str(gone))
    finished = kb.create_task(conn, title="Finished long ago")
    adopt_checkout(conn, finished, gone)
    git(repo, "worktree", "remove", "--force", "--force", str(gone))
    git(repo, "branch", "-D", "wt/gone")
    record = request_retirement(inventory)
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO task_events(task_id,kind,created_at) VALUES (?,'heartbeat',1)",
                     ((owner,) for _ in range(12000)))
    conn.executemany("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'heartbeat',?,1)",
                     ((finished, json.dumps({"note": f"Working in {gone}"})) for _ in range(12000)))
    conn.commit()
    receipt = tmp_path / "grown.json"
    value = report(inventory, receipt, capsys)
    assert value["errors"] == []
    target = next(t for t in value["targets"] if t["path"] == str(checkout))
    assert target["action"] == "trash-checkout", target["reasons"]
    # Apply re-reads the board at every gate and must judge the same rows as the report.
    assert apply_saved(inventory, receipt, value) == 0
    assert not checkout.exists()
    assert git(repo, "rev-parse", record.branch) == record.tip
    # The kept branch keeps this record in every later report, but its card's history no longer counts.
    conn.executemany("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'heartbeat',?,1)",
                     ((owner, json.dumps({"note": f"Worked in {checkout}"})) for _ in range(12000)))
    conn.commit()
    capsys.readouterr()
    later = report(inventory, tmp_path / "later.json", capsys)
    assert later["errors"] == []
    gone_target = next(t for t in later["targets"] if t["path"] == str(checkout))
    assert gone_target["action"] == "retain"
    assert "missing-path" in gone_target["reasons"]


def test_one_apply_retires_two_checkouts_against_one_board_identity(inventory, tmp_path, monkeypatch, capsys):
    """The first checkout is gone, branch included, while the second is verified against the report."""
    repo, trees, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    second = trees / "second"
    git(repo, "worktree", "add", "-b", "wt/second", str(second))
    request_retirement(inventory, source="retire")
    request_retirement((repo, trees, second, conn, kb.create_task(conn, title="second")), source="retire")
    receipt = tmp_path / "two.json"
    value = report(inventory, receipt, capsys)
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt, "--apply", "--select", checkout,
               "--select", second, "--fingerprint", value["fingerprint"], "--actor", "fixture-controller") == 0
    phases = [a["phase"] for a in json.loads(receipt.read_text())["actions"]]
    assert phases.count("complete") == 2
    assert not checkout.exists()
    assert not second.exists()


def test_checkout_that_vanishes_mid_report_is_retained(inventory, tmp_path, monkeypatch, capsys):
    """It was present when the board was read, so only a second look can tell that no gate ran on it."""
    _, trees, checkout, *_ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    consumers = worktree_reconcile._process_consumers

    def vanish(paths):
        checkout.rename(trees.parent / "elsewhere")
        return consumers(paths)

    monkeypatch.setattr(worktree_reconcile, "_process_consumers", vanish)
    value = report(inventory, tmp_path / "vanished.json", capsys)
    target = next(t for t in value["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain", target


def test_missing_checkouts_history_does_not_block_applying_another(inventory, tmp_path, monkeypatch, capsys):
    """Apply must leave out the same missing checkout as the report, or its re-read hits the bound."""
    from hermes_cli.kanban_db_workspace import adopt_checkout

    repo, trees, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    gone = trees / "gone"
    git(repo, "worktree", "add", "-b", "wt/kept", str(gone))
    finished = kb.create_task(conn, title="Finished, branch kept")
    adopt_checkout(conn, finished, gone)
    git(repo, "worktree", "remove", "--force", "--force", str(gone))
    conn.executemany("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'heartbeat',?,1)",
                     ((finished, json.dumps({"note": f"Working in {gone}"})) for _ in range(12000)))
    conn.commit()
    request_retirement(inventory)
    receipt = tmp_path / "kept.json"
    value = report(inventory, receipt, capsys)
    assert value["errors"] == []
    assert "missing-path" in next(t for t in value["targets"] if t["path"] == str(gone))["reasons"]
    assert apply_saved(inventory, receipt, value) == 0
    assert not checkout.exists()


def test_heartbeat_note_still_holds_a_checkout(inventory, tmp_path, monkeypatch, capsys):
    """Only events without words are left out of the read; a hold line in a heartbeat note counts."""
    _, _, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    request_retirement(inventory)
    conn.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES (?,'heartbeat',?,1)",
                 (owner, json.dumps({"note": "hold: checkout owner=ops until=2999-12-31 still testing"})))
    conn.commit()
    value = report(inventory, tmp_path / "noted.json", capsys)
    target = next(t for t in value["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(r.startswith("card-hold:") for r in target["reasons"])


@pytest.mark.parametrize("failure", ["entries", "bytes", "sqlite-value", "schema", "inaccessible"])
def test_relevant_board_inventory_still_fails_closed(inventory, tmp_path, monkeypatch, capsys, failure):
    _, _, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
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
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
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
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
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


def test_consumer_budget_counts_stored_records_not_path_job_pairs(inventory, tmp_path, monkeypatch):
    """A growing candidate root must not exhaust the consumer inventory. 400 paths x 50 jobs is 20000
    comparisons, but only 50 stored job records and one session row are read."""
    from tests.fixtures.storage_seed import seed_session

    trees = inventory[1]
    paths = []
    for i in range(400):
        (trees / f"wide-{i}").mkdir()
        paths.append(str(trees / f"wide-{i}"))
    home = Path(os.environ["HERMES_HOME"])
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "wide-session", "cli", cwd=paths[0])
    jobs = [{"id": f"job-{i}", "enabled": True, "workdir": str(tmp_path / "elsewhere" / str(i))} for i in range(49)]
    jobs.append({"id": "bound", "enabled": True, "workdir": str(Path(paths[-1]) / "pkg")})
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    budgets = []
    real_budget = worktree_reconcile._InventoryBudget

    def tracked(*args, **kwargs):
        budgets.append(real_budget(*args, **kwargs))
        return budgets[-1]

    monkeypatch.setattr(worktree_reconcile, "_InventoryBudget", tracked)
    # Raises on exhausted entries or the 5 s deadline (was ~7 s here with per-call Path.is_relative_to).
    hits = worktree_reconcile._stored_consumers(paths, {})
    assert any(r.startswith("session-binding:") for r in hits[paths[0]])
    assert any(r.startswith("job-binding:") for r in hits[paths[-1]])
    assert any(r.startswith("session-job-binding:") for r in hits[paths[-1]])
    assert all(hits[p] == [] for p in paths[1:-1])
    assert budgets[0].entries < 1000
