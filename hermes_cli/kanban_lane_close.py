"""Lane close: when a Kanban card completes or is archived, clear what its lane left on disk.

Opt-in with ``worktrees.lane_close_cleanup: true``, read from the data root's config like the
other install-state settings (``pm.install_states._store_setting``): every profile of that root
shares ``installs/`` and the board. After the card's workspace is handled, one detached child
(so neither a worker's ``kanban_complete`` nor a gateway archive waits on a multi-GB delete):

1. deletes the assignee's scratch entries (``<profile home>/cache/scratch/<entry>``) whose name
   carries the card id as a token (``t_1a2b3c4d-review``, ``rev-t_1a2b3c4d``). Plain delete:
   scratch is regenerable. An entry is kept when a live process works in it, runs from it, names
   it on its command line or holds a file in it open, or when a git checkout inside it has
   uncommitted changes or commits no remote branch holds. Nothing is signalled;
2. reclaims orphan install states (``pm.install_states.collect_orphan_install_states``) with that
   collector's lock, lease and held-by-process checks, so a lane whose worktree was deleted at
   closeout frees its dependency state now rather than at the next 6-hourly worktree sweep.

What this pass keeps or never sees (untagged scratch, a lane closed outside Kanban) stays with the
existing backstops: the hourly idle-scratch prune and the cron tick's worktree sweep, which runs
the same install-state collectors. Every removal and every kept entry is one line in the
assignee's ``logs/scratch-prune.log``.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_TASK_ID = re.compile(r"t_[0-9a-f]{6,32}")
_GIT_MAX_DEPTH = 4  # lanes nest repo/tree/subtree, as hermes_constants_scratch looks
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv"})
_CHILD = ("import sys; sys.path[:] = sys.argv[4:]; "
          "import hermes_cli.kanban_lane_close as m; m.run(*sys.argv[1:4])")


def enabled(data_root: Path) -> bool:
    from pm.install_states import _store_setting

    return _store_setting(data_root, "lane_close_cleanup", False) is True


def lane_scratch_entries(scratch: Path, task_id: str) -> list[Path]:
    """Top-level entries of *scratch* whose name carries *task_id* as a token (no letter or digit
    on either side); none for an id that is not a Kanban card id."""
    if not _TASK_ID.fullmatch(task_id or "") or not scratch.is_dir():
        return []
    token = re.compile(rf"(?<![0-9A-Za-z]){re.escape(task_id)}(?![0-9A-Za-z])")
    with contextlib.suppress(OSError):
        return sorted(entry for entry in scratch.iterdir() if token.search(entry.name))
    return []


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _process_paths(proc) -> list[str]:
    """Paths *proc* works in, runs from, names or has open; raises like psutil."""
    paths = [proc.cwd(), proc.exe(), *proc.cmdline(), *(f.path for f in proc.open_files())]
    with contextlib.suppress(OSError):
        maps = Path(f"/proc/{proc.pid}/maps").read_text(encoding="utf-8", errors="replace")
        paths += [line.split(None, 5)[5] for line in maps.splitlines() if len(line.split(None, 5)) == 6]
    return [p.removesuffix(" (deleted)") for p in paths if p]


def entries_in_use(entries: list[Path]) -> set[Path] | None:
    """The entries a live process of this user works in, runs from, names on its command line,
    maps or holds a file open in. None when processes cannot be listed (every entry is kept).
    The kernel reports cwd, exe, maps and open files resolved; a command line may spell an entry
    either way, so both spellings are matched rather than resolving every process path."""
    try:
        import psutil

        roots = {entry: {os.path.abspath(entry), os.path.realpath(entry)} for entry in entries}
        uid = os.getuid() if hasattr(os, "getuid") else None
        used: set[Path] = set()
        for proc in psutil.process_iter(["pid"]):
            if proc.pid == os.getpid():
                continue
            try:
                if uid is not None and proc.uids().real != uid:
                    continue
                paths = _process_paths(proc)
            except (psutil.Error, OSError):
                continue
            used.update(entry for entry, spellings in roots.items()
                        if any(_under(p, root) for p in paths for root in spellings))
        return used
    # health: allow BLE001 -- fail-closed boundary: an unknown process table keeps every entry
    except Exception:
        logger.debug("lane close: process scan failed", exc_info=True)
        return None


def _git_checkouts(entry: Path) -> list[Path]:
    """Directories in *entry* (itself included, at most ``_GIT_MAX_DEPTH`` deep) that hold a
    ``.git`` file or directory."""
    found: list[Path] = []
    stack = [(entry, 0)] if entry.is_dir() and not entry.is_symlink() else []
    while stack:
        current, depth = stack.pop()
        try:
            with os.scandir(current) as it:
                children = list(it)
        except OSError:
            continue
        if any(child.name == ".git" for child in children):
            found.append(current)
        if depth < _GIT_MAX_DEPTH:
            stack += [(Path(child.path), depth + 1) for child in children
                      if child.name not in _SKIP_DIRS and child.is_dir(follow_symlinks=False)]
    return found


def holds_git_work(entry: Path) -> bool:
    """True when a checkout inside *entry* has uncommitted changes (untracked files included) or
    commits no remote branch holds, or when that cannot be established."""
    from hermes_cli.worktree_ops import _git_out, _worktree_has_unpushed_commits

    for checkout in _git_checkouts(entry):
        try:
            status = _git_out(["status", "--porcelain"], str(checkout), timeout=30)
        # health: allow BLE001 -- fail-closed boundary: an unreadable checkout counts as holding work
        except Exception:
            return True
        if status is None or status or _worktree_has_unpushed_commits(str(checkout)):
            return True
    return False


def remove_lane_scratch(scratch: Path, task_id: str, audit: logging.Logger = logger) -> list[Path]:
    """Delete *task_id*'s scratch entries that nothing uses and that hold no git work; returns the
    entries removed. Linked worktrees deleted with an entry are pruned from their repos."""
    from hermes_constants_scratch import _linked_worktree_repos, release_git_worktrees

    entries = lane_scratch_entries(scratch, task_id)
    used = entries_in_use(entries) if entries else set()
    removed: list[Path] = []
    repos: set[str] = set()
    for entry in entries:
        if used is None or entry in used:
            audit.info("lane close %s: kept %r — in use by a live process", task_id, os.fspath(entry))
            continue
        if holds_git_work(entry):
            audit.info("lane close %s: kept %r — holds uncommitted or unpushed git work",
                       task_id, os.fspath(entry))
            continue
        if entry.is_dir() and not entry.is_symlink():
            repos |= _linked_worktree_repos(entry)
            shutil.rmtree(entry, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                entry.unlink()
        if os.path.lexists(entry):
            audit.info("lane close %s: could not fully remove %r", task_id, os.fspath(entry))
            continue
        audit.info("lane close %s: removed %r", task_id, os.fspath(entry))
        removed.append(entry)
    release_git_worktrees(repos)
    return removed


def run(task_id: str, scratch: str, installs: str) -> None:
    """Detached child entry: the lane's scratch, then orphan install states. Never raises; the
    record is the assignee's ``scratch-prune.log`` (no one reads this process's stderr)."""
    from hermes_constants_scratch import _open_prune_log

    scratch_dir = Path(scratch) if scratch else None
    audit = _open_prune_log(scratch_dir.parent.parent / "logs" / "scratch-prune.log") if scratch_dir else logger
    try:
        if scratch_dir is not None:
            remove_lane_scratch(scratch_dir, task_id, audit)
        if installs:
            from pm.install_states import collect_orphan_install_states

            for state in collect_orphan_install_states(Path(installs)):
                audit.info("lane close %s: reclaimed install state %s", task_id, state.name)
    # health: allow BLE001 -- the detached child's top level: its stderr is /dev/null, so the audit log is the record
    except Exception as exc:
        audit.info("lane close %s: pass failed (%s: %r)", task_id, type(exc).__name__, str(exc))
    finally:
        if audit is not logger:
            for handler in audit.handlers:
                handler.close()


def _assignee_scratch(assignee: str | None) -> str:
    if not assignee:
        return ""
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    with contextlib.suppress(Exception):
        scratch = Path(resolve_profile_env(normalize_profile_name(assignee))) / "cache" / "scratch"
        return str(scratch) if scratch.is_dir() else ""
    return ""


def _spawn(task_id: str, scratch: str, installs: str) -> None:
    """Start :func:`run` in a child that outlives this process (handed to init on POSIX, like the
    detached scratch prune), with this process's ``sys.path`` and ``/`` as its cwd."""
    from hermes_cli._subprocess_compat import popen_detached, reap_in_background
    from hermes_constants_scratch_detach import _INTERMEDIATE_WAIT_SECONDS, _TRAMPOLINE

    argv = [sys.executable, "-I", "-B", "-c", _CHILD, task_id, scratch, installs, *sys.path]
    quiet = {"close_fds": True, "cwd": os.path.abspath(os.sep), "stdin": subprocess.DEVNULL,
             "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32" or os.getpid() == 1:
        reap_in_background(popen_detached(argv, **quiet))  # detached-spawn: ok — must outlive the completing worker
        return
    # detached-spawn: ok — the intermediate exits at once and hands the pass to init
    intermediate = popen_detached([sys.executable, "-I", "-c", _TRAMPOLINE, *argv], **quiet)
    try:
        intermediate.wait(timeout=_INTERMEDIATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        reap_in_background(intermediate)


def schedule(conn, task_id: str) -> bool:
    """Called once a card's workspace cleanup ran (complete, archive): start the lane-close pass
    when the data root opted in. True when a pass was started; never raises."""
    try:
        from pm.environments import installs_root

        installs = installs_root()
        if not enabled(installs.parent):
            return False
        row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
        _spawn(task_id, _assignee_scratch(row[0] if row else None), str(installs))
        return True
    # health: allow BLE001 -- best-effort hygiene must never fail a completion or an archive
    except Exception:
        logger.debug("lane close: could not start the pass for %s", task_id, exc_info=True)
        return False
