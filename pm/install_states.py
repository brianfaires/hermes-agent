"""Reclaim dependency state under ``<home>/installs/`` that nothing needs any more.

Dependency state lives under ``<home>/installs/<install_key>`` where the key hashes the
checkout path (:func:`pm.environments.install_key`). Every ``hermes -w`` worktree, review tree
or scratch clone that boots the agent therefore commits a full environment (venv, test venv,
PM runtime, 0.2-0.8 GB each), and nothing removed it when the tree was deleted: one developer
host carried 402 such orphans (80 GB) after a fortnight of worktree campaigns.

Two collectors share one removal path.

**Orphans.** The state dir records the checkout it belongs to in ``inputs/.project-root``
(written by :func:`pm.environments.record_activation_inputs`). A missing path alone does not
prove the checkout is gone: a data root shared with a container (``-v ~/.hermes:/opt/data``) or
an unmounted volume records paths this process cannot see. So a dir is an orphan only when its
checkout sat where this process can see that it was deleted -- under the data root that owns
``installs/`` (scratch clones, the runtime checkout) or directly in a ``.worktrees/`` dir that
still exists. A checkout elsewhere (``~/.cache/review-1/head``, a scratch clone outside the data
root) can never be proved deleted, so its missing checkout alone would keep the state forever. It
is reclaimed once the state has also gone unused for ``worktrees.install_state_retention_days``,
unless it sat under a directory named in ``worktrees.install_state_checkout_roots`` that still
exists (a worktree root outside the data root, such as ``/home/me/worktrees``): the operator vouches
that a checkout missing there was deleted, so it goes at once like one under ``.worktrees/``.
Otherwise it waits for the retention period:
every sync recreates ``inputs/`` and every launch takes a generation lease (moving its dir under
``leases/``), so a checkout that still exists behind a mount boundary and is used at all keeps
its state. One unused for longer is rebuilt by ``hermes pm repair`` / the next activation.

**Superseded states.** Checkouts that still exist pile up too: every tree a worktree campaign
leaves behind keeps its own full environment. Besides the live install (the checkout this process
runs from) only the ``worktrees.install_state_keep_recent`` most recently used idle states are
kept -- used meaning synced, launched, or the tree's git index or HEAD written -- and older idle
ones go; their checkout rebuilds its state on its next activation.

Removal fails closed on anything a live process could hold: the install lock or the PM runtime's
prepare lock, a dependency / PM runtime generation lease, or (Linux) a running process that
executes from, maps a file of, names (command line, start-up environment) or sits in the state
dir. Leases
are kernel locks, so they expire with their holder: a lease file a dead process left behind is
unlocked, pruned and never keeps a state. A state touched within the last hour is never
superseded either: one being built may not hold its lock yet.

Removal moves the state to the trash with ``gio trash`` where gio exists, so a wrong call can be
undone and the space comes back when the trash is emptied; elsewhere the state is deleted. With
``worktrees.install_state_trash: false`` it is deleted everywhere: the state is rebuilt on the next
activation, and a host whose trash is emptied only weekly gets its space back now.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from pm.filesystem import long_root

logger = logging.getLogger(__name__)

# A state touched this recently is never superseded: one being created or synced may not hold its
# install lock or a lease yet (bootstrap prepares the PM runtime under a lock of its own).
_IDLE_GRACE_SECONDS = 3600.0
_TRASH_TIMEOUT_SECONDS = 120
_LOCK_ENTRIES = frozenset({".install.lock", "locks"})


def _missing(path: Path) -> bool:
    """Only an absent path: a checkout this process may not stat (EACCES, a stale or disconnected
    mount) still exists as far as reclaiming its state goes."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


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


def _store_setting(data_root: Path, key: str, default):
    """A ``worktrees`` setting from the config of the data root that owns ``installs/``.
    Every profile of that root shares the store, so the active profile's config must not decide
    for the others: a named profile without the key would apply the default to a state the root
    opted out of reclaiming.

    Read RAW (the file as written; *default* stands in for the key's default): a MERGED read of a
    home other than the active one binds that home's secret scope to expand ``${VAR}``, which
    parses its ``.env`` with python-dotenv, and `hermes pm gc` runs in PM's isolated runtime, which
    does not ship dotenv. The settings are plain numbers, booleans and absolute paths: an
    unexpanded ``${VAR}`` is none of them, so the callers take the safe side rather than guess
    (collector off, path ignored, trash kept)."""
    from hermes_cli.config import cfg_get
    from hermes_cli.config_store import ConfigLayer, ConfigStore

    return cfg_get(ConfigStore.for_home(data_root).read(ConfigLayer.RAW, readonly=True),
                   "worktrees", key, default=default)


def _checkout_roots(data_root: Path) -> tuple[Path, ...]:
    """``worktrees.install_state_checkout_roots``: directories in which a checkout this process
    cannot find was deleted rather than hidden behind a mount. Absolute paths of directories that
    exist, as written and resolved; ``~`` is not expanded (profile processes run with their own
    ``HOME``), and a filesystem root or anything else is ignored."""
    configured = _store_setting(data_root, "install_state_checkout_roots", [])
    roots: list[Path] = []
    for raw in configured if isinstance(configured, list) else []:
        path = Path(raw.strip()) if isinstance(raw, str) and raw.strip() else None
        if path is not None and path.is_absolute() and path.parent != path and path.is_dir():
            roots += [path, path.resolve()]
    return tuple(dict.fromkeys(roots))


