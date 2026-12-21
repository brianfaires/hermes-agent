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


@pytest.fixture(autouse=True)
def _live_processes_do_not_trip_the_home_guard(monkeypatch):
    """psutil stats every file this host's processes hold open. A running gateway has some under the
    real home; the test guard refuses those and the scan would report every entry as in use."""
    if sys.platform == "linux":
        monkeypatch.setattr("psutil._pslinux.isfile_strict", lambda _path: True)
        monkeypatch.setattr("psutil._pslinux.path_exists_strict", lambda _path: False)  # "... (deleted)"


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


class _Killed(BaseException):
    """A pass killed mid-collect (its worker's scope torn down): nothing after this line runs."""


def test_each_reclaim_is_recorded_as_it_happens(tmp_path, monkeypatch):
    """A pass killed between two removals still leaves a line for the one it finished."""
    import pm.install_states as states

    root = tmp_path / "data"
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    root.mkdir()
    (root / "config.yaml").write_text(
        "worktrees:\n"
        f"  install_state_checkout_roots: [{worktrees}]\n"
        "  install_state_trash: false\n", encoding="utf-8")
    installs = root / "installs"
    _state(installs, "aaaa", worktrees / "lane-one")
    _state(installs, "bbbb", worktrees / "lane-two")
    real = states._remove_contents

    def remove_then_die(state):
        if state.name == "bbbb":
            raise _Killed()
        return real(state)

    monkeypatch.setattr(states, "_remove_contents", remove_then_die)
    scratch = root / "profiles" / "ang" / "cache" / "scratch"
    scratch.mkdir(parents=True)
    with pytest.raises(_Killed):
        lane.run(TASK, str(scratch), str(installs))
    record = (root / "profiles" / "ang" / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {TASK}: pass started" in record
    assert f"lane close {TASK}: reclaimed install state aaaa" in record
    assert "bbbb" not in record and "pass finished" not in record


def test_a_pass_with_no_assignee_scratch_records_in_the_data_roots_log(tmp_path):
    root = tmp_path / "data"
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    root.mkdir()
    (root / "config.yaml").write_text(
        f"worktrees:\n  install_state_checkout_roots: [{worktrees}]\n  install_state_trash: false\n",
        encoding="utf-8")
    _state(root / "installs", "aaaa", worktrees / "lane-one")
    lane.run(TASK, "", str(root / "installs"))
    record = (root / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {TASK}: reclaimed install state aaaa" in record
    assert f"lane close {TASK}: pass finished (0 scratch entries removed, 1 install states reclaimed)" in record


def _fake_user_manager(monkeypatch, returncode: int | None) -> list[list[str]]:
    """``systemd-run`` answering *returncode*, or timing out for None."""
    from gateway import systemd_scope

    runs: list[list[str]] = []
    monkeypatch.setattr(lane.sys, "platform", "linux")
    monkeypatch.setattr(lane.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(systemd_scope, "systemd_user_bus_env",
                        lambda base_env=None: {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1/bus"})

    def run(cmd, **kwargs):
        runs.append(cmd)
        if returncode is None:
            raise subprocess.TimeoutExpired(cmd, 5)
        return subprocess.CompletedProcess(cmd, returncode, b"", b"refused" if returncode else b"")

    monkeypatch.setattr(lane.subprocess, "run", run)
    return runs


def test_the_pass_starts_as_its_own_user_service_outside_the_callers_cgroup(monkeypatch):
    """A worker's scope is torn down when the worker exits; a pass started inside it died with it."""
    import hermes_cli._subprocess_compat as compat

    runs = _fake_user_manager(monkeypatch, 0)
    monkeypatch.setenv("HERMES_HOME", "/h/profiles/ang")
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token-value")
    monkeypatch.setattr(compat, "popen_detached", lambda *a, **k: pytest.fail("detached in the caller's cgroup"))
    lane._spawn(TASK, "/h/profiles/ang/cache/scratch", "/h/installs")
    [cmd] = runs
    assert cmd[:2] == ["/usr/bin/systemd-run", "--user"] and "--scope" not in cmd
    head, child = cmd[:cmd.index("--")], cmd[cmd.index("--") + 1:]
    unit = next(arg.split("=", 1)[1] for arg in head if arg.startswith("--unit="))
    assert unit.startswith(f"hermes-lane-close-{TASK}-")
    assert "--setenv=HERMES_HOME=/h/profiles/ang" in head
    assert not any("fake-token-value" in arg for arg in cmd)  # only HOME, HERMES_HOME and PATH pass
    assert child[:5] == [sys.executable, "-I", "-B", "-c", lane._CHILD]
    assert child[5:8] == [TASK, "/h/profiles/ang/cache/scratch", "/h/installs"]


def test_a_systemd_without_expand_environment_is_asked_again_without_it(monkeypatch):
    runs = _fake_user_manager(monkeypatch, 0)

    def run(cmd, **kwargs):
        runs.append(list(cmd))
        old = "--expand-environment=no" in cmd
        return subprocess.CompletedProcess(cmd, 1 if old else 0, b"", b"unrecognized option '--expand-environment=no'" if old else b"")

    monkeypatch.setattr(lane.subprocess, "run", run)
    assert lane._start_user_service([sys.executable, "-c", "pass"], TASK)[0]
    assert [("--expand-environment=no" in cmd) for cmd in runs] == [True, False]


@pytest.mark.parametrize("returncode", [1, None], ids=["refused", "timed-out"])
def test_a_user_service_that_does_not_start_falls_back_to_the_detached_pass(monkeypatch, returncode):
    import hermes_cli._subprocess_compat as compat

    runs = _fake_user_manager(monkeypatch, returncode)
    detached: list[list[str]] = []

    class _Done:
        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(compat, "popen_detached", lambda argv, **k: detached.append(argv) or _Done())
    lane._spawn(TASK, "/s", "/i")
    assert len(runs) == 1 and len(detached) == 1
    at = detached[0].index(TASK)
    assert detached[0][at:at + 3] == [TASK, "/s", "/i"]


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "hermes").mkdir()
    return tmp_path


def _spawns(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    monkeypatch.setattr(lane, "_spawn", lambda *args: calls.append(args) or "as user service x.service")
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
    # ...and says why on the record, rather than leaving a completion with no trace of the pass.
    record = (board / "hermes" / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {tid}: could not start the pass (OSError: no fork)" in record


@pytest.mark.platforms("posix")
def test_detached_pass_runs_to_the_end_after_its_launcher_returns(tmp_path, monkeypatch):
    """The real child: ``-I`` with the launcher's ``sys.path``, handed to init (the path taken
    where no user service manager can start it; a test never asks the host's)."""
    monkeypatch.setattr(lane, "_start_user_service", lambda argv, task_id: (False, "no user bus"))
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


def _opted_in_assignee(board, monkeypatch) -> Path:
    import hermes_cli.profiles

    (board / "hermes" / "config.yaml").write_text("worktrees:\n  lane_close_cleanup: true\n", encoding="utf-8")
    profile_home = board / "hermes" / "profiles" / "ang"
    (profile_home / "cache" / "scratch").mkdir(parents=True)
    monkeypatch.setattr(hermes_cli.profiles, "resolve_profile_env", lambda name: str(board / "hermes" / "profiles" / name))
    return profile_home


def test_the_completing_process_records_that_it_requested_the_pass_and_how(board, monkeypatch):
    """A completion that started no pass left no trace at all: requested, refused and never
    reached looked the same. The requester now writes the first line."""
    profile_home = _opted_in_assignee(board, monkeypatch)
    monkeypatch.setattr(lane, "_start_user_service", lambda argv, task_id: (True, f"hermes-lane-close-{task_id}-0.service"))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        (profile_home / "cache" / "scratch" / f"{tid}-base").mkdir()
        assert kb.complete_task(conn, tid, summary="done")
    record = (profile_home / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {tid}: pass requested as user service hermes-lane-close-{tid}-0.service (by pid {os.getpid()})" in record


def test_a_card_that_left_nothing_is_recorded_as_such(board, monkeypatch):
    profile_home = _opted_in_assignee(board, monkeypatch)
    calls = _spawns(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == []
    record = (profile_home / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {tid}: no pass (no tagged scratch, no orphan install state)" in record


def test_a_refused_user_service_is_recorded_with_the_managers_reason(monkeypatch):
    _fake_user_manager(monkeypatch, 1)
    assert lane._start_user_service([sys.executable, "-c", "pass"], TASK) == (False, "systemd-run refused (rc=1: refused)")


@pytest.mark.platforms("posix")
def test_a_detached_pass_that_dies_before_its_first_line_leaves_its_error_on_the_record(tmp_path, monkeypatch):
    monkeypatch.setattr(lane, "_start_user_service", lambda argv, task_id: (False, "no user bus"))
    monkeypatch.setattr(lane, "_CHILD", "raise SystemExit('lane-close child could not start')")
    scratch = tmp_path / "home" / "cache" / "scratch"
    scratch.mkdir(parents=True)
    assert lane._spawn(TASK, str(scratch), "") == "detached (no user bus)"
    log = tmp_path / "home" / "logs" / "scratch-prune.log"
    deadline = time.monotonic() + 60
    while "could not start" not in (log.read_text(encoding="utf-8") if log.is_file() else "") and time.monotonic() < deadline:
        time.sleep(0.2)
    assert "lane-close child could not start" in log.read_text(encoding="utf-8")


def test_a_timed_out_user_manager_is_recorded_without_the_command_line(monkeypatch):
    monkeypatch.setenv("HERMES_HOME", "/h/profiles/ang")
    _fake_user_manager(monkeypatch, None)
    assert lane._start_user_service([sys.executable, "-c", "pass"], TASK) == (False, "systemd-run timed out")


def test_the_fallback_is_recorded_with_why_no_user_service_started(board, monkeypatch):
    import hermes_cli._subprocess_compat as compat

    profile_home = _opted_in_assignee(board, monkeypatch)
    monkeypatch.setattr(lane, "_start_user_service", lambda argv, task_id: (False, "no user bus"))

    class _Done:
        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(compat, "popen_detached", lambda argv, **k: _Done())
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        (profile_home / "cache" / "scratch" / f"{tid}-base").mkdir()
        assert kb.complete_task(conn, tid, summary="done")
    record = (profile_home / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert f"lane close {tid}: pass requested detached (no user bus)" in record


@pytest.mark.platforms("posix")
def test_an_unwritable_record_never_closes_the_processs_shared_log_handlers(board, monkeypatch):
    """With no log dir to make, the record is the shared module logger: closing it after the
    pass request would silence every later scratch-prune record in a long-lived worker."""
    import logging

    import hermes_constants_scratch

    profile_home = _opted_in_assignee(board, monkeypatch)
    (profile_home / "logs").write_text("not a directory", encoding="utf-8")
    calls = _spawns(monkeypatch)

    class _Watch(logging.Handler):
        closed = False

        def emit(self, record):
            pass

        def close(self):
            type(self).closed = True
            super().close()

    watch = _Watch()
    hermes_constants_scratch.logger.addHandler(watch)
    try:
        with kbc.connect_closing() as conn:
            tid = kb.create_task(conn, title="finished", assignee="ang")
            (profile_home / "cache" / "scratch" / f"{tid}-base").mkdir()
            assert kb.complete_task(conn, tid, summary="done")
    finally:
        hermes_constants_scratch.logger.removeHandler(watch)
    assert calls and not _Watch.closed


def _named_profile_worker(board, monkeypatch) -> Path:
    """This process as a managed worker of profile ``ang``: its config readers serve a frozen
    snapshot of ``ang``'s config and refuse every other home's, the data root's included."""
    from agent import safe_worker_policy

    profile_home = _opted_in_assignee(board, monkeypatch)
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: board / "hermes")
    monkeypatch.setattr(safe_worker_policy, "worker_config_snapshot", dict)
    return profile_home


def test_a_named_profile_worker_hands_the_opt_in_to_the_pass(board, monkeypatch):
    """Every named-profile completion started no pass: the worker could not read the data root's
    opt-in (``a managed worker cannot access config for another profile``). The pass reads it."""
    profile_home = _named_profile_worker(board, monkeypatch)
    calls = _spawns(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        (profile_home / "cache" / "scratch" / f"{tid}-base").mkdir()
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == [(tid, str(profile_home / "cache" / "scratch"), str(board / "hermes" / "installs"), True)]
    record = (profile_home / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert (f"lane close {tid}: pass requested as user service x.service, which reads the data root's "
            f"opt-in and orphan rules (by pid {os.getpid()})") in record
    assert "could not start" not in record


def test_a_named_profile_worker_starts_no_pass_only_when_nothing_can_be_left(board, monkeypatch):
    _named_profile_worker(board, monkeypatch)
    calls = _spawns(monkeypatch)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == []
    # Any install state may be an orphan by the data root's rules, which only the pass can read.
    _state(board / "hermes" / "installs", "aaaa", board / "hermes" / "cache" / "scratch" / "gone")
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="ang")
        assert kb.complete_task(conn, tid, summary="done")
    assert calls == [(tid, str(board / "hermes" / "profiles" / "ang" / "cache" / "scratch"),
                      str(board / "hermes" / "installs"), True)]


@pytest.mark.parametrize("opted_in", [True, False])
def test_a_pass_handed_the_opt_in_reads_it_before_taking_anything(tmp_path, opted_in):
    root = tmp_path / "hermes"
    scratch = root / "profiles" / "ang" / "cache" / "scratch"
    entry = scratch / f"{TASK}-base"
    entry.mkdir(parents=True)
    if opted_in:
        (root / "config.yaml").write_text("worktrees:\n  lane_close_cleanup: true\n", encoding="utf-8")
    lane.run(TASK, str(scratch), str(root / "installs"), "decide")
    record = (root / "profiles" / "ang" / "logs" / "scratch-prune.log").read_text(encoding="utf-8")
    assert entry.exists() is not opted_in
    assert (f"lane close {TASK}: removed" in record) is opted_in
    assert (f"lane close {TASK}: off ({root} has no worktrees.lane_close_cleanup)" in record) is not opted_in


def test_the_pass_finds_this_checkout_from_slash_whatever_this_processs_path_says(monkeypatch, tmp_path):
    """The pass runs with ``/`` as its cwd: a relative ``sys.path`` entry named ``/`` there, and a
    checkout reached through an editable install's hook was not found at all."""
    from hermes_cli._startup_fast import project_root_str

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lane.sys, "path", ["", ".", "rel/dir", "/abs/dir"])
    paths = lane._child_path()
    assert paths[0] == project_root_str() and (Path(paths[0]) / "hermes_cli" / "kanban_lane_close.py").is_file()
    assert paths[1:] == [str(tmp_path), str(tmp_path / "rel" / "dir"), "/abs/dir"]


def test_a_worker_whose_cwd_was_removed_still_builds_the_passs_path(monkeypatch, tmp_path):
    """A completing worker's cwd is its scratch workspace, which the completion's cleanup removes
    before the pass is scheduled: ``abspath`` of a relative entry then raised FileNotFoundError
    (``getcwd``) and no pass started. A relative entry names a directory that is gone; drop it."""
    from hermes_cli._startup_fast import project_root_str

    gone = tmp_path / "workspace"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    monkeypatch.setattr(lane.sys, "path", ["", ".", "rel/dir", "/abs/dir"])
    assert lane._child_path() == [project_root_str(), "/abs/dir"]
