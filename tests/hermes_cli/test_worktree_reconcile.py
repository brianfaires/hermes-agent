"""Worktree reconciliation through the executable CLI parser and handler."""

import argparse
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from hermes_cli.subcommands.worktree import build_worktree_parser
from hermes_cli.kanban_db_connect import connect
from hermes_cli import kanban_db as kb

pytestmark = pytest.mark.platforms("linux")


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def cli(*argv):
    parser = argparse.ArgumentParser()
    build_worktree_parser(parser.add_subparsers())
    args = parser.parse_args(["worktree", "reconcile", *map(str, argv)])
    return args.func(args)


def request_retirement(inventory, *, source="retain"):
    from hermes_cli.kanban_db_workspace import adopt_checkout, set_checkout_disposition
    _repo, _trees, checkout, conn, task = inventory
    record = adopt_checkout(conn, task, checkout)
    record = set_checkout_disposition(conn, task, expected_revision=record.revision,
                                     physical="trash", source=source, reason="Accepted fixture")
    assert kb.complete_task(conn, task, result="Accepted fixture", fire_lifecycle_hook=False)
    return record


def saved_report(inventory, receipt, capsys):
    repo, trees, *_ = inventory
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == 0
    return json.loads(capsys.readouterr().out)


def apply_saved(inventory, receipt, report):
    repo, trees, checkout, *_ = inventory
    return cli("--repo", repo, "--root", trees, "--receipt", receipt, "--apply",
               "--select", checkout, "--fingerprint", report["fingerprint"], "--actor", "fixture-controller")


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home / "boards"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "source.txt").write_text("source\n")
    git(repo, "add", "source.txt")
    git(repo, "commit", "-m", "fixture")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    trees = tmp_path / "trees"
    trees.mkdir()
    checkout = trees / "feature"
    git(repo, "worktree", "add", "-b", "wt/feature", str(checkout))
    board = home / "boards" / "kanban.db"
    with connect(board) as conn:
        task = kb.create_task(conn, title="feature")
        yield repo, trees, checkout, conn, task


def test_report_includes_external_missing_and_unknown_paths(inventory, tmp_path, capsys):
    repo, trees, _checkout, _conn, _task = inventory
    external = tmp_path / "external\ncheckout"
    git(repo, "worktree", "add", "-b", "wt/external", str(external))
    missing = trees / "missing"
    git(repo, "worktree", "add", "-b", "wt/missing", str(missing))
    subprocess.run(["gio", "trash", str(missing)], check=True, capture_output=True)
    unknown = trees / "unregistered"
    unknown.mkdir()
    receipt = tmp_path / "report.json"
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == 0
    report = json.loads(capsys.readouterr().out)
    targets = {row["path"]: row for row in report["targets"]}
    assert report["version"] == 1
    assert list(targets) == sorted(targets)
    assert targets[str(external)]["registration"]["branch"] == "refs/heads/wt/external"
    assert "missing-path" in targets[str(missing)]["reasons"]
    assert "unregistered-path" in targets[str(unknown)]["reasons"]
    assert all(row["action"] == "retain" for row in targets.values())
    assert json.loads(receipt.read_text())["report"]["fingerprint"] == report["fingerprint"]
    assert cli("--repo", repo, "--root", trees, "--receipt", tmp_path / "again.json") == 0
    assert json.loads(capsys.readouterr().out)["fingerprint"] == report["fingerprint"]


