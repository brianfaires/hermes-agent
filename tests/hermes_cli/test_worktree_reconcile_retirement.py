"""A shipped, finished checkout becomes retirable through the executable reconcile CLI.

Each gate below kept every real checkout retained: kernel-hidden processes, regenerable
ignored caches, squash-merged branches, holds from finished cards that the owner's later
disposition answered, and ended worker sessions. Unsafe variants of each still retain.
"""

import json
import os
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import worktree_reconcile
from hermes_cli.kanban_db_workspace import adopt_checkout, get_checkout, set_checkout_disposition
from tests.hermes_cli.test_worktree_reconcile import (
    apply_saved, git, inventory as inventory_fixture, request_retirement, saved_report,
)

pytestmark = pytest.mark.platforms("linux")
inventory = inventory_fixture


def target_for(report, checkout):
    return next(t for t in report["targets"] if t["path"] == str(checkout))


class HiddenProcess:
    """A process whose cwd, exe and fds the kernel hides, like one in another user namespace."""

    def __init__(self, pid, argv, cwd=None, age=60.0):
        self.pid, self._argv, self._cwd, self._age = pid, argv, cwd, age

    def create_time(self):
        return time.time() - self._age

    def cwd(self):
        if self._cwd is None:
            raise psutil.AccessDenied(self.pid)
        return self._cwd

    def exe(self):
        raise psutil.AccessDenied(self.pid)

    def open_files(self):
        raise psutil.AccessDenied(self.pid)

    def cmdline(self):
        return self._argv


@pytest.mark.parametrize("case,expected", [
    ("daemon", None),
    ("interactive", "unknown-process-state:4242:AccessDenied:interactive"),
    # A terminal left open past the default hold expiry no longer holds every checkout.
    ("interactive-stale", None),
    ("argv", "live-process:4242"),
    ("cwd-visible", "live-process:4242"),
    ("stat-unreadable", "unknown-process-state:4242:FileNotFoundError"),
])
def test_hidden_process_state_is_bounded_by_readable_facts(inventory, tmp_path, monkeypatch, capsys, case, expected):
    checkout = inventory[2]
    argv = ["/usr/bin/daemon", str(checkout / "pkg")] if case == "argv" else ["/usr/bin/daemon", "--session"]
    process = HiddenProcess(4242, argv, str(checkout / "pkg") if case == "cwd-visible" else None,
                            age=3 * 86400 if case == "interactive-stale" else 60.0)
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter([process]))

    def tty(pid):
        if case == "stat-unreadable":
            raise FileNotFoundError(f"/proc/{pid}/stat")
        return case.startswith("interactive")

    monkeypatch.setattr(worktree_reconcile, "_interactive", tty)
    request_retirement(inventory)
    target = target_for(saved_report(inventory, tmp_path / f"{case}.json", capsys), checkout)
    process_reasons = [r for r in target["reasons"] if r.split(":")[0] in {"live-process", "unknown-process-state"}]
    assert process_reasons == ([expected] if expected else [])
    assert target["action"] == ("trash-checkout" if expected is None else "retain")


def test_interactive_flag_reads_raw_controlling_terminal():
    stat = Path(f"/proc/{os.getpid()}/stat").read_bytes()
    assert worktree_reconcile._interactive(os.getpid()) == (int(stat.rpartition(b")")[2].split()[4]) != 0)


def test_apply_with_a_real_scan_of_its_own_process_does_not_drift(inventory, tmp_path, monkeypatch, capsys):
    """The apply holds the lifecycle lock inside the main checkout's .git; that fd is not a consumer."""
    checkout = inventory[2]
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter([psutil.Process()]))
    request_retirement(inventory)
    receipt = tmp_path / "own-process.json"
    report = saved_report(inventory, receipt, capsys)
    assert apply_saved(inventory, receipt, report) == 0, json.loads(receipt.read_text())["actions"]
    assert not checkout.exists()


