"""Dependency state of a deleted checkout is reclaimed; state anything live could still read, or
whose checkout this process merely cannot see, is kept (``pm/install_states.py``)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pm.environments
import pytest
from hermes_cli.worktree_ops import _prune_stale_worktrees
from pm.filesystem import lock_fd
from pm.install_states import collect_orphan_install_states, orphan_install_states


def _state(installs, key, project_root):
    state = installs / key
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(project_root), encoding="utf-8")
    (state / "environments" / "gen" / "venv").mkdir(parents=True)
    return state


def test_startup_prune_reclaims_only_provably_deleted_checkouts(tmp_path, monkeypatch):
    installs = tmp_path / "home" / "installs"
    repo = tmp_path / "repo"
    (repo / ".worktrees").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    live_root = tmp_path / "home" / "hermes-agent"
    live_root.mkdir(parents=True)
    live = _state(installs, "aaaa", live_root)
    gone_scratch = _state(installs, "bbbb", tmp_path / "home" / "cache" / "scratch" / "clone")
    gone_worktree = _state(installs, "cccc", repo / ".worktrees" / "removed-by-hand")
    # Pre-record state (no .project-root) has no evidence either way: never touched.
    unknown = installs / "dddd"
    (unknown / "environments").mkdir(parents=True)
    # A data root shared across a mount boundary records checkouts this process cannot see:
    # a host install from inside a container, a container install from the host.
    host_install = _state(installs, "eeee", tmp_path / "other-host-home" / ".hermes" / "hermes-agent")
    container_install = _state(installs, "ffff", tmp_path / "opt-hermes")

    assert orphan_install_states(installs) == [gone_scratch, gone_worktree]
    monkeypatch.setattr(pm.environments, "installs_root", lambda: installs)
    # No tree under .worktrees/ is old enough to prune: the reclaim must still run.
    _prune_stale_worktrees(str(repo))
    assert not gone_scratch.exists() and not gone_worktree.exists()
    assert all(p.is_dir() for p in (live, unknown, host_install, container_install))


def test_held_orphan_is_kept(tmp_path):
    installs = tmp_path / "installs"
    locked = _state(installs, "dddd", tmp_path / "gone-a")
    leased = _state(installs, "eeee", tmp_path / "gone-b")
    runtime = _state(installs, "ffff", tmp_path / "gone-c")

    fds = [os.open(locked / ".install.lock", os.O_CREAT | os.O_RDWR, 0o600)]
    for lease_dir in (leased / "environments" / "gen" / ".leases",
                      runtime / "pm-runtime" / "generations" / "gen" / ".leases"):
        lease_dir.mkdir(parents=True)
        fds.append(os.open(lease_dir / "reader", os.O_CREAT | os.O_RDWR, 0o600))
    assert all(lock_fd(fd, wait=False) for fd in fds)
    try:
        assert collect_orphan_install_states(installs) == []
        assert locked.is_dir() and leased.is_dir() and runtime.is_dir()
    finally:
        for fd in fds:
            os.close(fd)
    # Locks released (owner exited): all are reclaimed on the next pass.
    assert sorted(p.name for p in collect_orphan_install_states(installs)) == ["dddd", "eeee", "ffff"]


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores directory modes")
def test_partly_removed_orphan_keeps_its_record_until_retried(tmp_path):
    installs = tmp_path / "installs"
    state = _state(installs, "aaaa", tmp_path / "gone")
    stuck = state / "stuck"  # outside environments/, whose folders the collector unlocks itself
    stuck.mkdir()
    (stuck / "file").write_text("", encoding="utf-8")
    stuck.chmod(0o500)  # its entries cannot be unlinked: the removal stops part-way
    try:
        assert collect_orphan_install_states(installs) == []
        assert orphan_install_states(installs) == [state]
    finally:
        stuck.chmod(0o700)
    assert collect_orphan_install_states(installs) == [state] and not state.exists()


def test_unprovable_missing_checkout_is_reclaimed_once_unused_past_retention(tmp_path):
    installs = tmp_path / "home" / "installs"
    present_root = tmp_path / "review" / "present"
    present_root.mkdir(parents=True)
    fresh = _state(installs, "aaaa", tmp_path / "review" / "fresh")
    idle = _state(installs, "bbbb", tmp_path / "review" / "idle")
    leased = _state(installs, "cccc", tmp_path / "review" / "leased")
    present = _state(installs, "dddd", present_root)
    lease_dir = leased / "environments" / "gen" / ".leases"
    lease_dir.mkdir()
    fd = os.open(lease_dir / "reader", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    month_ago = time.time() - 30 * 86400
    for state in (idle, leased, present):
        for path in sorted(state.rglob("*"), reverse=True) + [state]:
            os.utime(path, (month_ago, month_ago), follow_symlinks=False)
    try:
        assert collect_orphan_install_states(installs) == [idle]
    finally:
        os.close(fd)
    assert all(p.is_dir() for p in (fresh, leased, present)) and not idle.exists()


@pytest.mark.parametrize(("days", "reclaimed"), [(0, False), (1, True), (None, False)])
def test_retention_days_from_config_yaml_decides_reclaim(tmp_path, days, reclaimed):
    """0 keeps an unprovable state forever; a custom value moves the cutoff (2 days idle: kept
    under the 14-day default, reclaimed under 1)."""
    if days is not None:
        (tmp_path / "home").mkdir()
        (tmp_path / "home" / "config.yaml").write_text(
            f"worktrees:\n  install_state_retention_days: {days}\n", encoding="utf-8")
    installs = tmp_path / "home" / "installs"
    state = _state(installs, "aaaa", tmp_path / "review" / "gone")
    two_days_ago = time.time() - 2 * 86400
    for path in sorted(state.rglob("*"), reverse=True) + [state]:
        os.utime(path, (two_days_ago, two_days_ago), follow_symlinks=False)
    assert (collect_orphan_install_states(installs) == [state]) is reclaimed
    assert state.exists() is not reclaimed


def _age(state, days):
    then = time.time() - days * 86400
    for path in sorted(state.rglob("*"), reverse=True) + [state]:
        os.utime(path, (then, then), follow_symlinks=False)


@pytest.mark.parametrize(("root_days", "profile_days", "reclaimed"), [(0, None, False), (None, 0, True)])
def test_retention_comes_from_the_store_owner_not_the_active_profile(tmp_path, root_days, profile_days, reclaimed):
    """Every profile of a root shares ``<root>/installs``: the root's setting decides for all of
    them, whichever profile runs the collection."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    root = tmp_path / ".hermes"
    named = root / "profiles" / "work"
    named.mkdir(parents=True)
    for home, days in ((root, root_days), (named, profile_days)):
        if days is not None:
            (home / "config.yaml").write_text(
                f"worktrees:\n  install_state_retention_days: {days}\n", encoding="utf-8")
    token = set_hermes_home_override(named)
    try:
        installs = pm.environments.installs_root()
        assert installs == root / "installs"
        state = _state(installs, "aaaa", tmp_path / "unmounted" / "checkout")
        _age(state, 30)
        assert (collect_orphan_install_states(installs) == [state]) is reclaimed
    finally:
        reset_hermes_home_override(token)
    assert state.exists() is not reclaimed


