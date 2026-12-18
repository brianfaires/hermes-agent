"""Lane close (``hermes_cli/kanban_lane_close.py``): a finished card's tagged scratch entries and the
dependency state of its deleted checkouts go; anything in use or holding git work stays."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_lane_close as lane

TASK = "t_1a2b3c4d"
_GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **_GIT_ENV}, stdin=subprocess.DEVNULL)


def _clone_with_origin(tmp_path, entry: Path, *, pushed: bool, dirty: bool = False,
                       side_branch: bool = False, stash: bool = False) -> Path:
    """A scratch clone of a bare origin; its one local commit is pushed or not."""
    origin = tmp_path / f"origin-{entry.name}.git"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    checkout = entry / "repo"
    checkout.mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=checkout)
    _git("remote", "add", "origin", str(origin), cwd=checkout)
    (checkout / "f.txt").write_text("one", encoding="utf-8")
    _git("add", "f.txt", cwd=checkout)
    _git("commit", "-q", "-m", "one", cwd=checkout)
    _git("push", "-q", "origin", "main", cwd=checkout)
    if not pushed:
        (checkout / "f.txt").write_text("two", encoding="utf-8")
        _git("commit", "-q", "-am", "two", cwd=checkout)
    if side_branch:  # unpushed work on a branch that is not checked out
        _git("switch", "-q", "-c", "feat", cwd=checkout)
        (checkout / "f.txt").write_text("feat", encoding="utf-8")
        _git("commit", "-q", "-am", "feat", cwd=checkout)
        _git("switch", "-q", "main", cwd=checkout)
    if stash:
        (checkout / "f.txt").write_text("stashed", encoding="utf-8")
        _git("stash", "-q", cwd=checkout)
    if dirty:
        (checkout / "new.txt").write_text("unsaved", encoding="utf-8")
    return checkout


def _state(installs: Path, key: str, project_root: Path) -> Path:
    state = installs / key
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(project_root), encoding="utf-8")
    (state / "environments" / "gen" / "venv").mkdir(parents=True)
    return state


def test_entries_are_matched_on_the_card_id_as_a_token(tmp_path):
    for name in (f"{TASK}-review", f"rev-{TASK}-753152", TASK, f"{TASK}.log", f"wt_{TASK}",
                 f"{TASK}5", f"x{TASK}", "t_1a2b3c4", "pytest-of-brian", f"{TASK}-vs-t_99999999"):
        (tmp_path / name).mkdir()
    assert [p.name for p in lane.lane_scratch_entries(tmp_path, TASK)] == sorted(
        [f"{TASK}-review", f"rev-{TASK}-753152", TASK, f"{TASK}.log", f"wt_{TASK}"])
    # Not a card id: nothing is ever matched by a generic word.
    assert lane.lane_scratch_entries(tmp_path, "pytest") == []
    assert lane.lane_scratch_entries(tmp_path / "missing", TASK) == []


def test_lane_scratch_is_deleted_unless_in_use_or_holding_git_work(tmp_path):
    scratch = tmp_path / "home" / "cache" / "scratch"
    scratch.mkdir(parents=True)
    log = scratch / f"{TASK}-pytest.log"
    log.write_text("output", encoding="utf-8")
    plain = scratch / f"{TASK}-base"
    (plain / "deep" / "tree").mkdir(parents=True)
    pushed = scratch / f"rev-{TASK}"
    _clone_with_origin(tmp_path, pushed, pushed=True)
    unpushed = scratch / f"{TASK}-unpushed"
    _clone_with_origin(tmp_path, unpushed, pushed=False)
    dirty = scratch / f"{TASK}-dirty"
    _clone_with_origin(tmp_path, dirty, pushed=True, dirty=True)
    side = scratch / f"{TASK}-side"
    _clone_with_origin(tmp_path, side, pushed=True, side_branch=True)
    stashed = scratch / f"{TASK}-stash"
    _clone_with_origin(tmp_path, stashed, pushed=True, stash=True)
    local_only = scratch / f"{TASK}-local"
    (local_only / "repo").mkdir(parents=True)
    _git("init", "-q", "-b", "main", cwd=local_only / "repo")
    (local_only / "repo" / "f.txt").write_text("only copy", encoding="utf-8")
    _git("add", "f.txt", cwd=local_only / "repo")
    _git("commit", "-q", "-m", "only copy", cwd=local_only / "repo")
    deep = scratch / f"{TASK}-deep"
    _clone_with_origin(tmp_path, deep / "a" / "b" / "c" / "d" / "e", pushed=False)
    busy = scratch / f"{TASK}-server"
    busy.mkdir()
    held = scratch / f"{TASK}-held"
    held.mkdir()
    named = scratch / f"{TASK}-named"
    named.mkdir()
    other = scratch / "t_99999999-keep"
    other.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("not scratch", encoding="utf-8")
    link = scratch / f"{TASK}-link"
    link.symlink_to(outside, target_is_directory=True)

    sleep = "import sys, time; f = open(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] else None; time.sleep(60)"
    (held / "log.txt").write_text("open", encoding="utf-8")
    procs = [subprocess.Popen([sys.executable, "-c", sleep], cwd=busy),
             subprocess.Popen([sys.executable, "-c", sleep, str(held / "log.txt")], cwd=tmp_path),
             subprocess.Popen([sys.executable, "-c", sleep, "", f"--basetemp={named}/run"], cwd=tmp_path)]
    try:
        deadline = time.monotonic() + 10  # the open() must have happened before the scan
        while time.monotonic() < deadline and not lane.entries_in_use([held]):
            time.sleep(0.1)
        removed = lane.remove_lane_scratch(scratch, TASK)
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
    assert sorted(p.name for p in removed) == sorted([log.name, plain.name, pushed.name, link.name])
    assert not any(os.path.lexists(p) for p in (log, plain, pushed, link))
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "not scratch"
    assert all(p.is_dir() for p in (unpushed, dirty, side, stashed, local_only, deep, busy, held, named, other))


def test_unlistable_processes_keep_every_entry(tmp_path, monkeypatch):
    import psutil

    entry = tmp_path / f"{TASK}-x"
    entry.mkdir()

    def refuse(*_a, **_k):
        raise psutil.AccessDenied()

    monkeypatch.setattr(psutil, "process_iter", refuse)
    assert lane.remove_lane_scratch(tmp_path, TASK) == [] and entry.is_dir()


def test_linked_worktree_in_a_removed_entry_is_unregistered(tmp_path):
    repo = tmp_path / "repo"
    _clone_with_origin(tmp_path, repo, pushed=True)
    main = repo / "repo"
    scratch = tmp_path / "scratch"
    tree = scratch / f"{TASK}-wt" / "tree"
    tree.parent.mkdir(parents=True)
    _git("worktree", "add", "-q", "--detach", str(tree), cwd=main)
    assert lane.remove_lane_scratch(scratch, TASK) == [tree.parent]
    listed = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=main, check=True,
                            capture_output=True, text=True).stdout
    assert str(tree) not in listed


def test_run_reclaims_orphan_install_states_and_records_both(tmp_path):
    root = tmp_path / "data"
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    (root).mkdir()
    (root / "config.yaml").write_text(
        "worktrees:\n"
        f"  install_state_checkout_roots: [{worktrees}]\n"
        "  install_state_trash: false\n", encoding="utf-8")
    installs = root / "installs"
    gone = _state(installs, "aaaa", worktrees / f"lane-{TASK}")
    kept = _state(installs, "bbbb", tmp_path / "elsewhere" / "gone")
    home = root / "profiles" / "ang"
    scratch = home / "cache" / "scratch"
    (scratch / f"{TASK}-base").mkdir(parents=True)

    lane.run(TASK, str(scratch), str(installs))

    assert not gone.exists() and kept.is_dir()
    assert not (scratch / f"{TASK}-base").exists()
    record = (home / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {TASK}: removed" in record
    assert f"lane close {TASK}: reclaimed install state aaaa" in record


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "hermes").mkdir()
    return tmp_path


def _spawns(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(lane, "_spawn", lambda *args: calls.append(args))
    return calls


def test_lane_close_is_off_unless_the_data_root_opts_in(board, monkeypatch):
    calls = _spawns(monkeypatch)
    _state(board / "hermes" / "installs", "aaaa", board / "hermes" / "cache" / "scratch" / "gone")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == []


def test_a_card_that_left_nothing_starts_no_pass(board, monkeypatch):
    (board / "hermes" / "config.yaml").write_text("worktrees:\n  lane_close_cleanup: true\n", encoding="utf-8")
    calls = _spawns(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == []
    # An orphan install state is reason enough, even with no scratch to name.
    _state(board / "hermes" / "installs", "aaaa", board / "hermes" / "cache" / "scratch" / "gone")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == [(tid, "", str(board / "hermes" / "installs"))]


@pytest.mark.parametrize("finish", ["complete", "archive"])
def test_complete_and_archive_start_the_pass_for_the_assignee(board, monkeypatch, finish):
    import hermes_cli.profiles

    (board / "hermes" / "config.yaml").write_text("worktrees:\n  lane_close_cleanup: true\n", encoding="utf-8")
    profile_home = board / "hermes" / "profiles" / "ang"
    (profile_home / "cache" / "scratch").mkdir(parents=True)
    monkeypatch.setattr(hermes_cli.profiles, "resolve_profile_env", lambda name: str(board / "hermes" / "profiles" / name))
    calls = _spawns(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        (profile_home / "cache" / "scratch" / f"{tid}-base").mkdir()
        assert (kb.complete_task(conn, tid, summary="done") if finish == "complete"
                else kb.archive_task(conn, tid))
    assert calls == [(tid, str(profile_home / "cache" / "scratch"), str(board / "hermes" / "installs"))]


def test_a_failing_pass_start_never_fails_the_completion(board, monkeypatch):
    (board / "hermes" / "config.yaml").write_text("worktrees:\n  lane_close_cleanup: true\n", encoding="utf-8")

    def boom(*_args):
        raise OSError("no fork")

    monkeypatch.setattr(lane, "_spawn", boom)
    _state(board / "hermes" / "installs", "aaaa", board / "hermes" / "cache" / "scratch" / "gone")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished")
        assert kb.complete_task(conn, tid, summary="done")
        assert (task := kb.get_task(conn, tid)) is not None and task.status == "done"


@pytest.mark.platforms("posix")
def test_detached_pass_runs_to_the_end_after_its_launcher_returns(tmp_path):
    """The real child: ``-I`` with the launcher's ``sys.path``, handed to init."""
    scratch = tmp_path / "home" / "cache" / "scratch"
    entry = scratch / f"{TASK}-base"
    entry.mkdir(parents=True)
    lane._spawn(TASK, str(scratch), "")
    deadline = time.monotonic() + 60
    while entry.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not entry.exists()
    log = tmp_path / "home" / "logs" / "scratch-prune.log"
    while not log.is_file() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert f"lane close {TASK}: removed" in log.read_text(encoding="utf-8")