@pytest.mark.parametrize("paths,retired", [
    (["pkg/__pycache__/mod.cpython-311.pyc", ".pytest_cache/v/cache/nodeids", "node_modules/a/index.js",
      ".venv/bin/python", "test_durations.json", ".hermes/bin/hermes"], True),
    ([".hermes/bin/hermes", ".hermes/review-notes.md"], False),
    (["build-output/report.txt"], False),
    (["docs/venv/important.md"], False),
])
def test_only_regenerable_ignored_content_is_disposable(inventory, tmp_path, monkeypatch, capsys, paths, retired):
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    (repo / ".git" / "info" / "exclude").write_text(
        "__pycache__/\n.pytest_cache/\nnode_modules/\n.venv/\nvenv/\ntest_durations.json\n.hermes/\nbuild-output/\n")
    for relative in paths:
        (checkout / relative).parent.mkdir(parents=True, exist_ok=True)
        (checkout / relative).write_text("generated\n")
    target = target_for(saved_report(inventory, tmp_path / "ignored.json", capsys), checkout)
    assert ("dirty-staged-untracked-or-ignored" not in target["reasons"]) == retired
    assert target["action"] == ("trash-checkout" if retired else "retain")


def test_evidence_under_an_undecodable_ignored_directory_counts(tmp_path):
    """An ignored directory is listed again by name to look inside it: a name that is not UTF-8
    must reach git as the same bytes, or nothing matches and the evidence reads as regenerable."""
    from hermes_cli.worktree_custody import unrecoverable_content
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "commit", "--allow-empty", "-m", "fixture")
    (repo / ".git" / "info" / "exclude").write_text("scratch-*/\n")
    ignored = os.path.join(os.fsencode(repo), b"scratch-caf\xe9")
    os.mkdir(ignored)
    with open(os.path.join(ignored, b"notes.md"), "w") as notes:
        notes.write("only copy\n")
    assert unrecoverable_content(repo) is True


def land(repo, checkout, how):
    """Two feature commits, then land them on main (and origin/main) the way ``how`` says,
    between unrelated main commits so no landed commit can share the branch's object id."""
    (repo / "earlier.txt").write_text("earlier main work\n")
    git(repo, "add", "earlier.txt")
    git(repo, "commit", "-m", "earlier main work")
    for name in ("one", "two"):
        (checkout / f"{name}.txt").write_text(f"{name}\n")
        git(checkout, "add", f"{name}.txt")
        git(checkout, "commit", "-m", f"feature {name}")
    if how in ("squash", "squash-then-edited", "squash-then-more-work"):
        git(repo, "merge", "--squash", "wt/feature")
        git(repo, "commit", "-m", "feature (#1)")
    if how == "squash-then-edited":  # main reworks the landed lines, so tip no longer merges into main cleanly
        (repo / "one.txt").write_text("one, reworked on main\n")
        git(repo, "commit", "-am", "rework one")
    if how == "squash-then-more-work":  # the branch moved on after its squash merge
        (checkout / "three.txt").write_text("three\n")
        git(checkout, "add", "three.txt")
        git(checkout, "commit", "-m", "feature three")
    elif how == "cherry-pick":
        git(repo, "cherry-pick", "main..wt/feature")
    elif how == "partial":
        git(repo, "checkout", "wt/feature~1", "--", "one.txt")
        git(repo, "commit", "-m", "only half of the feature")
    (repo / "later.txt").write_text("later main work\n")
    git(repo, "add", "later.txt")
    git(repo, "commit", "-m", "later main work")
    git(repo, "update-ref", "refs/remotes/origin/main", "main")


@pytest.mark.parametrize("how,landed", [
    ("squash", True), ("squash-then-edited", True), ("squash-then-more-work", False), ("cherry-pick", True),
    ("partial", False)])
