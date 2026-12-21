"""A custody checkout whose HEAD a worker detached can still be disposed of and reconciled.

Workers ran ``git checkout --detach`` in their dispatcher worktree, and the branch was later
deleted (t_3bbede0f, t_bdf2352f). ``hermes worktree disposition`` then failed on
``git symbolic-ref HEAD`` for every disposition and ``reconcile`` kept the checkout as
``unverifiable-checkout`` forever. A detached checkout no longer holds its branch, so it takes a
``--source retain`` disposition only, and reconcile trashes it only when the detached commit
survives on the recorded branch or has landed on both mains; every other gate still applies.
"""

import argparse
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import worktree_reconcile
from hermes_cli.kanban_db_workspace import adopt_checkout, get_checkout, set_checkout_disposition
from hermes_cli.subcommands.worktree import build_worktree_parser
from tests.hermes_cli.test_worktree_reconcile import (
    apply_saved, git, inventory as inventory_fixture, saved_report,
)

pytestmark = pytest.mark.platforms("linux")
inventory = inventory_fixture


@pytest.fixture(autouse=True)
def no_process_consumers(monkeypatch):
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})


def disposition_cli(task, revision, source, capsys):
    """``hermes worktree disposition`` through the real parser, as Ops runs it."""
    parser = argparse.ArgumentParser()
    build_worktree_parser(parser.add_subparsers())
    args = parser.parse_args([
        "worktree", "disposition", "--db", str(Path(kb.kanban_home()) / "kanban.db"), "--task", task,
        "--revision", str(revision), "--physical", "trash", "--source", source,
        "--reason", "Shipped; branch already deleted"])
    code = args.func(args)
    return code, json.loads(capsys.readouterr().out)


def detach_finished_checkout(inventory, *, delete_branch=True):
    """Adopted, card finished, then the worker detached HEAD and the branch went away."""
    repo, _trees, checkout, conn, task = inventory
    record = adopt_checkout(conn, task, checkout)
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    git(checkout, "checkout", "--detach")
    if delete_branch:
        git(repo, "branch", "-D", "wt/feature")
    return get_checkout(conn, task) or record


def target_for(report, checkout):
    return next(t for t in report["targets"] if t["path"] == str(checkout))


@pytest.mark.parametrize("delete_branch", [True, False], ids=["branch-deleted", "branch-kept"])
def test_detached_landed_checkout_is_disposed_and_trashed(inventory, tmp_path, capsys, delete_branch):
    repo, _trees, checkout, _conn, task = inventory
    record = detach_finished_checkout(inventory, delete_branch=delete_branch)
    head = git(checkout, "rev-parse", "HEAD")

    # Retiring a branch the checkout no longer holds is refused, with the way forward named.
    code, out = disposition_cli(task, record.revision, "retire", capsys)
    assert code == 1 and "request --source retain" in out["error"], out
    code, out = disposition_cli(task, record.revision, "retain", capsys)
    assert code == 0, out
    assert (out["physical"], out["source"], out["branch"], out["tip"]) == (
        "trash", "retain", "refs/heads/wt/feature", head)

    receipt = tmp_path / "detached.json"
    report = saved_report(inventory, receipt, capsys)
    target = target_for(report, checkout)
    assert target["action"] == "trash-checkout", target["reasons"]
    assert apply_saved(inventory, receipt, report) == 0, json.loads(receipt.read_text())["actions"]
    assert not checkout.exists()
    assert str(checkout) not in git(repo, "worktree", "list", "--porcelain", "-z")
    branches = git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert ("wt/feature" in branches) == (not delete_branch)  # retain never touches the branch


def test_detached_commit_found_nowhere_else_keeps_the_checkout(inventory, tmp_path, capsys):
    repo, _trees, checkout, _conn, task = inventory
    record = detach_finished_checkout(inventory)
    (checkout / "source.txt").write_text("committed while detached\n")
    git(checkout, "commit", "-am", "detached work")

    code, out = disposition_cli(task, record.revision, "retain", capsys)
    assert code == 0, out
    target = target_for(saved_report(inventory, tmp_path / "unique.json", capsys), checkout)
    assert "detached-head-unique-commits" in target["reasons"]
    assert target["action"] == "retain"

    # The same commit kept on the recorded branch is safe to leave there.
    git(repo, "branch", "wt/feature", out["tip"])
    target = target_for(saved_report(inventory, tmp_path / "kept.json", capsys), checkout)
    assert target["action"] == "trash-checkout", target["reasons"]


def test_detached_checkout_keeps_every_other_gate(inventory, tmp_path, capsys):
    _repo, _trees, checkout, _conn, task = inventory
    record = detach_finished_checkout(inventory)
    (checkout / "source.txt").write_text("uncommitted edit\n")
    code, out = disposition_cli(task, record.revision, "retain", capsys)
    assert code == 0, out
    target = target_for(saved_report(inventory, tmp_path / "dirty.json", capsys), checkout)
    assert "dirty-staged-untracked-or-ignored" in target["reasons"]
    assert target["action"] == "retain"
    assert checkout.is_dir()


def test_retire_recorded_before_the_detach_is_not_carried_out(inventory, tmp_path, capsys):
    repo, _trees, checkout, conn, task = inventory
    record = adopt_checkout(conn, task, checkout)
    set_checkout_disposition(conn, task, expected_revision=record.revision, physical="trash",
                             source="retire", reason="Shipped")
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    git(checkout, "checkout", "--detach")
    target = target_for(saved_report(inventory, tmp_path / "retire.json", capsys), checkout)
    assert "detached-head-source-retire" in target["reasons"]
    assert target["action"] == "retain"
    assert "wt/feature" in git(repo, "branch", "--format=%(refname:short)").splitlines()


def test_detaching_after_the_report_stops_the_apply(inventory, tmp_path, capsys):
    _repo, _trees, checkout, conn, task = inventory
    record = adopt_checkout(conn, task, checkout)
    set_checkout_disposition(conn, task, expected_revision=record.revision, physical="trash",
                             source="retain", reason="Shipped")
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    receipt = tmp_path / "late-detach.json"
    report = saved_report(inventory, receipt, capsys)
    assert target_for(report, checkout)["action"] == "trash-checkout"
    git(checkout, "checkout", "--detach")
    assert apply_saved(inventory, receipt, report) == 1
    assert checkout.is_dir()


def test_adoption_still_requires_a_branch(inventory):
    _repo, _trees, checkout, conn, task = inventory
    git(checkout, "checkout", "--detach")
    with pytest.raises(OSError, match="detached HEAD"):
        adopt_checkout(conn, task, checkout)
