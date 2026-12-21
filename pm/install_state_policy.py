"""The operator's rules for reclaiming dependency state, and what a removal must respect.

Settings (``worktrees.*`` in the config of the data root that owns ``installs/``):

* ``install_state_checkout_roots``: a checkout missing under one of these directories, while the
  directory exists, was deleted: the operator vouches for a worktree root outside the data root
  (``/home/me/worktrees``), so its state goes at once like one under ``.worktrees/``.
* ``install_state_trash`` (default true): removal is ``gio trash`` where gio exists, so a wrong call
  can be undone and the space comes back when the trash is emptied. ``false`` deletes everywhere, for
  a host whose trash is emptied only weekly.
* ``install_state_keep_recent``: see ``pm.install_states_superseded``.

On Linux a state that a running process executes from, maps a file of, names (command line,
start-up environment) or sits in is never removed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_TRASH_TIMEOUT_SECONDS = 120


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


def _held_by_a_process(state: Path) -> bool:
    held = _states_held_by_processes(state.parent)
    return held is None or state.name in held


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