_RUNTIME_WITHOUT_DOTENV = """
import sys
sys.modules["dotenv"] = None  # PM's isolated runtime does not ship python-dotenv
sys.path.insert(0, sys.argv[1])
import pm.environments, pm.install_states, pm.install_states_superseded
pm.install_states._trash_command = lambda: None
print(len(pm.install_states_superseded.collect_install_states(pm.environments.installs_root())))
"""


@pytest.mark.parametrize(("root_days", "reclaimed"), [(0, False), (1, True)])
def test_named_profile_reads_the_root_setting_without_dotenv(tmp_path, root_days, reclaimed):
    """`hermes pm gc` from a named profile, in PM's runtime: reading the root's setting must not
    build the root's secret scope (its ``.env`` parse needs dotenv), and the setting still applies."""
    root = tmp_path / ".hermes"
    named = root / "profiles" / "work"
    named.mkdir(parents=True)
    (named / ".env").write_text("WORK_TOKEN=placeholder\n", encoding="utf-8")
    (root / ".env").write_text("ROOT_TOKEN=placeholder\n", encoding="utf-8")
    (root / "config.yaml").write_text(
        f"worktrees:\n  install_state_retention_days: {root_days}\n", encoding="utf-8")
    state = _state(root / "installs", "aaaa", tmp_path / "unmounted" / "checkout")
    _age(state, 30)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update(HOME=str(tmp_path), HERMES_HOME=str(named))
    result = subprocess.run([sys.executable, "-I", "-c", _RUNTIME_WITHOUT_DOTENV, str(Path(__file__).parents[2])],
                            env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ("1" if reclaimed else "0")
    assert state.exists() is not reclaimed


def test_symlinked_installs_reads_retention_from_the_home_not_the_link_target(tmp_path):
    """``installs/`` moved to another disk via a symlink: the opt-out in the home's config still
    applies, and the link target's parent is not turned into a Hermes home."""
    root = tmp_path / "home"
    root.mkdir()
    (root / "config.yaml").write_text("worktrees:\n  install_state_retention_days: 0\n", encoding="utf-8")
    target = tmp_path / "bigdisk" / "installs"
    target.mkdir(parents=True)
    (root / "installs").symlink_to(target, target_is_directory=True)
    state = _state(root / "installs", "aaaa", tmp_path / "unmounted" / "checkout")
    _age(state, 30)
    assert collect_orphan_install_states(root / "installs") == []
    assert state.exists() and sorted(p.name for p in target.parent.iterdir()) == ["installs"]


def test_state_used_while_another_orphan_is_removed_is_kept(tmp_path, monkeypatch):
    """Candidates are listed before any removal starts; a state launched (lease taken and
    released) while an earlier, large orphan is still being removed is back in use."""
    import pm.install_states
    from hermes_cli.runtime_state import lease_directory

    installs = tmp_path / "home" / "installs"
    deleted = _state(installs, "aaaa", tmp_path / "home" / "cache" / "scratch" / "gone")
    used = _state(installs, "bbbb", tmp_path / "unmounted" / "checkout")
    (used / "environments" / "gen" / ".lease-managed").touch()
    _age(used, 30)
    rmtree = pm.install_states.shutil.rmtree

    def remove_then_launch(path, *args, **kwargs):
        if path == deleted / "environments":
            release = lease_directory(used / "environments" / "gen")
            release()
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(pm.install_states.shutil, "rmtree", remove_then_launch)
    assert collect_orphan_install_states(installs) == [deleted]
    assert (used / "environments" / "gen" / "venv").is_dir()


def test_configured_checkout_roots_make_a_missing_checkout_provably_deleted(tmp_path):
    """A worktree root outside the data root (``install_state_checkout_roots``): a checkout missing
    from one that exists goes at once, without waiting out the retention period."""
    root = tmp_path / "home"
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    root.mkdir()
    (root / "config.yaml").write_text(
        "worktrees:\n  install_state_checkout_roots:\n"
        f"    - {worktrees}\n    - {tmp_path / 'unmounted'}\n    - relative/trees\n    - 7\n    - /\n",
        encoding="utf-8")
    installs = root / "installs"
    removed = _state(installs, "aaaa", worktrees / "lane-a")
    nested = _state(installs, "bbbb", worktrees / "group" / "lane-b")
    unmounted = _state(installs, "cccc", tmp_path / "unmounted" / "lane-c")  # root missing: not proof
    elsewhere = _state(installs, "dddd", tmp_path / "review" / "lane-d")  # never configured
    relative = _state(installs, "eeee", Path("relative") / "trees" / "lane-e")
    (worktrees / "lane-f").mkdir()
    present = _state(installs, "ffff", worktrees / "lane-f")  # still there: never an orphan
    rooted = _state(installs, "gggg", tmp_path.anchor + "no-such-checkout-t2860aef0")  # "/" is ignored
    assert orphan_install_states(installs) == [removed, nested]
    assert collect_orphan_install_states(installs) == [removed, nested]
    assert all(p.is_dir() for p in (unmounted, elsewhere, relative, present, rooted))


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores directory modes")
def test_a_checkout_that_cannot_be_statted_is_not_missing(tmp_path):
    """EACCES (or a stale mount) is not absence: the state of a checkout behind it stays."""
    worktrees = tmp_path / "worktrees"
    (worktrees / "locked" / "lane").mkdir(parents=True)
    root = tmp_path / "home"
    root.mkdir()
    (root / "config.yaml").write_text(f"worktrees:\n  install_state_checkout_roots: [{worktrees}]\n",
                                      encoding="utf-8")
    state = _state(root / "installs", "aaaa", worktrees / "locked" / "lane")
    (worktrees / "locked").chmod(0o000)
    try:
        assert collect_orphan_install_states(root / "installs") == []
    finally:
        (worktrees / "locked").chmod(0o700)
    assert state.is_dir()


@pytest.mark.parametrize(("setting", "reclaimed"), [(None, False), ("true", False), ("false", True)])
def test_install_state_trash_false_deletes_where_gio_exists(tmp_path, monkeypatch, setting, reclaimed):
    """With the trash on, gio decides (here a trash that refuses); ``false`` never asks it."""
    import pm.install_states

    root = tmp_path / "home"
    root.mkdir()
    if setting is not None:
        (root / "config.yaml").write_text(f"worktrees:\n  install_state_trash: {setting}\n", encoding="utf-8")
    monkeypatch.setattr(pm.install_states, "_trash_command", lambda: ["false"])
    state = _state(root / "installs", "aaaa", root / "cache" / "scratch" / "gone")
    assert (collect_orphan_install_states(root / "installs") == [state]) is reclaimed
    assert state.exists() is not reclaimed
