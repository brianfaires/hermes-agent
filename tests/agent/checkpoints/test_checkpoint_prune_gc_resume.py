"""`hermes checkpoints prune` on a store whose ``git gc`` outruns its time bound.

On a ~800 MB store the 90 s gc bound expired: the first prune deleted the refs, freed nothing
and grew the store, and only a second prune that happened to be over the size cap reclaimed it.
A gc that does not finish must be resumed by the next prune, must not leave writers or temp packs
behind, and an explicit prune must be able to wait longer.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import pytest

import agent.checkpoints.manager as checkpoints
from agent.checkpoints import maintenance as checkpoint_maintenance
from agent.checkpoints.pruning import GC_PENDING_NAME, Pruner, PruneError
from hermes_constants import get_hermes_home
from tests.waiting import wait_until


@pytest.fixture
def stale_project(tmp_path):
    """A store holding one project with a large snapshot, its metadata aged past retention."""
    base = get_hermes_home() / "checkpoints"
    project = tmp_path / "project"
    project.mkdir()
    manager = checkpoints.CheckpointManager(enabled=True, max_total_size_mb=0)
    (project / "big.bin").write_bytes(os.urandom(1_500_000))
    assert manager.ensure_checkpoint(str(project), "big")
    store = checkpoints._store_path(base)
    meta = checkpoints._project_meta_path(store, checkpoints._project_hash(str(project)))
    state = json.loads(meta.read_text(encoding="utf-8"))
    state["last_touch"] = 1
    meta.write_text(json.dumps(state), encoding="utf-8")
    return base, store


def _prune(base, **kwargs):
    # max_total_size_mb=0: no size cap, so only the gc-pending marker can trigger a later gc.
    return checkpoint_maintenance.prune_checkpoints(
        retention_days=1, checkpoint_base=base, max_total_size_mb=0, **kwargs)


def test_unfinished_gc_is_resumed_by_the_next_prune(stale_project, monkeypatch):
    base, store = stale_project
    size_before = checkpoints._dir_size_bytes(store)
    original = checkpoint_maintenance._run_git

    def gc_times_out(args, *rest, **kwargs):
        if args[0] == "gc":
            return False, "", "git timed out after 90s: git gc --prune=now --quiet"
        return original(args, *rest, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(checkpoint_maintenance, "_run_git", gc_times_out)
        first = _prune(base)
    assert first["deleted_stale"] == 1
    assert first["errors"] == 1
    assert first["gc_pending"] == 1
    assert (store / GC_PENDING_NAME).exists()
    assert checkpoints._dir_size_bytes(store) > size_before - 1_000_000  # nothing reclaimed yet

    # The second prune deletes nothing and has no size cap: only the marker gets the gc run.
    second = _prune(base)
    assert second["deleted_stale"] == 0
    assert second["errors"] == 0
    assert second["gc_pending"] == 0
    assert not (store / GC_PENDING_NAME).exists()
    assert checkpoints._dir_size_bytes(store) < size_before - 1_000_000


def test_gc_timeout_reaches_git_and_defaults_stay_short(stale_project, monkeypatch):
    base, _ = stale_project
    seen = []
    original = checkpoint_maintenance._run_git

    def record_gc(args, *rest, **kwargs):
        if args[0] == "gc":
            seen.append((kwargs.get("timeout"), kwargs.get("kill_process_group")))
        return original(args, *rest, **kwargs)

    monkeypatch.setattr(checkpoint_maintenance, "_run_git", record_gc)
    assert _prune(base, gc_timeout=1234)["errors"] == 0
    assert seen == [(1234, True)]


@pytest.mark.parametrize(("gc_timeout", "expected"), [(None, checkpoints._GIT_TIMEOUT * 3), (0, None), (600, 600)])
def test_pruner_gc_timeout_semantics(tmp_path, gc_timeout, expected):
    calls = []

    def run_git(args, store, cwd, **kwargs):
        calls.append((args[0], kwargs.get("timeout")))
        return True, "", ""

    Pruner(run_git, tmp_path, str(tmp_path), checkpoints._GIT_TIMEOUT, lambda _: 0, "refs/hermes/",
           gc_timeout=gc_timeout).reclaim()
    assert ("gc", expected) in calls
    assert not (tmp_path / GC_PENDING_NAME).exists()


def test_failed_gc_removes_only_its_own_temp_packs_and_stays_pending(tmp_path):
    pack_dir = tmp_path / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    older = pack_dir / "tmp_pack_older"
    older.write_bytes(b"x")

    def run_git(args, store, cwd, **kwargs):
        if args[0] == "gc":
            (pack_dir / "tmp_pack_fromgc").write_bytes(b"half a pack")
            (pack_dir / ".tmp-123-pack-abc.pack").write_bytes(b"half a pack")
            return False, "", "git timed out after 90s"
        return True, "", ""

    pruner = Pruner(run_git, tmp_path, str(tmp_path), 30, lambda _: 0, "refs/hermes/")
    with pytest.raises(PruneError):
        pruner.reclaim()
    assert sorted(p.name for p in pack_dir.iterdir()) == ["tmp_pack_older"]
    assert pruner.gc_pending()


def test_interrupted_gc_also_removes_its_temp_packs(tmp_path):
    pack_dir = tmp_path / "objects" / "pack"
    pack_dir.mkdir(parents=True)

    def run_git(args, store, cwd, **kwargs):
        if args[0] == "gc":
            (pack_dir / "tmp_pack_fromgc").write_bytes(b"half a pack")
            raise KeyboardInterrupt
        return True, "", ""

    pruner = Pruner(run_git, tmp_path, str(tmp_path), 30, lambda _: 0, "refs/hermes/")
    with pytest.raises(KeyboardInterrupt):
        pruner.reclaim()
    assert list(pack_dir.iterdir()) == []
    assert pruner.gc_pending()


def test_real_gc_killed_by_its_timeout_leaves_no_debris_and_resumes(stale_project):
    """Real git, real kill: a gc stopped by its bound leaves the refs deleted, the store pending and
    no temp pack; the next prune with room to finish reclaims the space."""
    base, store = stale_project
    size_before = checkpoints._dir_size_bytes(store)
    first = _prune(base, gc_timeout=0.001)
    assert first["deleted_stale"] == 1
    assert first["gc_pending"] == 1
    from hermes_cli.gitlock import tmp_write_debris

    assert tmp_write_debris(store) == []
    second = _prune(base, gc_timeout=120)
    assert second["gc_pending"] == 0
    assert checkpoints._dir_size_bytes(store) < size_before - 1_000_000


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group probe")
def test_run_owned_timeout_kills_grandchildren(tmp_path):
    """``subprocess.run`` kills only its child; gc's repack/pack-objects kept writing."""
    pid_file = tmp_path / "grandchild.pid"
    script = f"sleep 60 & echo $! > {pid_file}.tmp && mv {pid_file}.tmp {pid_file}; wait"
    with pytest.raises(subprocess.TimeoutExpired):
        checkpoints._run_owned(["sh", "-c", script], timeout=3, capture_output=True, text=True)
    grandchild = int(wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(),
                                timeout=10, what="grandchild pid written"))

    def gone() -> bool:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return True
        return False

    try:
        wait_until(gone, timeout=10, what="grandchild of the timed-out command exits")
    except AssertionError:
        os.kill(grandchild, 9)
        raise