def test_squash_landed_branch_is_retired_and_unlanded_work_is_kept(inventory, tmp_path, monkeypatch, capsys, how, landed):
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, how)
    record = request_retirement(inventory, source="retire")
    receipt = tmp_path / f"{how}.json"
    report = saved_report(inventory, receipt, capsys)
    target = target_for(report, checkout)
    assert ("source-not-contained:refs/heads/main" not in target["reasons"]) == landed
    if not landed:
        assert target["action"] == "retain"
        assert git(repo, "rev-parse", record.branch) == record.tip
        return
    assert target["action"] == "trash-checkout"
    assert apply_saved(inventory, receipt, report) == 0
    assert not checkout.exists()
    assert "wt/feature" not in git(repo, "branch", "--format=%(refname:short)").splitlines()


def test_finished_card_holds_yield_to_the_owners_later_disposition(inventory, tmp_path, monkeypatch, capsys):
    repo, _trees, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    audit = kb.create_task(conn, title="Cleanup audit")
    kb.add_comment(conn, audit, "fixture", f"hold: {checkout} owner=ops until=2999-12-31 until its feature ships")
    assert kb.complete_task(conn, audit, result="Audit done", fire_lifecycle_hook=False)
    kb.add_comment(conn, owner, "fixture", "hold: checkout owner=ops until=2999-12-31 review finishes")
    record = adopt_checkout(conn, owner, checkout)
    (checkout / "work.txt").write_text("unlanded\n")  # stops the completion default disposition
    assert kb.complete_task(conn, owner, result="Shipped", fire_lifecycle_hook=False)
    (checkout / "work.txt").unlink()
    held = target_for(saved_report(inventory, tmp_path / "held.json", capsys), checkout)
    assert any(r.startswith("card-hold:") and owner in r for r in held["reasons"])
    assert not any(audit in r for r in held["reasons"])  # a finished card's words never hold

    set_checkout_disposition(conn, owner, expected_revision=get_checkout(conn, owner).revision,
                             physical="trash", source="retain", reason="Reviewed and shipped")
    released = target_for(saved_report(inventory, tmp_path / "released.json", capsys), checkout)
    assert released["action"] == "trash-checkout", released["reasons"]

    # A finished card never resumes, so its later words no longer hold; a working one still does.
    kb.add_comment(conn, audit, "fixture", f"hold: {checkout} owner=ops until=2999-12-31 second audit")
    finished = target_for(saved_report(inventory, tmp_path / "finished.json", capsys), checkout)
    assert finished["action"] == "trash-checkout", finished["reasons"]
    second = kb.create_task(conn, title="Second audit", body=f"Preserve {checkout} for a second audit")
    assert kb.claim_task(conn, second)
    renewed = target_for(saved_report(inventory, tmp_path / "renewed.json", capsys), checkout)
    assert renewed["action"] == "retain"
    assert any(r.startswith("other-owner:") and second in r for r in renewed["reasons"])
    assert git(repo, "rev-parse", record.branch) == record.tip


@pytest.mark.parametrize("live", [False, True])
def test_cards_requesting_the_retirement_do_not_hold_it(inventory, tmp_path, monkeypatch, capsys, live):
    """Live repro: the cards that asked for the retirement name the path next to report words
    such as "retained" and "keeps". After the owner's explicit trash disposition, finished and
    parked cards never hold the checkout; a card with a live run still does."""
    _repo, _trees, checkout, conn, _owner = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    done = kb.create_task(conn, title="Retire it once")
    kb.add_comment(conn, done, "fixture", f"Readback: {checkout} is still retained; it keeps the branch")
    assert kb.complete_task(conn, done, result="retain-stop", fire_lifecycle_hook=False)
    request = kb.create_task(conn, title="Make the reconciler retire it",
                             body=f"Even shipped, {checkout} is retained. Hold nothing.")
    assert kb.claim_task(conn, request)
    if not live:
        assert kb.block_task(conn, request, kind="needs_input", reason=f"Waiting on the retire of {checkout}")
    target = target_for(saved_report(inventory, tmp_path / f"live-{live}.json", capsys), checkout)
    assert not any(done in r for r in target["reasons"]), target["reasons"]
    assert target["action"] == ("retain" if live else "trash-checkout"), target["reasons"]
    if live:
        assert any(r.startswith("other-owner:") and request in r for r in target["reasons"])
        assert any(r.startswith("worker-or-run:") and request in r for r in target["reasons"])


