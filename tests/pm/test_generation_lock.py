"""A finished dependency generation refuses new packages, and every path that removes one still can.

Only folders are locked: package files are hard links into uv's cache and into other environments.
"""
import argparse
import os
import shutil
import stat
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_lane_close, kanban_ops, runtime_state, uninstall
from hermes_cli.data_cleanup import DataRemovalPlan, remove_data
from hermes_cli.runtime_state import collect_generations
from hermes_constants_scratch import prune_idle_entries
from pm import environments, filesystem, install_states, packages
from pm.environments import INCOMPLETE_GENERATION_MARKER, mark_generation
from pm.install_states import collect_orphan_install_states
from scripts.run_tests_parallel import _rmtree_force

pytestmark = [
    pytest.mark.platforms("posix"),
    pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores directory modes"),
]

SITE = Path("lib") / "python3.14" / "site-packages"


def _install(venv: Path) -> Path:
    """What uv leaves: a package whose file other trees share."""
    package = venv / SITE / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    return package


def _finished(generation: Path) -> Path:
    generation.mkdir(parents=True)
    mark_generation(generation, complete=False)
    _install(generation / "venv")
    mark_generation(generation, complete=True)
    assert not os.access(generation / "venv" / SITE, os.W_OK)
    return generation


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A project whose builds run the real ``Venv.apply`` around a stand-in for uv."""
    project, state = tmp_path / "project", tmp_path / "state"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "core"\nversion = "0.1.0"\n', encoding="utf-8")
    (project / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    monkeypatch.setattr(environments, "install_state_dir", lambda _p: state)
    monkeypatch.setattr(runtime_state, "install_state_dir", lambda _p: state)
    monkeypatch.setattr("pm.native_build.source_build_environment", lambda _p: None)
    monkeypatch.setattr("pm.plugins_state.enabled_plugins_ordered", lambda **kw: {})
    monkeypatch.setattr("pm.workspace.lock_and_sync", lambda *a, root, **kw: root.mkdir(parents=True))

    class _Env:
        python = Path("python")

        def __init__(self, venv):
            self.venv = venv

        def create(self):
            _install(self.venv)

        def check(self, _lock):
            (self.venv / "checked").touch()  # the build itself may write until it is finished

    monkeypatch.setattr("pm.environment.managed_environment", lambda venv, **kw: _Env(venv))
    return project, state


def test_built_environment_refuses_installs_and_leaves_shared_files_alone(install):
    project, _state = install
    venv = packages.Venv(project).apply([], plugin_dirs=[])["environment"]

    with pytest.raises(PermissionError):
        (venv / SITE / "other").mkdir()
    with pytest.raises(PermissionError):
        (venv / SITE / "pkg" / "__init__.py").unlink()
    with pytest.raises(PermissionError):
        (venv / "bin").mkdir()
    assert (venv / SITE / "pkg" / "__init__.py").stat().st_mode & stat.S_IWUSR
    # The next build goes beside it.
    assert packages.Venv(project).apply([], plugin_dirs=[])["environment"].is_dir()


def test_build_interrupted_while_locking_leaves_nothing_behind(install, monkeypatch):
    project, state = install
    real_chmod, calls = os.chmod, []

    def interrupted(path, mode, **kwargs):
        real_chmod(path, mode, **kwargs)
        calls.append(path)
        if len(calls) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(filesystem.os, "chmod", interrupted)
    with pytest.raises(KeyboardInterrupt):
        packages.Venv(project).apply([], plugin_dirs=[])
    assert list((state / "environments").iterdir()) == []


def test_filesystem_that_refuses_modes_does_not_fail_the_build(install, monkeypatch, caplog):
    project, _state = install

    def refused(*_args, **_kwargs):
        raise PermissionError("modes are fixed on this mount")

    monkeypatch.setattr(filesystem.os, "chmod", refused)
    assert packages.Venv(project).apply([], plugin_dirs=[])["environment"].is_dir()
    assert "modes are fixed on this mount" in caplog.text


@pytest.mark.parametrize("interrupted", [False, True])
def test_collector_removes_a_locked_generation_and_keeps_the_selected_one_locked(install, monkeypatch, interrupted):
    project, state = install
    selected, old = (_finished(state / "environments" / name) for name in ("selected", "old"))
    if interrupted:  # killed after the lock, before the build was recorded as finished
        (old / INCOMPLETE_GENERATION_MARKER).touch()
    monkeypatch.setattr(environments, "selected_venv", lambda _p: selected / "venv")

    assert collect_generations(project, min_age_seconds=0) == [old]
    assert not old.exists()
    assert not os.access(selected / "venv" / SITE, os.W_OK)


@pytest.mark.parametrize("trash", [False, True])
def test_deleted_checkouts_locked_state_is_removed_or_trashed_in_a_deletable_form(tmp_path, monkeypatch, trash):
    root, bin_ = tmp_path / "home", tmp_path / "trash"
    state = root / "installs" / "aaaa"
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(root / "gone"), encoding="utf-8")
    _finished(state / "environments" / "gen")
    move = f"import shutil, sys; shutil.move(sys.argv[2], {str(bin_)!r})"
    monkeypatch.setattr(install_states, "_trash_command", lambda: [sys.executable, "-c", move] if trash else None)

    assert collect_orphan_install_states(root / "installs") == [state]
    assert not state.exists()
    if trash:
        shutil.rmtree(bin_)  # emptying the trash knows nothing of the lock


def test_uninstall_removes_a_home_holding_a_locked_environment(tmp_path):
    home = tmp_path / "home"
    _finished(home / "installs" / "aaaa" / "environments" / "gen")
    assert uninstall._rmtree_step(home) is True


def _prune(scratch):
    prune_idle_entries(scratch, 0, frozenset())


def _close_lane(scratch):
    kanban_lane_close.remove_lane_scratch(scratch, "t_0123abcd")


def _end_test_run(scratch):
    _rmtree_force(str(scratch / "t_0123abcd-home"))


@pytest.mark.parametrize("clean", [_prune, _close_lane, _end_test_run])
def test_throwaway_home_holding_a_locked_environment_is_removed(tmp_path, clean):
    home = tmp_path / "scratch" / "t_0123abcd-home"
    _finished(home / "installs" / "aaaa" / "environments" / "gen")
    old = time.time() - 60
    for path in (*home.rglob("*"), home):
        os.utime(path, (old, old))
    clean(home.parent)
    assert not home.exists()


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    return tmp_path / "hermes"


def test_kanban_gc_removes_a_workspace_holding_a_locked_environment(kanban_home):
    with kbc.connect_closing() as conn:
        task = kb.create_task(conn, title="archived with workspace")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='archived', workspace_kind='scratch' WHERE id=?", (task,))
    workspace = kb.workspaces_root() / task
    _finished(workspace / "home" / "installs" / "aaaa" / "environments" / "gen")
    assert kanban_ops._cmd_gc(argparse.Namespace(event_retention_days=30, log_retention_days=30)) == 0
    assert not workspace.exists()


def test_board_delete_removes_a_workspace_holding_a_locked_environment(kanban_home):
    kb.create_board("doomed")
    board = kb.board_dir("doomed")
    _finished(board / "workspaces" / "t_1" / "home" / "installs" / "aaaa" / "environments" / "gen")
    kb.remove_board("doomed", archive=False)
    assert not board.exists()


def test_data_uninstall_removes_a_workspace_holding_a_locked_environment(tmp_path):
    home = tmp_path / "home"
    data = home / "kanban"
    _finished(data / "workspaces" / "t_1" / "home" / "installs" / "aaaa" / "environments" / "gen")
    assert remove_data(DataRemovalPlan(home, (data,), ())) == ([data], [])


def test_unlocking_never_follows_a_link_out_of_the_tree(tmp_path):
    outside, tree = tmp_path / "outside", tmp_path / "tree"
    outside.mkdir()
    tree.mkdir()
    (tree / "link").symlink_to(outside, target_is_directory=True)
    outside.chmod(0o555)
    try:
        filesystem.unlock_tree(tree)
        filesystem.unlock_tree(tree / "link")
        assert not os.access(outside, os.W_OK)
    finally:
        outside.chmod(0o755)