def test_selected_apply_trashes_exact_checkout_and_registration_once(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    from hermes_cli.kanban_db_workspace import adopt_checkout, set_checkout_disposition

    repo, trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    record = adopt_checkout(conn, task, checkout)
    set_checkout_disposition(conn, task, expected_revision=record.revision, physical="trash",
                             source="retain", reason="Accepted; source branch remains")
    assert kb.complete_task(conn, task, result="Accepted fixture", fire_lifecycle_hook=False)
    receipt = tmp_path / "apply.json"
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == 0
    report = json.loads(capsys.readouterr().out)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "trash-checkout"
    argv = ("--repo", repo, "--root", trees, "--receipt", receipt,
            "--apply", "--select", checkout, "--fingerprint", report["fingerprint"],
            "--actor", "fixture-controller")
    assert cli(*argv) == 0
    capsys.readouterr()
    assert not checkout.exists()
    assert str(checkout) not in git(repo, "worktree", "list", "--porcelain", "-z")
    assert git(repo, "rev-parse", "refs/heads/wt/feature") == record.tip
    saved = json.loads(receipt.read_text())
    done = [a for a in saved["actions"] if a["phase"] == "complete"]
    assert len(done) == 1
    assert (Path(done[0]["checkout_custody"]) / "source.txt").read_text() == "source\n"
    assert Path(done[0]["registration_custody"]).is_dir()
    before = receipt.read_bytes()
    assert cli(*argv) == 0
    assert receipt.read_bytes() == before


def test_legacy_event_hold_survives_structured_disposition(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    repo, trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    task = kb.create_task(conn, title="legacy event owner", initial_status="blocked")
    inventory = (repo, trees, checkout, conn, task)
    assert kb.block_task(conn, task, kind="needs_input", reason="Preserve checkout for independent review")
    assert kb.unblock_task(conn, task)
    request_retirement(inventory)
    report = saved_report(inventory, tmp_path / "held.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(r.startswith("legacy-prose-hold:") for r in target["reasons"])


@pytest.mark.parametrize("change,reason", [
    ("ignored", "dirty-staged-untracked-or-ignored"),
    ("hidden", "hidden-index-edits"),
    ("locked", "worktree-locked"),
    ("tip", "tip-drift"),
    ("private-ref", "private-worktree-refs"),
])
def test_strict_preservation_gates(inventory, tmp_path, monkeypatch, capsys, change, reason):
    from hermes_cli import worktree_gc
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    record = request_retirement(inventory)
    changes = {
        "ignored": lambda: ((repo / ".git" / "info" / "exclude").write_text("ignored-evidence\n"),
                            (checkout / "ignored-evidence").write_text("must survive\n")),
        "hidden": lambda: (git(checkout, "update-index", "--assume-unchanged", "source.txt"),
                           (checkout / "source.txt").write_text("hidden evidence\n")),
        "locked": lambda: (git(repo, "worktree", "unlock", str(checkout)),
                           git(repo, "worktree", "lock", str(checkout), "--reason", "fixture holder")),
        "tip": lambda: git(checkout, "commit", "--allow-empty", "-m", "tip changed"),
        "private-ref": lambda: git(checkout, "update-ref", "refs/worktree/evidence", record.tip),
    }
    changes[change]()
    report = saved_report(inventory, tmp_path / "blocked.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert reason in target["reasons"]
    assert target["action"] == "retain"
    assert checkout.is_dir()


def test_apply_rejects_fresh_tip_drift_with_durable_skip(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "drift.json"
    report = saved_report(inventory, receipt, capsys)
    git(checkout, "commit", "--allow-empty", "-m", "after report")
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert json.loads(receipt.read_text())["actions"][-1]["phase"] == "skip"


def test_crash_after_trash_keeps_registration_and_never_replays(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "interrupted.json"
    report = saved_report(inventory, receipt, capsys)
    real_trash = worktree_gc._trash_exact

    def interrupted_trash(path, identity):
        real_trash(path, identity)
        raise OSError("injected failure after Trash custody")

    monkeypatch.setattr(worktree_gc, "_trash_exact", interrupted_trash)
    assert apply_saved(inventory, receipt, report) == 1
    assert not checkout.exists()
    assert str(checkout) in git(repo, "worktree", "list", "--porcelain", "-z")
    before = receipt.read_bytes()
    assert apply_saved(inventory, receipt, report) == 1
    assert receipt.read_bytes() == before
    assert json.loads(before)["actions"][-1]["phase"] == "failure"


def test_source_retirement_requires_exact_tip_on_both_mains(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    repo, _trees, _checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory, source="retire")
    receipt = tmp_path / "retire-source.json"
    report = saved_report(inventory, receipt, capsys)
    assert apply_saved(inventory, receipt, report) == 0
    assert "wt/feature" not in git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert git(repo, "rev-parse", "refs/heads/main") == git(repo, "rev-parse", "refs/remotes/origin/main")


def test_cross_board_terminal_owner_blocks_apply_even_with_pinned_db(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    from hermes_cli.kanban_db_boards import create_board, write_board_metadata
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    create_board("held")
    with connect(board="held") as other:
        other_task = kb.create_task(other, title="another owner", workspace_kind="worktree",
                                    workspace_path=str(checkout), branch_name="wt/feature")
        assert kb.complete_task(other, other_task, result="Accepted", fire_lifecycle_hook=False)
    write_board_metadata("held", archived=True)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(Path(kb.kanban_home()) / "kanban.db"))
    report = saved_report(inventory, tmp_path / "cross-board.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(r.startswith("other-owner:") and other_task in r for r in target["reasons"])


def test_unknown_process_state_is_not_clean_proof(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    _repo, _trees, _checkout, _conn, _task = inventory
    request_retirement(inventory)
    monkeypatch.setattr(worktree_gc, "_process_consumers",
                        lambda paths: {p: ["unknown-process-state:fixture"] for p in paths})
    report = saved_report(inventory, tmp_path / "unknown.json", capsys)
    assert all(row["action"] == "retain" for row in report["targets"])


def test_operator_adoption_and_disposition_cli(inventory, capsys):
    _repo, _trees, checkout, _conn, task = inventory
    board = Path(kb.kanban_home()) / "kanban.db"
    parser = argparse.ArgumentParser()
    build_worktree_parser(parser.add_subparsers())
    args = parser.parse_args(["worktree", "adopt", "--db", str(board), "--task", task,
                              "--path", str(checkout)])
    assert args.func(args) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["owner"] == {"db": str(board), "task_id": task}
    args = parser.parse_args(["worktree", "disposition", "--db", str(board), "--task", task,
                              "--revision", str(record["revision"]), "--physical", "retain",
                              "--source", "retain", "--reason", "Review evidence remains",
                              "--physical-hold", "Review evidence"])
    assert args.func(args) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["physical_hold"] == "Review evidence"
    assert record["physical"] == "retain"


def test_corrupt_custody_store_produces_durable_failure_report(inventory, tmp_path, capsys):
    repo, trees, checkout, _conn, _task = inventory
    request_retirement(inventory)
    (repo / ".git" / "hermes-worktree-lifecycle.json").write_text("{broken")
    receipt = tmp_path / "corrupt.json"
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["errors"]
    assert any(t["path"] == str(checkout) for t in report["targets"])
    assert all(t["action"] == "retain" for t in report["targets"])
    assert json.loads(receipt.read_text())["report"] == report


def test_legacy_hold_requires_exact_explicit_acknowledgment(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    from hermes_cli.kanban_db_workspace import get_checkout, set_checkout_disposition
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    kb.add_comment(conn, task, "fixture", "Preserve checkout until review")
    request_retirement(inventory)
    report = saved_report(inventory, tmp_path / "hold-before.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    hold = next(r for r in target["reasons"] if r.startswith("legacy-prose-hold:"))
    record = get_checkout(conn, task)
    set_checkout_disposition(conn, task, expected_revision=record.revision,
                             physical="trash", source="retain", reason="Review evidence released explicitly",
                             resolve_legacy_hold=hold.rsplit(":", 1)[1])
    report = saved_report(inventory, tmp_path / "hold-released.json", capsys)
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"
    kb.add_comment(conn, task, "fixture", "New hold: preserve for a second review")
    report = saved_report(inventory, tmp_path / "new-hold.json", capsys)
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "retain"


def test_main_tip_drift_invalidates_source_retirement(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory, source="retire")
    receipt = tmp_path / "main-drift.json"
    report = saved_report(inventory, receipt, capsys)
    tip = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "new remote tracking tip")
    git(repo, "update-ref", "refs/remotes/origin/main", tip)
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert json.loads(receipt.read_text())["actions"][-1]["error"] == "report-drift"


def test_recover_restored_custody_requires_exact_identity(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    from hermes_cli.kanban_db_workspace import get_checkout
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    record = request_retirement(inventory)
    receipt = tmp_path / "recover.json"
    report = saved_report(inventory, receipt, capsys)
    assert apply_saved(inventory, receipt, report) == 0
    capsys.readouterr()
    parser = argparse.ArgumentParser()
    build_worktree_parser(parser.add_subparsers())
    args = parser.parse_args(["worktree", "recover", "--db", record.owner.db, "--task", task,
                              "--revision", str(record.revision), "--reason", "Restore accepted evidence"])
    assert args.func(args) == 1
    capsys.readouterr()
    completed = json.loads(receipt.read_text())["actions"][-1]
    Path(completed["checkout_custody"]).rename(checkout)
    Path(completed["registration_custody"]).rename(record.admin)
    assert args.func(args) == 0
    restored = get_checkout(conn, task)
    assert restored.state == "ready"
    assert restored.physical == restored.source == "retain"
    assert restored.revision == record.revision + 1


@pytest.mark.parametrize("consumer", ["session", "install", "launcher"])
def test_stored_consumers_preserve_checkout(inventory, tmp_path, monkeypatch, capsys, consumer):
    from hermes_cli import worktree_gc
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)

    def session():
        with sqlite3.connect(home / "state.db") as db:
            db.execute("CREATE TABLE sessions (id TEXT, cwd TEXT)")
            db.execute("INSERT INTO sessions VALUES (?, ?)", ("fixture", str(checkout)))

    def install():
        root = home / "installs" / "fixture"
        root.mkdir(parents=True)
        (root / ".project-root").write_text(str(checkout))

    def launcher():
        root = tmp_path / "bin"
        root.mkdir()
        path = root / "hermes"
        path.write_text(f"#!/bin/sh\n# source: {checkout}\nexit 1\n")
        path.chmod(0o700)
        monkeypatch.setenv("PATH", str(root) + ":/usr/bin:/bin")

    {"session": session, "install": install, "launcher": launcher}[consumer]()
    report = saved_report(inventory, tmp_path / "consumer.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(consumer in reason for reason in target["reasons"])


def test_shared_terminal_holder_keeps_checkout(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    from hermes_cli.kanban_db_workspace import set_checkout_disposition
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    record = request_retirement(inventory)
    successor = kb.create_task(conn, title="shared feature")
    parser = argparse.ArgumentParser()
    build_worktree_parser(parser.add_subparsers())
    args = parser.parse_args(["worktree", "transfer", "--db", record.owner.db, "--task", task,
                              "--revision", str(record.revision), "--reason", "Shared continuation",
                              "--to-db", record.owner.db, "--successor", successor, "--share"])
    assert args.func(args) == 0
    shared = json.loads(capsys.readouterr().out)
    assert shared["holders"] == [{"db": record.owner.db, "task_id": successor}]
    assert kb.complete_task(conn, successor, result="Accepted", fire_lifecycle_hook=False)
    set_checkout_disposition(conn, task, expected_revision=shared["revision"], physical="trash",
                             source="retain", reason="Owner finished")
    report = saved_report(inventory, tmp_path / "shared.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(r.startswith("other-owner:") and successor in r for r in target["reasons"])


def test_receipt_write_failure_cannot_start_trash(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_gc
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_gc, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "receipt-failure.json"
    report = saved_report(inventory, receipt, capsys)
    write = worktree_gc.atomic_json_write

    def fail_intent(path, value, **kwargs):
        if value.get("actions") and value["actions"][-1]["phase"] == "checkout-intent":
            raise OSError("fixture receipt storage unavailable before effect")
        return write(path, value, **kwargs)

    monkeypatch.setattr(worktree_gc, "atomic_json_write", fail_intent)
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert (checkout / "source.txt").read_text() == "source\n"
    assert json.loads(receipt.read_text())["actions"][-1]["phase"] == "failure"