@pytest.mark.parametrize("ended,held", [(2, False), (None, True)])
def test_a_rate_limited_run_that_ended_does_not_hold_the_checkout(inventory, tmp_path, monkeypatch, capsys, ended, held):
    """A quota-wall exit ends the run (the dispatcher requeues the card); only an open run holds."""
    _repo, _trees, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    conn.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at) VALUES (?,'rate_limited',1,?)",
                 (owner, ended))
    conn.commit()
    target = target_for(saved_report(inventory, tmp_path / f"quota-{ended}.json", capsys), checkout)
    assert any(r.startswith("active-or-unknown-run:") for r in target["reasons"]) == held
    assert target["action"] == ("retain" if held else "trash-checkout"), target["reasons"]


@pytest.mark.parametrize("reopened,held", [(False, False), (True, True)])
def test_a_review_that_requested_changes_does_not_hold_the_checkout(
    inventory, tmp_path, monkeypatch, capsys, reopened, held,
):
    """Live repro: ``request_changes`` closes the review run with the task's landing status
    (``ready``), so a finished card whose history carries a changes-requested review kept its
    checkout forever. An ended review run releases it; the same row left open still holds."""
    _repo, _trees, checkout, conn, owner = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    assert kb.assign_task(conn, owner, "builder")
    implementation = kb.claim_task(conn, owner, claimer="builder:1")
    assert implementation is not None
    assert kb.request_review(conn, owner, summary="ready", reviewer="reviewer",
                             expected_run_id=implementation.current_run_id)
    review = kb.claim_review_task(conn, owner, claimer="reviewer:1")
    assert review is not None
    assert kb.request_changes(conn, owner, reason="Add a regression",
                              expected_run_id=review.current_run_id) == (True, "builder")
    changes = next(r for r in kb.list_runs(conn, owner) if r.outcome == "changes_requested")
    assert (changes.status, changes.ended_at is not None) == ("ready", True)
    request_retirement(inventory)
    if reopened:
        conn.execute("UPDATE task_runs SET ended_at = NULL WHERE id = ?", (changes.id,))
        conn.commit()
    target = target_for(saved_report(inventory, tmp_path / f"changes-{reopened}.json", capsys), checkout)
    assert any(r.startswith("active-or-unknown-run:") for r in target["reasons"]) == held
    assert target["action"] == ("retain" if held else "trash-checkout"), target["reasons"]


@pytest.mark.parametrize("source,bound", [("kanban", False), ("subagent", False), ("cli", True)])
def test_ended_worker_sessions_do_not_bind_the_checkout(inventory, tmp_path, monkeypatch, capsys, source, bound):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    checkout = inventory[2]
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    with open_persistence(profile_scope(home=home)) as store:
        seed_session(store, "worked", source, cwd=str(checkout), end_reason="ws_orphan_reap")
        seed_messages(store, "worked", {"role": "user", "content": "Do the card"})
    target = target_for(saved_report(inventory, tmp_path / f"{source}.json", capsys), checkout)
    assert any(r.startswith("session-binding:") for r in target["reasons"]) == bound
    assert target["action"] == ("retain" if bound else "trash-checkout")


