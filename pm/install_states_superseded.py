"""Reclaim the idle dependency state of checkouts that still exist.

Every tree a worktree campaign leaves behind keeps its own full environment (0.2-0.8 GB). Besides
the live install (the checkout this process runs from) only the
``worktrees.install_state_keep_recent`` (default 2, 0 = off) most recently used idle states are kept
-- used meaning synced, launched, or the tree's git index or HEAD written -- and older idle ones go;
their checkout rebuilds its state on its next activation. A state touched within the last hour is
never superseded: one being built may not hold its lock yet. Removal is ``pm.install_states``'s.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Iterable
from pathlib import Path

from pm.install_state_policy import _states_held_by_processes, _store_setting, _trash_enabled
from pm.install_states import _collect, _last_used, collect_orphan_install_states

# A state touched this recently is never superseded: one being created or synced may not hold its
# install lock or a lease yet (bootstrap prepares the PM runtime under a lock of its own).
_IDLE_GRACE_SECONDS = 3600.0
_LOCK_ENTRIES = frozenset({".install.lock", "locks"})


def _checkout(state: Path) -> Path | None:
    """The checkout *state* records (``inputs/.project-root``), when it still exists."""
    try:
        root = (state / "inputs" / ".project-root").read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    return Path(root) if root and Path(root).is_dir() else None


def _git_activity(checkout: Path) -> float:
    """When git last wrote the checkout's index or HEAD (a commit, an add, a status refresh, a
    switch): use of the tree that no dependency sync or launch records, such as a test run."""
    dot_git = checkout / ".git"
    git_dir = dot_git
    with contextlib.suppress(OSError, ValueError):
        if dot_git.is_file():  # a linked worktree: "gitdir: <common>/worktrees/<name>"
            text = dot_git.read_text(encoding="utf-8-sig").strip()
            git_dir = (checkout / text.removeprefix("gitdir:").strip()).resolve()
    mtimes = [0.0]
    for name in ("index", "HEAD"):
        with contextlib.suppress(OSError):
            mtimes.append((git_dir / name).stat().st_mtime)
    return max(mtimes)


def _recency(state: Path) -> float:
    """What ranks an existing checkout's state: its last sync or launch, or git use of the tree."""
    checkout = _checkout(state)
    return max(_last_used(state), _git_activity(checkout) if checkout else 0.0)


def _recently_touched(state: Path) -> bool:
    """Used, or one of its top-level entries changed, within the idle grace. Not the dir itself
    or its locks: taking the install lock creates them, and a part-way removal moves the dir."""
    mtimes = [_recency(state)]
    with contextlib.suppress(OSError):
        for path in state.iterdir():
            if path.name not in _LOCK_ENTRIES:
                with contextlib.suppress(OSError):
                    mtimes.append(path.lstat().st_mtime)
    return time.time() - max(mtimes) < _IDLE_GRACE_SECONDS


def _keep_recent(data_root: Path) -> int | None:
    """How many idle states besides the live one are kept; None (0) turns the collector off."""
    count = _store_setting(data_root, "install_state_keep_recent", 2)
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else None


def _live_states(installs: Path) -> set[str] | None:
    """Names under *installs* of the checkout this process runs from and of a state dir its
    launcher named; None when that cannot be worked out (nothing is then superseded)."""
    from pm.environments import install_key, named_install_state_dir
    from pm.paths import repo_root

    try:
        live = {install_key(repo_root())}
        named = named_install_state_dir()
        if named is not None and named.parent.resolve() == installs.resolve():
            live.add(named.name)
        return live
    except (OSError, ValueError, RuntimeError):
        return None


def superseded_install_states(installs: Path, *, exclude: Iterable[Path] = ()) -> list[Path]:
    """Idle state dirs beyond the live one and the ``install_state_keep_recent`` (default 2)
    most recently used others; *exclude* (the orphans a pass removes first) is left out.

    Only states of checkouts that still exist: one whose checkout is missing is the orphan
    collector's, which keeps it while it may sit behind a mount boundary. Read-only. A state a
    live process holds or that was touched within the idle grace is never listed and never counts
    toward the ones kept; one whose install lock or lease is held is skipped at removal (probing
    a lease prunes its dead files, so listing does not)."""
    if not installs.is_dir():
        return []
    keep = _keep_recent(installs.parent)
    if keep is None:
        return []
    live = _live_states(installs)
    by_processes = _states_held_by_processes(installs)
    if live is None or by_processes is None:
        return []
    skip = live | by_processes | {Path(p).name for p in exclude}
    idle = [state for state in installs.iterdir()
            if state.name not in skip and state.is_dir() and not state.is_symlink()
            and _checkout(state) is not None and not _recently_touched(state)]
    idle.sort(key=_recency, reverse=True)
    return sorted(idle[keep:])


def collect_superseded_install_states(installs: Path) -> list[Path]:
    """Remove the superseded state dirs (:func:`superseded_install_states`); returns them.
    One synced, launched or used through git since it was listed is kept."""
    listed = {state: _recency(state) for state in superseded_install_states(installs)}
    return _collect(sorted(listed), lambda state: state.is_dir() and _recency(state) <= listed[state],
                    trash=_trash_enabled(installs.parent))


def collect_install_states(installs: Path) -> list[Path]:
    """Orphans first, then superseded states among what is left; returns everything removed."""
    return collect_orphan_install_states(installs) + collect_superseded_install_states(installs)