def test_cli_passes_gc_timeout_and_fails_while_gc_is_pending(monkeypatch, capsys):
    import hermes_cli.checkpoints as checkpoints_cli

    calls = []

    def fake_prune(**kwargs):
        calls.append(kwargs)
        return {"scanned": 1, "deleted_orphan": 0, "deleted_stale": 1, "errors": 1,
                "bytes_freed": 0, "gc_pending": 1}

    monkeypatch.setattr(checkpoint_maintenance, "prune_checkpoints", fake_prune)
    parser = argparse.ArgumentParser()
    checkpoints_cli.register_cli(parser)
    args = parser.parse_args(["prune", "--keep-orphans"])
    assert args.gc_timeout == checkpoints_cli.DEFAULT_GC_TIMEOUT_SECONDS
    assert checkpoints_cli.cmd_prune(args) == 1
    assert calls[0]["gc_timeout"] == 1800
    assert "Run `hermes checkpoints prune` again" in capsys.readouterr().out


def test_cli_gc_timeout_parses_zero_and_rejects_negative():
    import hermes_cli.checkpoints as checkpoints_cli

    parser = argparse.ArgumentParser()
    checkpoints_cli.register_cli(parser)
    assert parser.parse_args(["prune", "--gc-timeout", "0"]).gc_timeout == 0
    with pytest.raises(SystemExit):
        parser.parse_args(["prune", "--gc-timeout", "-1"])