@pytest.mark.parametrize("state", ["shipped", "prose", "dirty", "unlanded", "explicit-retain", "preserve"])
def test_completion_defaults_shipped_clean_checkout_to_retirement(inventory, tmp_path, monkeypatch, capsys, state):
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "partial" if state == "unlanded" else "squash")
    record = adopt_checkout(conn, task, checkout)
    if state == "dirty":
        (checkout / "notes.txt").write_text("unsaved\n")
    if state == "explicit-retain":
        record = set_checkout_disposition(conn, task, expected_revision=record.revision, physical="retain",
                                          source="retain", reason="Owner keeps it for a follow-up")
    kb.add_comment(conn, task, "fixture", "Keep it small; retain nothing beyond scope")
    if state == "preserve":
        kb.add_comment(conn, task, "fixture", "hold: checkout owner=ops until=2999-12-31 Brian wants to inspect it")
    if state == "prose":  # retention policy: card prose is not a hold
        kb.add_comment(conn, task, "fixture", "Do not delete this worktree; preserve it for review")
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    after = get_checkout(conn, task)
    if state not in ("shipped", "prose"):
        assert (after.physical, after.source) == ("retain", "retain")
        assert after.revision == record.revision
        return
    assert (after.physical, after.source) == ("trash", "retire")
    requested = [e for e in kb.list_events(conn, task) if e.kind == "checkout_requested"]
    assert requested[-1].payload["physical"] == "trash"
    assert kb.archive_task(conn, task)  # a payload-less status event adds no words
    receipt = tmp_path / "closeout.json"
    report = saved_report(inventory, receipt, capsys)
    assert target_for(report, checkout)["action"] == "trash-checkout", target_for(report, checkout)["reasons"]
    assert apply_saved(inventory, receipt, report) == 0
    assert not checkout.exists()
    assert "wt/feature" not in git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert json.loads(receipt.read_text())["actions"][-1]["phase"] == "complete"


def test_closeout_default_never_answers_another_cards_hold(inventory, tmp_path, monkeypatch, capsys):
    """Only an explicit owner disposition answers an unfinished card's words; the closeout default
    does not. (A finished card's words never hold, under either disposition.)"""
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    audit = kb.create_task(conn, title="Cleanup audit")
    kb.add_comment(conn, audit, "fixture", f"Retain {checkout} until Brian inspects it")
    assert kb.claim_task(conn, audit)
    assert kb.block_task(conn, audit, kind="needs_input", reason="Brian inspects it")
    adopt_checkout(conn, task, checkout)
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    assert get_checkout(conn, task).physical == "trash"
    target = target_for(saved_report(inventory, tmp_path / "audit.json", capsys), checkout)
    assert target["action"] == "retain"
    assert any(r.startswith("other-owner:") and audit in r for r in target["reasons"])
    assert not any(task in r for r in target["reasons"])


def test_a_default_mark_never_overrides_the_owners_own_preservation(inventory, tmp_path, monkeypatch, capsys):
    """A default written without the preservation check (older code, or a racing comment)
    still yields to the owner card's own instruction."""
    from hermes_cli.worktree_custody import SHIPPED_DEFAULT_REASON
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    record = adopt_checkout(conn, task, checkout)
    kb.add_comment(conn, task, "fixture", "hold: checkout owner=ops until=2999-12-31 not yet")
    set_checkout_disposition(conn, task, expected_revision=record.revision, physical="trash",
                             source="retire", reason=SHIPPED_DEFAULT_REASON)
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    target = target_for(saved_report(inventory, tmp_path / "owner.json", capsys), checkout)
    assert target["action"] == "retain"
    assert any(r.startswith("owner-preservation-over-default:") for r in target["reasons"])


def test_orphaned_terminal_job_counts_and_a_service_does_not():
    import subprocess
    read_end, write_end = os.pipe()
    # Both wait on our pipe and exit when we close it: no signal to the reparented orphan.
    launcher = subprocess.Popen(["setsid", "sh", "-c", "exec 3<&0; cat <&3 >/dev/null & echo $!"],
                                stdin=read_end, stdout=subprocess.PIPE, text=True)
    service = subprocess.Popen(["setsid", "cat"], stdin=read_end, stdout=subprocess.DEVNULL)
    os.close(read_end)
    try:
        orphan = int(launcher.stdout.readline())
        launcher.wait()  # the session leader is gone; its background job is left behind
        assert worktree_reconcile._interactive(orphan) is True
        assert worktree_reconcile._interactive(service.pid) is False
    finally:
        os.close(write_end)
        service.wait()


