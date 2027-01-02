"""Worktree reconciliation through the executable CLI parser and handler."""

import argparse
import json
import os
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
    import psutil
    from hermes_cli import worktree_reconcile
    # The reconciler reads every `hermes` launcher on PATH and every host process; a live install
    # on the machine running the suite is neither this fixture's state nor readable under the
    # real-home guard. Processes this test spawns are still scanned.
    monkeypatch.setenv("PATH", os.pathsep.join(
        entry for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and not (Path(entry) / "hermes").exists()))
    own = psutil.Process()
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter([own, *own.children(recursive=True)]))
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
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import adopt_checkout, set_checkout_disposition

    repo, trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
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
    from hermes_cli import worktree_reconcile
    repo, trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    task = kb.create_task(conn, title="legacy event owner", initial_status="blocked")
    inventory = (repo, trees, checkout, conn, task)
    assert kb.block_task(conn, task, kind="needs_input", reason="hold: checkout owner=ops until=2999-12-31 independent review")
    assert kb.unblock_task(conn, task)
    request_retirement(inventory)
    report = saved_report(inventory, tmp_path / "held.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert any(r.startswith("card-hold:") for r in target["reasons"])


@pytest.mark.parametrize("change,reason", [
    ("ignored", "dirty-staged-untracked-or-ignored"),
    ("hidden", "hidden-index-edits"),
    ("locked", "worktree-locked"),
    ("tip", "tip-drift"),
    ("private-ref", "private-worktree-refs"),
])
def test_strict_preservation_gates(inventory, tmp_path, monkeypatch, capsys, change, reason):
    from hermes_cli import worktree_reconcile
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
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
    from hermes_cli import worktree_reconcile
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "drift.json"
    report = saved_report(inventory, receipt, capsys)
    git(checkout, "commit", "--allow-empty", "-m", "after report")
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert json.loads(receipt.read_text())["actions"][-1]["phase"] == "skip"


def test_crash_after_trash_keeps_registration_and_never_replays(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "interrupted.json"
    report = saved_report(inventory, receipt, capsys)
    real_trash = worktree_reconcile._trash_exact

    def interrupted_trash(path, identity, **kwargs):
        real_trash(path, identity, **kwargs)
        raise OSError("injected failure after Trash custody")

    monkeypatch.setattr(worktree_reconcile, "_trash_exact", interrupted_trash)
    assert apply_saved(inventory, receipt, report) == 1
    assert not checkout.exists()
    assert str(checkout) in git(repo, "worktree", "list", "--porcelain", "-z")
    before = receipt.read_bytes()
    assert apply_saved(inventory, receipt, report) == 1
    assert receipt.read_bytes() == before
    assert json.loads(before)["actions"][-1]["phase"] == "failure"


def test_source_retirement_requires_exact_tip_on_both_mains(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    repo, _trees, _checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory, source="retire")
    receipt = tmp_path / "retire-source.json"
    report = saved_report(inventory, receipt, capsys)
    assert apply_saved(inventory, receipt, report) == 0
    assert "wt/feature" not in git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert git(repo, "rev-parse", "refs/heads/main") == git(repo, "rev-parse", "refs/remotes/origin/main")


def test_cross_board_terminal_owner_blocks_apply_even_with_pinned_db(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_boards import create_board, write_board_metadata
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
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
    from hermes_cli import worktree_reconcile
    _repo, _trees, _checkout, _conn, _task = inventory
    request_retirement(inventory)
    monkeypatch.setattr(worktree_reconcile, "_process_consumers",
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
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import get_checkout, set_checkout_disposition
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    kb.add_comment(conn, task, "fixture", "hold: checkout owner=ops until=2999-12-31 review")
    request_retirement(inventory)
    report = saved_report(inventory, tmp_path / "hold-before.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    hold = next(r for r in target["reasons"] if r.startswith("card-hold:"))
    record = get_checkout(conn, task)
    set_checkout_disposition(conn, task, expected_revision=record.revision,
                             physical="trash", source="retain", reason="Review evidence released explicitly",
                             resolve_legacy_hold=hold.rsplit(":", 1)[1])
    report = saved_report(inventory, tmp_path / "hold-released.json", capsys)
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"
    kb.add_comment(conn, task, "fixture", "hold: checkout owner=ops until=2999-12-31 second review")
    report = saved_report(inventory, tmp_path / "new-hold.json", capsys)
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "retain"


def test_main_tip_drift_invalidates_source_retirement(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory, source="retire")
    receipt = tmp_path / "main-drift.json"
    report = saved_report(inventory, receipt, capsys)
    tip = git(repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "new remote tracking tip")
    git(repo, "update-ref", "refs/remotes/origin/main", tip)
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert json.loads(receipt.read_text())["actions"][-1]["error"] == "report-drift"


def test_recover_restored_custody_requires_exact_identity(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import get_checkout
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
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
    from hermes_cli import worktree_reconcile
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)

    def session():
        from persistence_assembly import open_persistence, profile_scope
        from tests.fixtures.storage_seed import seed_session
        with open_persistence(profile_scope(home=home)) as store:
            seed_session(store, "fixture", "cli", cwd=str(checkout))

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


def own_install(checkout):
    """The state dir PM builds for *checkout*, with the metadata a real one carries."""
    from pm.environments import install_key
    install = Path(os.environ["HERMES_HOME"]) / "installs" / install_key(checkout)
    venv = install / "environments" / "generation" / "venv"
    (venv / "bin").mkdir(parents=True)
    (install / "inputs").mkdir()
    (install / "inputs" / ".project-root").write_text(str(checkout))
    (install / "facts.json").write_text(json.dumps({"packages": {"venv": {"environment": str(venv)}}}))
    return install


def test_own_install_does_not_block_retirement(inventory, tmp_path, capsys):
    checkout = inventory[2]
    request_retirement(inventory)
    install = own_install(checkout)
    receipt = tmp_path / "own-install.json"
    report = saved_report(inventory, receipt, capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert (target["action"], target["reasons"]) == ("trash-checkout", [])
    assert apply_saved(inventory, receipt, report) == 0
    assert not checkout.exists()
    assert (install / "facts.json").is_file()


@pytest.mark.parametrize("user", ["process", "process-environment", "install", "checkout-venv",
                                  "checkout-launcher", "launcher", "session", "foreign-record"])
def test_outside_user_of_own_install_blocks_retirement(inventory, tmp_path, monkeypatch, capsys, request, user):
    repo, trees, checkout, _conn, _task = inventory
    request_retirement(inventory)
    install = own_install(checkout)
    venv = install / "environments" / "generation" / "venv"
    other = trees / "other"
    git(repo, "worktree", "add", "-b", "wt/other", str(other))

    def running(**kwargs):
        child = subprocess.Popen(["sleep", "60"], **kwargs)
        request.addfinalizer(child.wait)
        request.addfinalizer(child.kill)

    def launcher(directory):
        directory.mkdir(parents=True)
        (directory / "hermes").write_text(f"#!/bin/sh\nexec {venv}/bin/python\n")
        (directory / "hermes").chmod(0o700)

    def session():
        from persistence_assembly import open_persistence, profile_scope
        from tests.fixtures.storage_seed import seed_session
        with open_persistence(profile_scope(home=Path(os.environ["HERMES_HOME"]))) as store:
            seed_session(store, "fixture", "cli", cwd=str(venv))

    def path_launcher():
        launcher(tmp_path / "bin")
        monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])

    {
        "process": lambda: running(cwd=venv),
        "process-environment": lambda: running(cwd=tmp_path, env={**os.environ, "VIRTUAL_ENV": str(venv)}),
        "install": lambda: (own_install(other) / "facts.json").write_text(json.dumps({"environment": str(venv)})),
        "checkout-venv": lambda: (other / ".venv").symlink_to(venv),
        "checkout-launcher": lambda: launcher(other / ".hermes" / "bin"),
        "launcher": path_launcher,
        "session": session,
        # PM's record says the state now serves another checkout.
        "foreign-record": lambda: (install / "inputs" / ".project-root").write_text(f"{checkout}/nested"),
    }[user]()
    report = saved_report(inventory, tmp_path / "outside.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == "retain"
    assert target["reasons"] and report["errors"] == []


def test_shared_terminal_holder_keeps_checkout(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import set_checkout_disposition
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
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
    from hermes_cli import worktree_reconcile
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "receipt-failure.json"
    report = saved_report(inventory, receipt, capsys)
    write = worktree_reconcile.atomic_json_write

    def fail_intent(path, value, **kwargs):
        if value.get("actions") and value["actions"][-1]["phase"] == "checkout-intent":
            raise OSError("fixture receipt storage unavailable before effect")
        return write(path, value, **kwargs)

    monkeypatch.setattr(worktree_reconcile, "atomic_json_write", fail_intent)
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()
    assert (checkout / "source.txt").read_text() == "source\n"
    assert json.loads(receipt.read_text())["actions"][-1]["phase"] == "failure"


@pytest.mark.parametrize("replacement", ["directory", "symlink"])
def test_source_swap_at_trash_cannot_trash_replacement(inventory, tmp_path, monkeypatch, capsys, replacement):
    from hermes_cli import worktree_reconcile
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "swap.json"
    report = saved_report(inventory, receipt, capsys)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("outside replacement")
    run = subprocess.run
    swapped = False

    def swap_at_trash(args, **kwargs):
        nonlocal swapped
        if "trash" in args and not swapped:
            swapped = True
            if checkout.exists():
                checkout.rename(tmp_path / "retained-original")
            if replacement == "symlink":
                checkout.symlink_to(outside, target_is_directory=True)
            else:
                checkout.mkdir()
                (checkout / "sentinel").write_text("replacement")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", swap_at_trash)
    apply_saved(inventory, receipt, report)
    assert swapped
    assert (outside / "sentinel").read_text() == "outside replacement"
    assert checkout.is_symlink() if replacement == "symlink" else (checkout / "sentinel").read_text() == "replacement"
    actions = json.loads(receipt.read_text())["actions"]
    original = tmp_path / "retained-original"
    if not original.exists():
        original = Path(next(a["checkout_custody"] for a in actions if a["phase"] == "checkout-trashed"))
    assert (original / "source.txt").read_text() == "source\n"


@pytest.mark.parametrize("consumer", ["history", "resumable", "active", "pending", "delegate"])
def test_native_completed_claim_uses_structured_consumers(inventory, tmp_path, monkeypatch, capsys, consumer):
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import adopt_checkout, get_checkout, set_checkout_disposition
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session, seed_messages
    _repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    claimed = kb.claim_task(conn, task)
    adopt_checkout(conn, task, checkout, expected_run_id=claimed.current_run_id)
    assert kb.complete_task(conn, task, result="Accepted", fire_lifecycle_hook=False)
    assert kb.get_task(conn, task).current_run_id is None
    set_checkout_disposition(conn, task, expected_revision=get_checkout(conn, task).revision,
                             physical="trash", source="retain", reason="Accepted")
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "history", "cli", cwd=str(tmp_path / "unrelated"), end_reason="user_exit")
        seed_messages(store, "history", {"role": "user", "content": f"Historical review of {checkout}"})
        if consumer in {"resumable", "active", "pending"}:
            seed_session(store, "bound", "cli", cwd=str(checkout / "pkg"),
                         end_reason=None if consumer == "active" else "user_exit")
            if consumer == "resumable":
                seed_messages(store, "bound", {"role": "user", "content": "Continue work"})
            elif consumer == "pending":
                epoch = store.runtime.begin_epoch(instance_id="fixture")
                store.admissions.admit(epoch=epoch, principal_id="human", session_id="bound",
                                       request_id="fixture", payload={"input": "continue"})
        elif consumer == "delegate":
            from persistence.authority.subagents import SubagentState, SubagentWrite
            store.coordination.put_subagent(subagent_id="child", expected=None, write=SubagentWrite(
                state=SubagentState.RESUMABLE, pinned=True, stop_cause=None, owner_pid=None,
                owner_started_at=None, document={"pin_paths": [str(checkout)]}, expires_at=None))
    report = saved_report(inventory, tmp_path / f"{consumer}.json", capsys)
    target = next(t for t in report["targets"] if t["path"] == str(checkout))
    assert target["action"] == ("trash-checkout" if consumer == "history" else "retain"), target
    if consumer != "history":
        assert any("session" in r or "delegate" in r for r in target["reasons"])


@pytest.mark.parametrize("change", ["directory", "symlink", "dirty", "parent", "unsupported"])
def test_acquisition_revalidates_and_retains_recovery_custody(inventory, tmp_path, monkeypatch, capsys, change):
    from hermes_cli import worktree_reconcile
    _repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "acquire.json"
    report = saved_report(inventory, receipt, capsys)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("outside")
    write = worktree_reconcile.atomic_json_write
    changed = False

    def race(path, value, **kwargs):
        nonlocal changed
        result = write(path, value, **kwargs)
        actions = value.get("actions", [])
        if actions and actions[-1]["phase"] == "acquisition-intent" and not changed:
            changed = True
            if change in {"directory", "symlink"}:
                checkout.rename(tmp_path / "original")
                if change == "symlink":
                    checkout.symlink_to(outside, target_is_directory=True)
                else:
                    checkout.mkdir()
                    (checkout / "sentinel").write_text("replacement")
            elif change == "dirty":
                (checkout / "late-evidence").write_text("retain this work")
            elif change == "parent":
                checkout.parent.rename(tmp_path / "original-parent")
                checkout.parent.symlink_to(outside, target_is_directory=True)
            else:
                def unavailable(*args):
                    raise OSError("Safe primitive unavailable in fixture")
                monkeypatch.setattr(worktree_reconcile, "_rename_noreplace", unavailable)
        return result

    monkeypatch.setattr(worktree_reconcile, "atomic_json_write", race)
    assert apply_saved(inventory, receipt, report) == 1
    assert changed
    assert (outside / "sentinel").read_text() == "outside"
    actions = json.loads(receipt.read_text())["actions"]
    assert not any(a["phase"] == "checkout-trashed" for a in actions)
    intent = next(a for a in actions if a["phase"] == "acquisition-intent")
    assert intent["original"] == str(checkout)
    assert Path(intent["staging"]).is_absolute()
    if change in {"directory", "symlink"}:
        assert (tmp_path / "original" / "source.txt").read_text() == "source\n"
        assert any(a["phase"] == "acquisition-restored" for a in actions)
        assert checkout.is_symlink() if change == "symlink" else (checkout / "sentinel").read_text() == "replacement"
    elif change == "dirty":
        assert (checkout / "late-evidence").read_text() == "retain this work"
    elif change == "parent":
        assert (tmp_path / "original-parent" / "feature" / "source.txt").read_text() == "source\n"
    else:
        assert (checkout / "source.txt").read_text() == "source\n"


@pytest.mark.parametrize("change,when,stops", [
    ("liveness", "before-apply", False), ("liveness", "mid-apply", False),
    # Both gates compare one identity; test_worktree_reconciliation.py drifts the later one with other changes.
    ("status", "before-apply", True), ("assignee", "before-apply", True), ("checkout", "before-apply", True),
    ("claim-owner", "before-apply", True), ("hold", "mid-apply", True),
])
def test_a_running_cards_liveness_alone_never_stops_an_apply(
    inventory, tmp_path, monkeypatch, capsys, change, when, stops,
):
    """Its worker renews the heartbeat and claim expiry every minute; any other change is a real one."""
    from hermes_cli import worktree_reconcile
    from hermes_cli.kanban_db_workspace import adopt_checkout

    repo, trees, checkout, conn, _ = inventory
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter(()))
    busy = trees / "busy"
    git(repo, "worktree", "add", "-b", "wt/busy", str(busy))
    running = kb.create_task(conn, title="Still working", assignee="builder")
    claimed = kb.claim_task(conn, running, claimer="builder:1")
    adopt_checkout(conn, running, busy, expected_run_id=claimed.current_run_id)
    request_retirement(inventory)
    receipt = tmp_path / "busy.json"
    report = saved_report(inventory, receipt, capsys)
    writes = {
        "liveness": [(f"UPDATE {table} SET last_heartbeat_at=COALESCE(last_heartbeat_at,0)+60, "
                      f"claim_expires=claim_expires+60 WHERE {key}=?", (running,))
                     for table, key in (("tasks", "id"), ("task_runs", "task_id"))],
        "status": [("UPDATE tasks SET status='blocked' WHERE id=?", (running,))],
        "assignee": [("UPDATE tasks SET assignee='other' WHERE id=?", (running,))],
        "checkout": [("UPDATE tasks SET workspace_path=? WHERE id=?", (str(checkout), running))],
        "claim-owner": [("UPDATE tasks SET claim_lock='other:2' WHERE id=?", (running,))],
        "hold": [("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,'fixture',?,1)",
                  (running, "hold: checkout owner=ops until=2999-12-31 evidence"))],
    }
    written = []

    def commit():
        written.extend(conn.execute(*statement).rowcount for statement in writes[change])
        conn.commit()

    if when == "before-apply":
        commit()
    else:
        write = worktree_reconcile.atomic_json_write

        def write_then_change(path, journal, **kwargs):
            write(path, journal, **kwargs)
            if not written and journal["actions"][-1]["phase"] == "checkout-intent":
                commit()

        monkeypatch.setattr(worktree_reconcile, "atomic_json_write", write_then_change)
    assert apply_saved(inventory, receipt, report) == int(stops)
    assert written and all(count == 1 for count in written)
    last = json.loads(receipt.read_text())["actions"][-1]
    if stops:
        assert last["error"] == ("report-drift" if when == "before-apply"
                                 else "Board discovery or ownership changed since report")
    else:
        assert last["phase"] == "complete"
    assert checkout.exists() is stops
    assert busy.is_dir()


def test_metadata_budget_exhaustion_retains_with_error(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    root = Path(os.environ["HERMES_HOME"]) / "installs" / "fixture"
    root.mkdir(parents=True)
    (root / "facts.json").write_bytes(b" " * (1024 * 1024 + 1))
    repo, trees, checkout, *_ = inventory
    receipt = tmp_path / "budget.json"
    assert cli("--repo", repo, "--root", trees, "--receipt", receipt) == 1
    report = json.loads(capsys.readouterr().out)
    assert any("budget" in error for error in report["errors"])
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "retain"


def test_install_dependency_payloads_are_not_walked(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    root = Path(os.environ["HERMES_HOME"]) / "installs" / "fixture"
    payload = root / "node_modules"
    payload.mkdir(parents=True)
    (root / "facts.json").write_text("{}")
    scandir = os.scandir

    def refuse_payload(path):
        if Path(path) == payload:
            raise PermissionError("Dependency payload must not be traversed")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse_payload)
    report = saved_report(inventory, tmp_path / "metadata-only.json", capsys)
    checkout = inventory[2]
    assert next(t for t in report["targets"] if t["path"] == str(checkout))["action"] == "trash-checkout"


def test_apply_does_not_require_opening_filesystem_root(inventory, tmp_path, monkeypatch, capsys):
    from hermes_cli import worktree_reconcile
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    receipt = tmp_path / "root-access.json"
    report = saved_report(inventory, receipt, capsys)
    real_open = os.open

    def restricted_open(path, *args, **kwargs):
        if path == "/":
            raise PermissionError("Filesystem root directory cannot be opened")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", restricted_open)
    assert apply_saved(inventory, receipt, report) == 0
    assert not inventory[2].exists()
    journal = json.loads(receipt.read_text())
    assert journal["actions"][-1]["phase"] == "complete"


# Written by the old fork's (d1e3373d5dd) own save_checkout_records and _fingerprint. Ops' nightly
# backstop parses the ledger, the receipt and its fingerprint, so neither may drift.
_FORK_LEDGER = (
    '{\n  "version": 1,\n  "checkouts": {\n    "/trees/feature": {\n      "common": "{common}",\n'
    '      "path": "/trees/feature",\n      "admin": "{common}/worktrees/feature",\n'
    '      "branch": "refs/heads/wt/feature",\n      "tip": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",\n'
    '      "owner": {\n        "db": "/owners/owner.db",\n        "task_id": "card-1"\n      },\n'
    '      "feature": "/owners/owner.db#card-1",\n      "path_identity": [\n        64769,\n        11\n      ],\n'
    '      "admin_identity": [\n        64769,\n        12\n      ],\n'
    '      "common_identity": [\n        64769,\n        13\n      ],\n      "managed_lock": "",\n'
    '      "holders": [\n        {\n          "db": "/owners/owner.db",\n          "task_id": "card-2"\n        }\n'
    '      ],\n      "former_owners": [],\n      "legacy_releases": [],\n      "source_hold": "",\n'
    '      "physical_hold": "",\n      "physical": "trash",\n      "source": "retire",\n'
    '      "reason": "Accepted fixture",\n      "revision": 3,\n      "version": 1,\n      "state": "ready"\n'
    '    }\n  }\n}'
)
_FORK_REPORT = {
    "version": 1, "scope": {"repo": "/repo", "roots": ["/trees"], "board_roots": [], "board_dbs": []},
    "common": "/repo/.git", "boards": [{"db": "/owners/owner.db", "identity": "0" * 64}],
    "targets": [{"path": "/trees/feature", "registration": {"branch": "refs/heads/wt/feature"},
                 "checkout": None, "source_proof": {}, "reasons": ["legacy-ownership-requires-adoption"],
                 "action": "retain", "errors": []}],
    "errors": [],
}
_FORK_REPORT_FINGERPRINT = "2b307090b938d3a6a1a072ad26e1378b47fff8bf0fc4712ddd71ac5a167bd13b"


def test_ledger_and_fingerprint_stay_byte_compatible_with_the_fork(tmp_path):
    from hermes_cli import worktree_reconcile
    from hermes_cli.worktree_custody import Checkout, CheckoutOwner, checkout_records, save_checkout_records

    common = tmp_path
    golden = _FORK_LEDGER.replace("{common}", str(common))
    (common / "hermes-worktree-lifecycle.json").write_text(golden, encoding="utf-8")
    records = checkout_records(common)
    assert records["/trees/feature"].holders == (CheckoutOwner("/owners/owner.db", "card-2"),)

    record = Checkout(str(common), "/trees/feature", str(common / "worktrees" / "feature"),
                      "refs/heads/wt/feature", "a" * 40, CheckoutOwner("/owners/owner.db", "card-1"),
                      "/owners/owner.db#card-1", (64769, 11), (64769, 12), (64769, 13),
                      holders=(CheckoutOwner("/owners/owner.db", "card-2"),), physical="trash",
                      source="retire", reason="Accepted fixture", revision=3, state="ready")
    assert records == {record.path: record}
    save_checkout_records(common, records)
    assert (common / "hermes-worktree-lifecycle.json").read_text(encoding="utf-8") == golden
    assert worktree_reconcile._fingerprint(_FORK_REPORT) == _FORK_REPORT_FINGERPRINT


def test_receipt_carries_the_fork_report_shape_and_fingerprint(inventory, tmp_path, capsys):
    import hashlib
    receipt = tmp_path / "shape.json"
    report = saved_report(inventory, receipt, capsys)
    assert json.loads(receipt.read_text()) == {"version": 1, "report": report, "actions": []}
    assert set(report) == {"version", "scope", "common", "boards", "targets", "errors", "fingerprint"}
    assert set(report["scope"]) == {"repo", "roots", "board_roots", "board_dbs"}
    assert all(set(row) == {"path", "registration", "checkout", "source_proof", "reasons", "action", "errors"}
               for row in report["targets"])
    unsigned = {key: value for key, value in report.items() if key != "fingerprint"}
    canonical = json.dumps(unsigned, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    assert report["fingerprint"] == hashlib.sha256(canonical.encode()).hexdigest()