def _trash_enabled(data_root: Path) -> bool:
    """``worktrees.install_state_trash`` (default true); only an explicit false deletes."""
    return _store_setting(data_root, "install_state_trash", True) is not False


def _retention_seconds(data_root: Path) -> float | None:
    days = _store_setting(data_root, "install_state_retention_days", 14)
    return days * 86400 if isinstance(days, (int, float)) and days > 0 else None


def _keep_recent(data_root: Path) -> int | None:
    """How many idle states besides the live one are kept; None (0) turns the collector off."""
    count = _store_setting(data_root, "install_state_keep_recent", 2)
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else None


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


def _states_held_by_processes(installs: Path) -> set[str] | None:
    """Names of the state dirs a running process executes from, maps a file of (a venv's
    extension modules), names on its command line or in the environment it started with (a test
    runner between its children, a shell launched with ``PATH`` / ``VIRTUAL_ENV`` into it) or has
    as its working directory.

    Linux ``/proc`` only; elsewhere an empty set, and the leases alone protect. None when
    ``/proc`` is there but cannot be listed: every state then counts as held."""
    proc = Path("/proc")
    if not (proc / "self" / "maps").is_file():
        return set()
    roots = sorted({str(installs), str(installs.resolve())})
    pattern = re.compile("(?:" + "|".join(re.escape(r) for r in roots) + r")/([^/\s\x00:=,]+)")
    try:
        pids = [entry.name for entry in os.scandir(proc) if entry.name.isdigit()]
    except OSError:
        return None
    held: set[str] = set()
    for pid in pids:
        texts = []
        for link in ("exe", "cwd"):
            with contextlib.suppress(OSError):
                texts.append(os.readlink(proc / pid / link))
        for name in ("cmdline", "environ", "maps"):
            with contextlib.suppress(OSError):
                texts.append((proc / pid / name).read_bytes().decode("utf-8", "replace").replace("\0", " "))
        for text in texts:
            held.update(pattern.findall(text))
    return held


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


@contextlib.contextmanager
def _install_lock(state: Path):
    """Hold the state's install lock (``runtime_lock``'s) and, where it has a PM runtime, that
    runtime's prepare lock (PM runtime leases are taken under it, not the install lock) without
    waiting: yields False while another process holds either, or one cannot even be opened."""
    from hermes_cli.runtime_state import install_lock_paths
    from pm.filesystem import moved_lock

    locks = [install_lock_paths(state)]
    if (state / "pm-runtime").is_dir():  # pm.runtime._prepare_lock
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


def _trash_command() -> list[str] | None:
    """``gio`` where it exists: removal then goes to the trash instead of being final."""
    from hermes_platform.resolver import locate_command

    return locate_command("gio").command or None


def _trash(state: Path, command: list[str]) -> bool:
    """Move *state* to the trash while its install lock is held; True once the dir has left.

    One rename, so nothing is left part-way. A launcher waiting on the lock gets it on the moved
    file, finds the path no longer is that file and retries on a fresh one (``lock_path``); a new
    launch may recreate the path at once, so success is the original dir having gone from it."""
    try:
        before = state.lstat()
        result = subprocess.run([*command, "trash", str(state)], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                timeout=_TRASH_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not trash install state %s: %s", state.name, exc)
        return False
    if result.returncode:
        logger.warning("Could not trash install state %s: %s", state.name, result.stderr.strip())
        return False
    try:
        now = state.lstat()
    except FileNotFoundError:
        return True
    return (now.st_dev, now.st_ino) != (before.st_dev, before.st_ino)


def _held_by_a_process(state: Path) -> bool:
    held = _states_held_by_processes(state.parent)
    return held is None or state.name in held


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
        emptied = trashed = False
        with _install_lock(state) as locked:
            if not locked or not still_eligible(state) or _leased(state) or _held_by_a_process(state):
                logger.debug("install state %s is held or back in use; skipped", state.name)
                continue
            if command:
                trashed = _trash(state, command)
            else:
                emptied = _remove_contents(state)
                if emptied:  # still under the lock: only the record is left, so it goes last
                    shutil.rmtree(long_root(state / "inputs"), ignore_errors=True)
                    # POSIX: unlink while still holding it. A launcher already waiting on this
                    # file then sees it gone once it gets the lock and retries on a fresh one
                    # (lock_path); unlinked after release, the path could be a file that
                    # launcher just made.
                    if os.name != "nt":
                        _unlink_locks(state)
        if trashed:
            done(state)
            continue
        if not emptied:
            logger.debug("install state %s not (fully) removed; retried next pass", state.name)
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


def collect_superseded_install_states(installs: Path) -> list[Path]:
    """Remove the superseded state dirs (:func:`superseded_install_states`); returns them.
    One synced, launched or used through git since it was listed is kept."""
    listed = {state: _recency(state) for state in superseded_install_states(installs)}
    return _collect(sorted(listed), lambda state: state.is_dir() and _recency(state) <= listed[state],
                    trash=_trash_enabled(installs.parent))


def collect_install_states(installs: Path) -> list[Path]:
    """Orphans first, then superseded states among what is left; returns everything removed."""
    return collect_orphan_install_states(installs) + collect_superseded_install_states(installs)