@pytest.mark.parametrize("case", ["binary-conflict", "modify-delete", "custom-driver", "union-attributes"])
def test_conflicted_merge_never_counts_as_landed(tmp_path, case):
    """merge-ort can write main's side of a binary or modify/delete conflict without markers,
    and a configured or attribute-selected merge driver can resolve one with a clean exit."""
    from hermes_cli.worktree_custody import source_landed
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "bin.dat").write_bytes(b"\x00base\x00")
    (repo / "doc.txt").write_text("a\nb\nc\n")
    if case == "union-attributes":
        (repo / ".gitattributes").write_text("doc.txt merge=union\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    if case == "custom-driver":
        git(repo, "config", "merge.ours.driver", "true")
        (repo / ".git" / "info" / "attributes").write_text("doc.txt merge=ours\n")
    git(repo, "checkout", "-qb", "feature")
    if case == "binary-conflict":
        (repo / "bin.dat").write_bytes(b"\x00feature\x00")
    elif case == "modify-delete":
        (repo / "doc.txt").unlink()
    else:
        (repo / "doc.txt").write_text("a\nc\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "feature work")
    git(repo, "checkout", "-q", "main")
    if case == "binary-conflict":
        (repo / "bin.dat").write_bytes(b"\x00main\x00")
    else:
        (repo / "doc.txt").write_text("a\nB\nc\n")
    git(repo, "commit", "-qam", "main work")
    assert source_landed(repo, git(repo, "rev-parse", "feature"), "refs/heads/main") is False


@pytest.mark.parametrize("text,preserves", [
    # Retention policy: prose is never a hold, however it is phrased.
    ("Keep this worktree until Brian reviews the screenshots", False),
    ("Preservation: keep checkout", False),
    ("Don\u2019t delete it yet", False),
    (json.dumps({"note": "Do not\ndelete this"}), False),
    ("preserving all 13 assertions", False),
    ("New hold: preserve for a second review", False),
    ("hold: wt/t_1 owner=ops", False),  # no expiry: lapses 24h after it was written
    # A structured line names the object, owner and expiry.
    ("hold: wt/t_1 owner=ops until=2999-12-31 Brian reviews the screenshots", True),
    ("Notes first.\n- HOLD: /home/brian/hermes-worktrees/foo owner=ang until=2999-01-01", True),
    (json.dumps({"note": "hold: checkout owner=ops expires=2999-01-01"}), True),
    ("hold: wt/t_1 owner=ops until=2000-01-01", False),  # expired
    ("hold: wt/t_1 until=2999-12-31", False),  # no owner
    ("We put a hold: owner=ops until=2999-12-31 on it", False),  # not a hold line
    ("1. **hold:** wt/t_1 owner=ops until=2999-12-31", True),
    ("hold: wt/t_1 owner=ops until=2999-1-5 typo", True),  # an unreadable expiry holds
    ("hold: wt/t_1 owner=ops until=2999-12-31, review", True),
])
def test_only_unexpired_structured_hold_lines_hold(text, preserves):
    from hermes_cli.worktree_custody import explicit_preservation
    long_ago = 1_000_000_000
    assert explicit_preservation({"body": "", "created_at": long_ago},
                                 [{"kind": "note", "payload": text, "created_at": long_ago}]) is preserves


def test_a_hold_in_a_card_result_counts_from_completion():
    from hermes_cli.worktree_custody import DEFAULT_HOLD_SECONDS, active_holds
    created, completed = 1_800_000_000, 1_800_000_000 + 5 * DEFAULT_HOLD_SECONDS
    task = {"body": "", "result": "hold: checkout owner=ops screenshots", "created_at": created,
            "completed_at": completed}
    assert active_holds(task, [], now=completed + 60) == ["hold: checkout owner=ops screenshots"]
    assert active_holds(task, [], now=completed + DEFAULT_HOLD_SECONDS) == []


def test_a_hold_without_expiry_lapses_after_a_day():
    from hermes_cli.worktree_custody import DEFAULT_HOLD_SECONDS, active_holds
    written = 1_800_000_000
    row = [{"kind": "comment", "body": "hold: checkout owner=ops waiting on review", "created_at": written}]
    assert active_holds({"body": ""}, row, now=written + DEFAULT_HOLD_SECONDS - 1) == [
        "hold: checkout owner=ops waiting on review"]
    assert active_holds({"body": ""}, row, now=written + DEFAULT_HOLD_SECONDS) == []


def test_content_only_a_merge_commit_carries_is_not_landed(tmp_path):
    """git cherry skips merge commits, so patch-equivalence cannot vouch for a branch with one."""
    from hermes_cli.worktree_custody import source_landed
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "doc.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    for branch, name in (("side", "side.txt"), ("feature", "feature.txt")):
        git(repo, "checkout", "-q", "-b", branch, "main")
        (repo / name).write_text(f"{branch}\n")
        git(repo, "add", name)
        git(repo, "commit", "-qm", f"{branch} work")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    (repo / "evil.txt").write_text("only in the merge commit\n")
    git(repo, "add", "evil.txt")
    git(repo, "commit", "-qm", "merge side")
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n")
    git(repo, "add", "main.txt")
    git(repo, "commit", "-qm", "main moves on")
    git(repo, "cherry-pick", "side", "feature~1")
    assert all(line.startswith("- ") for line in git(repo, "cherry", "main", "feature").splitlines())
    assert source_landed(repo, git(repo, "rev-parse", "feature"), "refs/heads/main") is False


def test_stale_terminal_naming_a_checkout_still_retains(inventory, tmp_path, monkeypatch, capsys):
    checkout = inventory[2]
    process = HiddenProcess(4242, ["nano", str(checkout / "notes.md")], age=3 * 86400)
    monkeypatch.setattr(worktree_reconcile.psutil, "process_iter", lambda: iter([process]))
    monkeypatch.setattr(worktree_reconcile, "_interactive", lambda pid: True)
    request_retirement(inventory)
    target = target_for(saved_report(inventory, tmp_path / "named.json", capsys), checkout)
    assert "live-process:4242" in target["reasons"]
    assert target["action"] == "retain"


@pytest.mark.parametrize("held", [False, True])
def test_report_retries_the_closeout_default_once_the_doubt_clears(inventory, tmp_path, monkeypatch, capsys, held):
    """The default ran once at card close and gave up on a scratch file; nothing retried it,
    so the checkout stayed forever. Each report now retries it; an active hold still wins."""
    from hermes_cli.worktree_custody import SHIPPED_DEFAULT_REASON
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    adopt_checkout(conn, task, checkout)
    (checkout / "scratch.txt").write_text("left over\n")
    if held:
        kb.add_comment(conn, task, "fixture", "hold: checkout owner=ops until=2999-12-31 review first")
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    assert get_checkout(conn, task).physical == "retain"
    (checkout / "scratch.txt").unlink()
    receipt = tmp_path / "retry.json"
    report = saved_report(inventory, receipt, capsys)
    after = get_checkout(conn, task)
    if held:
        assert (after.physical, after.source) == ("retain", "retain")
        assert target_for(report, checkout)["action"] == "retain"
        return
    assert (after.physical, after.source, after.reason) == ("trash", "retire", SHIPPED_DEFAULT_REASON)
    assert target_for(report, checkout)["action"] == "trash-checkout", target_for(report, checkout)["reasons"]
    assert apply_saved(inventory, receipt, report) == 0
    assert not checkout.exists()


def test_report_never_retries_the_default_for_an_open_card(inventory, tmp_path, monkeypatch, capsys):
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    adopt_checkout(conn, task, checkout)
    saved_report(inventory, tmp_path / "open.json", capsys)
    assert get_checkout(conn, task).physical == "retain"


def test_report_leaves_a_finished_card_whose_checkout_is_gone(inventory, tmp_path, monkeypatch, capsys, caplog):
    """Git cannot run in a removed directory; every report retried it and logged a false
    "Cannot establish noninteractive Git environment" for the same finished cards."""
    import shutil
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    adopt_checkout(conn, task, checkout)
    (checkout / "scratch.txt").write_text("left over\n")
    assert kb.complete_task(conn, task, result="Shipped", fire_lifecycle_hook=False)
    shutil.rmtree(checkout)
    caplog.clear()
    saved_report(inventory, tmp_path / "gone.json", capsys)
    assert "keeps its retain disposition" not in caplog.text
    assert get_checkout(conn, task).physical == "retain"


@pytest.mark.parametrize("branch,eligible", [
    ("feat/feature", True), ("fix/feature", True), ("perf/feature", True), ("dev/feature", False)])
def test_delivery_pr_branch_prefixes_are_retirable(inventory, tmp_path, monkeypatch, capsys, branch, eligible):
    repo, _trees, checkout, _conn, _task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    land(repo, checkout, "squash")
    git(checkout, "branch", "-m", branch)
    request_retirement(inventory, source="retire")
    receipt = tmp_path / "prefix.json"
    report = saved_report(inventory, receipt, capsys)
    target = target_for(report, checkout)
    assert ("not-eligible-feature-ref" not in target["reasons"]) == eligible
    if not eligible:
        assert target["action"] == "retain"
        return
    assert target["action"] == "trash-checkout", target["reasons"]
    assert apply_saved(inventory, receipt, report) == 0
    assert branch not in git(repo, "branch", "--format=%(refname:short)").splitlines()


def test_settled_custody_records_leave_the_report(inventory, tmp_path, monkeypatch, capsys):
    """A trashed checkout whose branch is still there stays a target; once the branch is
    gone too, reports stop listing it as retained forever."""
    from hermes_cli.worktree_custody import checkout_records, lifecycle_common
    repo, _trees, checkout, conn, task = inventory
    monkeypatch.setattr(worktree_reconcile, "_process_consumers", lambda paths: {p: [] for p in paths})
    request_retirement(inventory)  # trash the checkout, keep the branch
    receipt = tmp_path / "trash.json"
    assert apply_saved(inventory, receipt, saved_report(inventory, receipt, capsys)) == 0
    capsys.readouterr()  # the apply journal
    assert not checkout.exists()
    kept = saved_report(inventory, tmp_path / "kept.json", capsys)
    assert str(checkout) in checkout_records(lifecycle_common(repo))
    assert target_for(kept, checkout)["action"] == "retain"
    git(repo, "branch", "-D", "wt/feature")
    settled = saved_report(inventory, tmp_path / "settled.json", capsys)
    assert all(t["path"] != str(checkout) for t in settled["targets"])
    assert str(checkout) in checkout_records(lifecycle_common(repo))  # custody history is kept
    assert get_checkout(conn, task).path == str(checkout)


def test_a_missing_ledger_is_never_read_as_settled(inventory):
    """A vanished ledger stays unknown, so the scratch-delete guard keeps refusing to delete
    around the checkout."""
    from hermes_cli.worktree_custody import lifecycle_common, lifecycle_path
    repo, _trees, checkout, conn, task = inventory
    adopt_checkout(conn, task, checkout)
    ledger = lifecycle_path(lifecycle_common(repo))
    ledger.rename(ledger.with_suffix(".moved"))
    with pytest.raises(KeyError):
        get_checkout(conn, task)
