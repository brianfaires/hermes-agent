"""Superseded dependency state: besides the live install, only the most recently used idle states
of existing checkouts are kept (``pm/install_states_superseded.py``). Anything in use -- install lock or lease
held, a running process on it, touched within the idle grace -- is never removed, and a lease its
dead holder left behind does not count as use."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pm import install_state_policy, install_states, install_states_superseded
from pm.environments import install_key
from pm.filesystem import lock_fd
from pm.install_states_superseded import collect_install_states, collect_superseded_install_states, superseded_install_states
from pm.paths import repo_root


def _state(installs: Path, key: str, checkout: Path, *, days: float) -> Path:
    checkout.mkdir(parents=True, exist_ok=True)
    state = installs / key
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(checkout), encoding="utf-8")
    (state / "environments" / "gen" / "venv").mkdir(parents=True)
    (state / "facts.json").write_text("{}", encoding="utf-8")
    _age(state, days)
    return state


def _age(state: Path, days: float) -> None:
    then = time.time() - days * 86400
    for path in sorted(state.rglob("*"), reverse=True) + [state]:
        os.utime(path, (then, then), follow_symlinks=False)


def _names(paths) -> list[str]:
    return sorted(p.name for p in paths)


@pytest.fixture
def installs(tmp_path):
    root = tmp_path / "home" / "installs"
    root.mkdir(parents=True)
    return root


def test_keeps_the_live_install_and_the_two_most_recently_used(tmp_path, installs):
    live = _state(installs, install_key(repo_root()), repo_root(), days=30)  # live, however old
    for days, key in ((1, "aaaa"), (2, "bbbb"), (3, "cccc"), (4, "dddd"), (9, "eeee")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    fresh = _state(installs, "ffff", tmp_path / "trees" / "ffff", days=0)  # being built: in grace

    assert _names(superseded_install_states(installs)) == ["cccc", "dddd", "eeee"]
    assert _names(collect_install_states(installs)) == ["cccc", "dddd", "eeee"]
    assert _names(installs.iterdir()) == sorted(["aaaa", "bbbb", live.name, fresh.name])


def test_held_lease_or_install_lock_is_kept_and_kept_states_are_still_the_most_recent(tmp_path, installs):
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    leased = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=5)
    locked = _state(installs, "dddd", tmp_path / "trees" / "dddd", days=6)
    lease_dir = leased / "leases" / "environments" / "gen"
    lease_dir.mkdir(parents=True)
    fds = [os.open(lease_dir / "reader", os.O_CREAT | os.O_RDWR, 0o600),
           os.open(locked / ".install.lock", os.O_CREAT | os.O_RDWR, 0o600)]
    assert all(lock_fd(fd, wait=False) for fd in fds)
    _age(leased, 5)
    _age(locked, 6)
    try:
        assert collect_superseded_install_states(installs) == []
        assert leased.is_dir() and locked.is_dir()
    finally:
        for fd in fds:
            os.close(fd)
    # Holders gone: both go on the next pass, the two most recent stay.
    assert _names(collect_superseded_install_states(installs)) == ["cccc", "dddd"]
    assert _names(installs.iterdir()) == ["aaaa", "bbbb"]


def test_lease_left_by_a_dead_holder_does_not_keep_a_state(tmp_path, installs):
    """Leases are kernel locks: a lease file whose holder crashed (no atexit unlink) is unlocked,
    so it expires with that process instead of pinning the state forever."""
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    stale = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    for lease_dir in (stale / "leases" / "pm-runtime" / "gen",
                      stale / "pm-runtime" / "generations" / "gen" / ".leases"):
        lease_dir.mkdir(parents=True)
        fd = os.open(lease_dir / "crashed-reader", os.O_CREAT | os.O_RDWR, 0o600)
        assert lock_fd(fd, wait=False)
        os.close(fd)  # the holder died: the kernel dropped its lock, the file stayed
    _age(stale, 10)

    assert collect_superseded_install_states(installs) == [stale]
    assert not stale.exists()


@pytest.mark.skipif(not Path("/proc/self/maps").is_file(), reason="process scan reads Linux /proc")
def test_state_a_running_process_uses_is_kept(tmp_path, installs):
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    used = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                             cwd=used / "environments", stdin=subprocess.PIPE)
    try:
        assert superseded_install_states(installs) == []
        assert collect_superseded_install_states(installs) == [] and used.is_dir()
    finally:
        child.communicate(b"")
    assert collect_superseded_install_states(installs) == [used]


@pytest.mark.skipif(not Path("/proc/self/maps").is_file(), reason="process scan reads Linux /proc")
def test_state_reached_only_through_a_process_environment_is_kept(tmp_path, installs):
    """A test runner between its children maps nothing from the state: it reaches it through
    PATH / VIRTUAL_ENV only."""
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    used = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    # Only an environment entry names the state, the state dir itself, followed by a colon.
    env = {**os.environ, "PYTHONPATH": f"{used}:{tmp_path}"}
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                             cwd=tmp_path, env=env, stdin=subprocess.PIPE)
    try:
        assert collect_superseded_install_states(installs) == [] and used.is_dir()
    finally:
        child.communicate(b"")
    assert collect_superseded_install_states(installs) == [used]


def test_process_starting_on_a_listed_state_keeps_it(tmp_path, installs, monkeypatch):
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    started = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    idle = _state(installs, "dddd", tmp_path / "trees" / "dddd", days=11)
    listed = superseded_install_states(installs)
    assert listed == [started, idle]
    monkeypatch.setattr(install_states_superseded, "superseded_install_states", lambda installs: listed)
    monkeypatch.setattr(install_state_policy, "_states_held_by_processes", lambda installs: {"cccc"})
    assert collect_superseded_install_states(installs) == [idle]
    assert started.is_dir()


def test_held_pm_runtime_prepare_lock_keeps_a_state(tmp_path, installs):
    """PM runtime leases are taken under the runtime's prepare lock, not the install lock."""
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    preparing = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    (preparing / "pm-runtime").mkdir()
    fd = os.open(preparing / "pm-runtime" / ".prepare.lock", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    _age(preparing, 10)
    try:
        assert collect_superseded_install_states(installs) == [] and preparing.is_dir()
    finally:
        os.close(fd)
    assert collect_superseded_install_states(installs) == [preparing]


def test_state_of_a_missing_checkout_is_left_to_the_orphan_collector(tmp_path, installs):
    """A checkout this process cannot see may sit behind a mount boundary: the orphan collector
    keeps its state for the retention period, so the superseded one must not take it sooner."""
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    unseen = _state(installs, "cccc", tmp_path / "unmounted" / "checkout", days=5)
    shutil.rmtree(tmp_path / "unmounted")
    _age(unseen, 5)
    assert collect_install_states(installs) == []
    assert unseen.is_dir()


@pytest.mark.parametrize("layout", ["absolute", "relative", "main"])
def test_git_use_of_a_tree_counts_as_recent_use(tmp_path, installs, layout):
    """A worktree whose tests run from its existing state records no sync or launch; its git
    index moving (commits, adds, status refreshes) still marks it as in use."""
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    tree = tmp_path / "trees" / "cccc"
    git_dir = tree / ".git" if layout == "main" else tmp_path / "trees" / "common" / "worktrees" / "cccc"
    git_dir.mkdir(parents=True)
    (git_dir / "index").write_bytes(b"")
    two_hours_ago = time.time() - 2 * 3600
    os.utime(git_dir / "index", (two_hours_ago, two_hours_ago))
    if layout != "main":
        pointer = git_dir if layout == "absolute" else Path("..") / "common" / "worktrees" / "cccc"
        (tree / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")

    assert _names(superseded_install_states(installs)) == ["bbbb"]


def test_state_synced_after_listing_is_kept(tmp_path, installs, monkeypatch):
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    synced = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)
    idle = _state(installs, "dddd", tmp_path / "trees" / "dddd", days=11)
    real_lock = install_states._install_lock

    def sync_while_listed(state):
        if state == synced:
            os.utime(synced / "facts.json")  # a sync rewrote facts since the candidates were listed
        return real_lock(state)

    monkeypatch.setattr(install_states, "_install_lock", sync_while_listed)
    assert collect_superseded_install_states(installs) == [idle]
    assert synced.is_dir()


@pytest.mark.parametrize(("keep", "expected"), [(0, []), (1, ["bbbb", "cccc"]), (None, ["cccc"])])
def test_keep_recent_comes_from_the_root_config(tmp_path, installs, keep, expected):
    if keep is not None:
        (installs.parent / "config.yaml").write_text(
            f"worktrees:\n  install_state_keep_recent: {keep}\n", encoding="utf-8")
    for days, key in ((1, "aaaa"), (2, "bbbb"), (3, "cccc")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    assert _names(superseded_install_states(installs)) == expected


@pytest.mark.skipif(shutil.which("gio") is None, reason="needs gio")
def test_superseded_state_goes_to_the_trash_where_gio_exists(tmp_path, installs, monkeypatch):
    data = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setattr(install_states, "_trash_command", lambda: [shutil.which("gio")])
    for days, key in ((1, "aaaa"), (2, "bbbb")):
        _state(installs, key, tmp_path / "trees" / key, days=days)
    old = _state(installs, "cccc", tmp_path / "trees" / "cccc", days=10)

    assert collect_superseded_install_states(installs) == [old]
    assert not old.exists()
    trashed = data / "Trash" / "files" / "cccc"
    assert (trashed / "inputs" / ".project-root").read_text(encoding="utf-8") == str(tmp_path / "trees" / "cccc")


def test_gc_trashes_superseded_states_through_gio_and_never_deletes_them(tmp_path, installs, monkeypatch):
    """What ``pm gc`` and the startup prune run: live + the 2 most recent idle states stay, every
    other one leaves through ``gio trash`` (stood in for here), with nothing deleted outright."""
    trash = tmp_path / "trash"
    trash.mkdir()
    calls = []
    real_run = subprocess.run

    def gio(argv, **kwargs):
        if argv[0] != "gio":
            return real_run(argv, **kwargs)
        calls.append(argv)
        Path(argv[2]).rename(trash / Path(argv[2]).name)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def no_delete(*_args, **_kwargs):
        raise AssertionError("a reclaimed state was deleted instead of trashed")

    monkeypatch.setattr(install_states, "_trash_command", lambda: ["gio"])
    monkeypatch.setattr(install_state_policy.subprocess, "run", gio)
    monkeypatch.setattr(install_states.shutil, "rmtree", no_delete)
    live = _state(installs, install_key(repo_root()), repo_root(), days=30)
    for days, key in ((1, "aaaa"), (2, "bbbb"), (3, "cccc"), (9, "dddd")):
        _state(installs, key, tmp_path / "trees" / key, days=days)

    assert _names(collect_install_states(installs)) == ["cccc", "dddd"]
    assert sorted(calls) == [["gio", "trash", str(installs / key)] for key in ("cccc", "dddd")]
    assert _names(installs.iterdir()) == sorted(["aaaa", "bbbb", live.name])
    assert _names(trash.iterdir()) == ["cccc", "dddd"]
