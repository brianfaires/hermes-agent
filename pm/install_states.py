"""Reclaim per-checkout dependency state whose checkout is gone.

Dependency state lives under ``<home>/installs/<install_key>`` where the key hashes the
checkout path (:func:`pm.environments.install_key`). Every ``hermes -w`` worktree, review tree
or scratch clone that boots the agent therefore commits a full environment (venv, test venv,
PM runtime, ~200 MB each), and nothing removed it when the tree was deleted: one developer
host carried 402 such orphans (80 GB) after a fortnight of worktree campaigns.

The state dir records the checkout it belongs to in ``inputs/.project-root`` (written by
:func:`pm.environments.record_activation_inputs`). A missing path alone does not prove the
checkout is gone: a data root shared with a container (``-v ~/.hermes:/opt/data``) or an
unmounted volume records paths this process cannot see. So a dir is an orphan only when its
checkout sat where this process can see that it was deleted -- under the data root that owns
``installs/`` (scratch clones, the runtime checkout) or directly in a ``.worktrees/`` dir that
still exists. Removal still fails closed on anything a live process could hold: the install
lock, or a dependency / PM runtime generation lease.

A checkout elsewhere (``~/.cache/review-1/head``, a scratch clone outside the data root) can never
be proved deleted, so its missing checkout alone would keep the state forever. It is reclaimed
once the state has also gone unused for ``worktrees.install_state_retention_days``: every sync
recreates ``inputs/`` and every launch takes a generation lease (moving its
dir under ``leases/``), so a checkout that still exists behind a mount boundary and is used at all
keeps its state. One unused for longer is rebuilt by ``hermes pm repair`` / the next activation.

Fork: ``pm.install_state_policy`` adds the operator's checkout roots, trash and running-process
rules; ``pm.install_states_superseded`` also reclaims idle states of checkouts that still exist.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from pm.filesystem import long_root, unlock_tree
from pm.install_state_policy import (
    _checkout_roots, _held_by_a_process, _missing, _store_setting, _trash, _trash_command, _trash_enabled,
)

logger = logging.getLogger(__name__)


def _provably_deleted(root: Path, data_root: Path, checkout_roots: tuple[Path, ...] = ()) -> bool:
    if not _missing(root):
        return False
    return (root.is_relative_to(data_root) or (root.parent.name == ".worktrees" and root.parent.is_dir())
            or any(root != base and root.is_relative_to(base) for base in checkout_roots))


def _last_used(state: Path) -> float:
    """Newest mtime among what a sync (``inputs/`` is recreated, ``facts.json`` rewritten) or a
    launch (a generation's lease dir, under ``leases/`` or an earlier release's ``.leases``)
    moves. Not the state dir itself: a part-way removal moves it, and that must not restart the
    clock for the retry."""
    paths = [state / "inputs", state / "facts.json", *state.glob("leases/*/*")]
    for generations in (state / "environments", state / "pm-runtime" / "generations"):
        if generations.is_dir():
            paths += [generation / ".leases" for generation in generations.iterdir()]
    mtimes = [0.0]
    for path in paths:
        with contextlib.suppress(OSError):
            mtimes.append(path.lstat().st_mtime)
    return max(mtimes)


def _retention_seconds(data_root: Path) -> float | None:
    days = _store_setting(data_root, "install_state_retention_days", 14)
    return days * 86400 if isinstance(days, (int, float)) and days > 0 else None


def _is_orphan(state: Path, data_root: Path, retention: float | None,
               checkout_roots: tuple[Path, ...] = ()) -> bool:
    record = state / "inputs" / ".project-root"
    if not state.is_dir() or not record.is_file():
        return False
    try:
        root = record.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return False
    if not root or not _missing(Path(root)):
        return False
    return _provably_deleted(Path(root), data_root, checkout_roots) or (
        retention is not None and time.time() - _last_used(state) > retention)


def orphan_install_states(installs: Path) -> list[Path]:
    """State dirs whose recorded checkout is provably deleted, or missing and unused past the
    retention period. Dirs without a record, and dirs whose checkout exists, are left alone."""
    if not installs.is_dir():
        return []
    data_root = installs.resolve().parent
    retention, roots = _retention_seconds(installs.parent), _checkout_roots(installs.parent)
    return [state for state in sorted(installs.iterdir()) if _is_orphan(state, data_root, retention, roots)]


@contextlib.contextmanager
def _install_lock(state: Path):
    """Hold the state's install lock (``runtime_lock``'s) and, where it has a PM runtime, that
    runtime's prepare lock (PM runtime leases are taken under it, not the install lock) without
    waiting: yields False while another process holds either, or one cannot even be opened."""
    from hermes_cli.runtime_state import install_lock_paths
    from pm.filesystem import moved_lock

    locks = [install_lock_paths(state)]
    # pm.runtime._prepare_lock. Not on Windows: a held file inside pm-runtime/ cannot be deleted.
    if os.name != "nt" and (state / "pm-runtime").is_dir():
        locks.append((state / "pm-runtime" / ".prepare.lock", state / "locks" / "prepare.lock"))
    with contextlib.ExitStack() as stack:
        held = True
        for old, new in locks:
            try:
                held = held and stack.enter_context(moved_lock(old, new, timeout=0))
            except OSError:
                held = False
        yield held


def _leased(state: Path) -> bool:
    """True while a generation lease (dependency env or PM runtime) is held."""
    from hermes_cli.runtime_state import leases_held

    for generations in (state / "environments", state / "pm-runtime" / "generations"):
        if generations.is_dir():
            for generation in generations.iterdir():
                if generation.is_dir() and leases_held(generation):
                    return True
    return False


_KEPT_UNTIL_LAST = frozenset({"inputs", ".install.lock", "locks"})


def _unlink_locks(state: Path) -> None:
    for lock in (state / ".install.lock", *(state / "locks").glob("*")):
        with contextlib.suppress(OSError):
            lock.unlink()
    with contextlib.suppress(OSError):
        (state / "locks").rmdir()


def _remove_contents(state: Path) -> bool:
    """Remove everything but the record and the held lock; True when nothing else is left.
    The record goes last, and only once everything else is gone: the startup prune runs on a
    daemon thread and a removal can fail part-way (an open file on Windows, a read-only dir), and
    a dir that lost its record first would never be recognised again."""
    for child in state.iterdir():
        if child.name in _KEPT_UNTIL_LAST:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(long_root(child), ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                child.unlink()
    return not any(child.name not in _KEPT_UNTIL_LAST for child in state.iterdir())


def _collect(candidates: list[Path], still_eligible: Callable[[Path], bool], *, trash: bool = True,
             on_removed: Callable[[Path], None] | None = None) -> list[Path]:
    """Remove each unheld candidate that is still eligible; returns what was removed.

    Each candidate is re-checked under its install lock right before removal: removing a large
    state takes long enough for another state to be synced or launched (lease taken and
    released), or a test run started on it, since the candidates were listed, and that use must
    keep it. *trash* False deletes even where ``gio`` exists (``worktrees.install_state_trash``).
    *on_removed* is told of each state the moment it is gone, so a caller killed partway through
    a multi-GB collect has still recorded what it removed."""
    command = _trash_command() if trash else None
    removed: list[Path] = []

    def done(state: Path) -> None:
        removed.append(state)
        if on_removed is not None:
            on_removed(state)

    for state in candidates:
        with _install_lock(state) as locked:
            if not locked or not still_eligible(state) or _leased(state) or _held_by_a_process(state):
                logger.debug("install state %s is held or back in use; skipped", state.name)
                continue
            unlock_tree(state / "environments")  # the trash too: emptying it must be able to delete them
            trashed = command is not None and _trash(state, command)
            emptied = command is None and _remove_contents(state)
            if emptied:  # still under the lock: only the record is left, so it goes last
                shutil.rmtree(long_root(state / "inputs"), ignore_errors=True)
                # POSIX: unlink while still holding it. A launcher already waiting on this file
                # then sees it gone once it gets the lock and retries on a fresh one (lock_path);
                # unlinked after release, the path could be a file that launcher just made.
                if os.name != "nt":
                    _unlink_locks(state)
        if trashed:
            done(state)
            continue
        if not emptied:
            logger.debug("install state %s only partly removed or not trashed; retried next pass", state.name)
            continue
        # Non-recursive: a launch from a checkout recreated at the same path may have taken the
        # lock the moment it was released and written here; its files make rmdir fail, not vanish.
        if os.name == "nt":  # an open file cannot be unlinked: a waiting launcher keeps it
            _unlink_locks(state)
        with contextlib.suppress(OSError):
            state.rmdir()
        if not state.exists():
            done(state)
    return removed


def collect_orphan_install_states(installs: Path, *,
                                  on_removed: Callable[[Path], None] | None = None) -> list[Path]:
    """Remove every unheld orphan state dir under *installs*; returns what was removed, and
    tells *on_removed* of each as it goes (:func:`_collect`)."""
    if not installs.is_dir():
        return []
    data_root = installs.resolve().parent
    retention, roots = _retention_seconds(installs.parent), _checkout_roots(installs.parent)
    candidates = [s for s in sorted(installs.iterdir()) if _is_orphan(s, data_root, retention, roots)]
    return _collect(candidates, lambda state: _is_orphan(state, data_root, retention, roots),
                    trash=_trash_enabled(installs.parent), on_removed=on_removed)
