"""Lane close: when a Kanban card completes or is archived, clear what its lane left on disk.

Opt-in with ``worktrees.lane_close_cleanup: true``, read from the data root's config like the
other install-state settings (``pm.install_state_policy._store_setting``): every profile of that root
shares ``installs/`` and the board. After the card's workspace is handled, one pass in its own
process (so neither a worker's ``kanban_complete`` nor a gateway archive waits on a multi-GB
delete); on Linux a transient user service, so it outlives the worker scope it was started from:

1. deletes the assignee's scratch entries (``<profile home>/cache/scratch/<entry>``) whose name
   carries the card id as a token (``t_1a2b3c4d-review``, ``rev-t_1a2b3c4d``) and no other card's.
   Plain delete: scratch is regenerable. An entry is kept when a live process works in it, runs
   from it, names it on its command line or holds a file in it open, or when a git checkout
   inside it has uncommitted or stashed changes, a commit on no remote branch, or no remote at
   all. Nothing is signalled. Profile scratch is not a handoff surface (the card's workspace and
   attachments are, and the workspace keeps its own active-children deferral), so this does not
   wait for the card's children;
2. reclaims orphan install states (``pm.install_states.collect_orphan_install_states``) with that
   collector's lock, lease and held-by-process checks, so a lane whose worktree was deleted at
   closeout frees its dependency state now rather than at the next 6-hourly worktree sweep.

What this pass keeps or never sees (untagged scratch, a lane closed outside Kanban) stays with the
existing backstops: the hourly idle-scratch prune and the cron tick's worktree sweep, which runs
the same install-state collectors. Every removal, as it happens, and every kept entry is one
line in the assignee's ``logs/scratch-prune.log``, between the pass's start and finish lines; the
completing process first writes whether it requested a pass, and how, or why not. A managed
worker of a named profile cannot read the data root's config, so it requests the pass whenever
its card left tagged scratch or any install state exists, and the pass reads the opt-in. A
card that left nothing starts no pass, and passes run
one at a time (``<data root>/.lane-close.lock``), so a bulk archive does not fan out.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from pm.filesystem import unlock_environments

logger = logging.getLogger(__name__)

_TASK_ID = re.compile(r"t_[0-9a-f]{6,32}")
_ANY_TASK_ID = re.compile(r"(?<![0-9A-Za-z])t_[0-9a-f]{6,32}(?![0-9A-Za-z])")
_LOCK_NAME = ".lane-close.lock"
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv"})
_CHILD = ("import sys; sys.path[:] = sys.argv[5:]; "
          "import hermes_cli.kanban_lane_close as m; m.run(*sys.argv[1:5])")


def enabled(data_root: Path) -> bool:
    from pm.install_state_policy import _store_setting

    return _store_setting(data_root, "lane_close_cleanup", False) is True


def _reads_config_of(data_root: Path) -> bool:
    """False in a managed worker of a profile other than *data_root*'s: its config readers serve
    its own frozen config and refuse any other home's (``config_store._refuse_worker_cross_profile``),
    so the data root's opt-in and orphan rules are read by the pass, a process of its own."""
    from hermes_cli.config import _worker_config_snapshot
    from hermes_constants import hermes_home_key

    return _worker_config_snapshot() is None or hermes_home_key(data_root) == hermes_home_key()


def _has_install_states(installs: Path) -> bool:
    with contextlib.suppress(OSError):
        return installs.is_dir() and any(installs.iterdir())
    return True  # unlistable: the pass decides


def lane_scratch_entries(scratch: Path, task_id: str) -> list[Path]:
    """Top-level entries of *scratch* whose name carries *task_id*, and no other card id, as a
    token (no letter or digit on either side); none for an id that is not a Kanban card id."""
    if not _TASK_ID.fullmatch(task_id or "") or not scratch.is_dir():
        return []
    with contextlib.suppress(OSError):
        return sorted(entry for entry in scratch.iterdir()
                      if set(_ANY_TASK_ID.findall(entry.name)) == {task_id})
    return []


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _names(arg: str, root: str) -> bool:
    """*arg* (a command-line word) names *root* or a path below it anywhere in it
    (``--basetemp=<root>/x``, ``-C<root>``)."""
    start = arg.find(root)
    while start != -1:
        end = start + len(root)
        if end == len(arg) or arg[end] == os.sep:
            return True
        start = arg.find(root, start + 1)
    return False


def _process_paths(proc) -> tuple[list[str], list[str]]:
    """``(paths, words)``: the paths *proc* works in, runs from, maps or has open, and its
    command-line words; raises like psutil."""
    paths = [proc.cwd(), proc.exe(), *(f.path for f in proc.open_files())]
    with contextlib.suppress(OSError):
        maps = Path(f"/proc/{proc.pid}/maps").read_text(encoding="utf-8", errors="replace")
        paths += [line.split(None, 5)[5] for line in maps.splitlines() if len(line.split(None, 5)) == 6]
    return [p.removesuffix(" (deleted)") for p in paths if p], [w for w in proc.cmdline() if w]


def entries_in_use(entries: list[Path]) -> set[Path] | None:
    """The entries a live process of this user works in, runs from, names on its command line,
    maps or holds a file open in. None when processes cannot be listed (every entry is then
    kept). The kernel reports cwd, exe,
    maps and open files resolved; a command line may spell an entry either way, so both
    spellings are matched rather than resolving every process path."""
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
                paths, words = _process_paths(proc)
            except (psutil.Error, OSError):
                # Exited, or a non-dumpable process of ours (systemd --user, rootlesskit) that
                # refuses every read: skipped, as the idle-scratch prune and the install-state
                # scan skip it. Failing closed on it would keep every entry on every host.
                continue
            used.update(entry for entry, spellings in roots.items()
                        if any(_under(p, root) for p in paths for root in spellings)
                        or any(_names(w, root) for w in words for root in spellings))
        return used
    # health: allow BLE001 -- fail-closed boundary: an unknown process table keeps every entry
    except Exception:
        logger.debug("lane close: process scan failed", exc_info=True)
        return None


def _git_checkouts(entry: Path) -> list[Path] | None:
    """Directories in *entry* (itself included, any depth, symlinks not followed) that hold a
    ``.git`` file or directory; None when part of the tree cannot be listed."""
    found: list[Path] = []
    stack = [entry] if entry.is_dir() and not entry.is_symlink() else []
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                children = list(it)
        except OSError:
            return None
        if any(child.name == ".git" for child in children):
            found.append(current)
        stack += [Path(child.path) for child in children
                  if child.name not in _SKIP_DIRS and child.is_dir(follow_symlinks=False)]
    return found


def _checkout_holds_work(checkout: Path) -> bool:
    from hermes_cli.worktree_ops import _git_out, _worktree_has_unpushed_commits

    path = str(checkout)
    status = _git_out(["status", "--porcelain"], path, timeout=30)
    if status is None or status:
        return True
    stashes = _git_out(["stash", "list"], path, timeout=30)
    remotes = _git_out(["remote"], path, timeout=30)
    if stashes is None or stashes or remotes is None or not remotes:
        return True  # a repo with no remote holds its only copy of every commit
    on_no_remote = _git_out(["log", "--oneline", "--branches", "--not", "--remotes"], path, timeout=30)
    return on_no_remote is None or bool(on_no_remote) or _worktree_has_unpushed_commits(path)


def holds_git_work(entry: Path) -> bool:
    """True when a checkout inside *entry* has uncommitted (untracked included) or stashed
    changes, a commit on a branch or HEAD that no remote branch holds, or no remote at all; or
    when that cannot be established."""
    checkouts = _git_checkouts(entry)
    if checkouts is None:
        return True
    for checkout in checkouts:
        try:
            if _checkout_holds_work(checkout):
                return True
        # health: allow BLE001 -- fail-closed boundary: an unreadable checkout counts as holding work
        except Exception:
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
            unlock_environments(entry)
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


def _audit_log_file(scratch: str, installs: str) -> Path | None:
    """The pass's record: the assignee's ``logs/scratch-prune.log`` (*scratch* is
    ``<home>/cache/scratch``); a card with no assignee scratch records in the data root's."""
    home = Path(scratch).parent.parent if scratch else Path(installs).parent if installs else None
    return home / "logs" / "scratch-prune.log" if home else None


def _close_audit(audit: logging.Logger) -> None:
    """Close a record opened by ``_open_prune_log``: an unregistered logger of its own. A
    registered one (a home whose log dir could not be made hands back its module logger) is
    shared with the rest of the process and keeps its handlers."""
    if audit is not logging.getLogger(audit.name):
        for handler in audit.handlers:
            with contextlib.suppress(Exception):
                handler.close()


def run(task_id: str, scratch: str, installs: str, opt_in: str = "checked") -> None:
    """The pass's entry (its own process): the lane's scratch, then orphan install states. Never
    raises an Exception; the record is the assignee's ``scratch-prune.log``, one line per removal
    written as it happens, between a ``pass started`` and a ``pass finished`` line, so a pass
    that is killed partway still shows what it did and that it did not finish. *opt_in* is
    ``decide`` when the requester could not read the data root's ``lane_close_cleanup``
    (:func:`_reads_config_of`): the pass reads it first and, where it is off, takes nothing."""
    from hermes_constants_scratch import _open_prune_log

    from pm.filesystem import lock_fd

    scratch_dir = Path(scratch) if scratch else None
    log_file = _audit_log_file(scratch, installs)
    audit = _open_prune_log(log_file) if log_file else logger
    fd = -1
    try:
        if opt_in == "decide" and not (installs and enabled(Path(installs).parent)):
            audit.info("lane close %s: off (%s has no worktrees.lane_close_cleanup)",
                       task_id, Path(installs).parent if installs else "no data root")
            return
        if installs:  # one pass at a time per data root: a bulk archive queues, it does not fan out
            fd = os.open(Path(installs).parent / _LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
            lock_fd(fd, wait=True)
        audit.info("lane close %s: pass started (pid %d)", task_id, os.getpid())
        removed = remove_lane_scratch(scratch_dir, task_id, audit) if scratch_dir is not None else []
        reclaimed: list[Path] = []
        if installs:
            from pm.install_states import collect_orphan_install_states

            def note(state: Path) -> None:
                audit.info("lane close %s: reclaimed install state %s", task_id, state.name)

            reclaimed = collect_orphan_install_states(Path(installs), on_removed=note)
        audit.info("lane close %s: pass finished (%d scratch entries removed, %d install states reclaimed)",
                   task_id, len(removed), len(reclaimed))
    # health: allow BLE001 -- the pass's top level: nothing waits on it, so the audit log is the record
    except Exception as exc:
        audit.info("lane close %s: pass failed (%s: %r)", task_id, type(exc).__name__, str(exc))
    finally:
        if fd >= 0:
            os.close(fd)
        _close_audit(audit)


def _assignee_scratch(assignee: str | None) -> str:
    if not assignee:
        return ""
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    with contextlib.suppress(Exception):
        scratch = Path(resolve_profile_env(normalize_profile_name(assignee))) / "cache" / "scratch"
        return str(scratch) if scratch.is_dir() else ""
    return ""


def _start_user_service(argv: list[str], task_id: str) -> tuple[bool, str]:
    """Linux: start *argv* as a transient service of this user's systemd manager
    (``hermes-lane-close-<card>-<nonce>.service``), outside this process's cgroup. A Kanban worker
    runs in its own scope, which is torn down with everything in it once the worker exits; a pass
    left there (even detached to init) was killed mid-collect. The service gets ``/`` as its cwd,
    this process's ``HOME``, ``HERMES_HOME`` and ``PATH``, and its output goes to the journal.

    ``(True, unit)`` when the manager started it; ``(False, why)`` when there is no user manager
    to ask or it refused (no ``systemd-run``, no user bus), and the caller then detaches the pass
    as before. A
    ``systemd-run`` that times out may still have started the unit: the fallback pass then waits
    on the data root's lane-close lock behind it and finds nothing left to take (and, being in
    the caller's cgroup again, may itself be cut short; the service's pass is not)."""
    if sys.platform != "linux":
        return False, f"no systemd on {sys.platform}"
    binary = shutil.which("systemd-run")
    if binary is None:
        return False, "no systemd-run on PATH"
    from gateway.systemd_scope import systemd_user_bus_env

    env = systemd_user_bus_env()
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        return False, "no user bus"
    unit = f"hermes-lane-close-{task_id}-{uuid.uuid4().hex[:8]}"
    passed = [f"--setenv={name}={os.environ[name]}" for name in ("HOME", "HERMES_HOME", "PATH") if name in os.environ]
    command = [binary, "--user", "--quiet", "--collect", "--expand-environment=no", f"--unit={unit}",
               "--working-directory=/", *passed, "--", *argv]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                env=env, check=False)
        if result.returncode and b"expand-environment" in (result.stderr or b"") and "$" not in "".join(argv):
            # systemd < 254 has no such option, and never expanded ``$`` in a command line there.
            command.remove("--expand-environment=no")
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                                    env=env, check=False)
    except subprocess.TimeoutExpired:
        return False, "systemd-run timed out"  # its message would carry the command line
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"systemd-run failed ({type(exc).__name__}: {getattr(exc, 'strerror', None) or ''})"
    if result.returncode != 0:
        said = (result.stderr or b"").decode("utf-8", "replace").strip()
        return False, f"systemd-run refused (rc={result.returncode}: {said[:300]})"
    return True, f"{unit}.service"


def _child_path() -> list[str]:
    """The pass's ``sys.path``: this checkout's root first, then this process's entries made
    absolute. The pass runs with ``/`` as its cwd, so a relative entry (``''``, ``.``) would name
    ``/`` there, and directories put on its path get no ``.pth`` processing, so an editable
    install's import hook is not installed: neither may be what finds ``hermes_cli``. A
    completing worker's cwd is its workspace, which the completion's cleanup has removed by now:
    a relative entry then names nothing, so it is dropped."""
    from hermes_cli._startup_fast import project_root_str

    try:
        cwd: str | None = os.getcwd()
    except OSError:  # removed (FileNotFoundError), or unreadable: a relative entry names nothing usable
        cwd = None
    kept = (os.path.normpath(os.path.join(cwd or "", entry))
            for entry in sys.path if cwd is not None or os.path.isabs(entry))
    return list(dict.fromkeys([project_root_str(), *kept]))


def _spawn(task_id: str, scratch: str, installs: str, decide: bool = False) -> str:
    """Start :func:`run` in a process that outlives this one, with this process's ``sys.path``
    and ``/`` as its cwd: a user service where systemd can start one
    (:func:`_start_user_service`), else a child handed to init on POSIX, like the detached
    scratch prune, whose stderr goes to the pass's record (a child that dies before its first
    line still says why). *decide*: the pass reads the data root's opt-in itself. Returns how it
    was started, for the record."""
    argv = [sys.executable, "-I", "-B", "-c", _CHILD, task_id, scratch, installs,
            "decide" if decide else "checked", *_child_path()]
    started, detail = _start_user_service(argv, task_id)
    if started:
        return f"as user service {detail}"
    from hermes_cli._subprocess_compat import popen_detached, reap_in_background
    from hermes_constants_scratch_detach import _INTERMEDIATE_WAIT_SECONDS, _TRAMPOLINE

    log_file = _audit_log_file(scratch, installs)
    with contextlib.ExitStack() as stack:
        stderr = subprocess.DEVNULL
        # Not on Windows, where a child holding the file open would block the record's rollover.
        if log_file is not None and sys.platform != "win32":
            with contextlib.suppress(OSError):
                log_file.parent.mkdir(parents=True, exist_ok=True)
                stderr = stack.enter_context(open(log_file, "ab"))
        quiet = {"close_fds": True, "cwd": os.path.abspath(os.sep), "stdin": subprocess.DEVNULL,
                 "stdout": subprocess.DEVNULL, "stderr": stderr}
        if sys.platform == "win32" or os.getpid() == 1:
            reap_in_background(popen_detached(argv, **quiet))  # detached-spawn: ok — must outlive the completing worker
            return f"detached ({detail})"
        # detached-spawn: ok — the intermediate exits at once and hands the pass to init
        intermediate = popen_detached([sys.executable, "-I", "-c", _TRAMPOLINE, *argv], **quiet)
    try:
        intermediate.wait(timeout=_INTERMEDIATE_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        reap_in_background(intermediate)
    return f"detached ({detail})"


def close_lane(conn, task_id: str) -> None:
    """``kanban_db``'s cleanup hook of a completed or archived card, after its transaction: an
    adopted checkout first gets its default closing disposition, then upstream's workspace cleanup
    runs, then this module's pass. ``kanban_db`` binds it as ``_cleanup_workspace``."""
    from hermes_cli.kanban_checkout import default_shipped_disposition
    from hermes_cli.kanban_db_workspace import _cleanup_workspace

    default_shipped_disposition(conn, task_id)
    try:
        _cleanup_workspace(conn, task_id)
    finally:
        schedule(conn, task_id)


def schedule(conn, task_id: str) -> bool:
    """Called once a card's workspace cleanup ran (complete, archive): start the lane-close pass
    when the data root opted in and the card left something it may take (a tagged scratch entry
    or an orphan install state). True when a pass was started; never raises.

    Where the data root opted in, the outcome is one line in the pass's record, written by this
    process once the pass was handed off (so it may follow the pass's own first lines): that it
    was requested and how, that the card left nothing, or why it could not be started (also a
    warning in this process's log). Where it did not, an info line in this process's log names
    the data root it checked. A managed worker of a named profile cannot read the data root's
    config (:func:`_reads_config_of`): it records the request, and the pass records ``off``
    where the root did not opt in."""
    audit = logger
    try:
        from hermes_constants_scratch import _open_prune_log

        from pm.environments import installs_root
        from pm.install_states import orphan_install_states

        installs = installs_root()
        decide = not _reads_config_of(installs.parent)
        if not decide and not enabled(installs.parent):
            logger.info("lane close %s: off (%s has no worktrees.lane_close_cleanup)", task_id, installs.parent)
            return False
        row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
        scratch = _assignee_scratch(row[0] if row else None)
        tagged = bool(scratch and lane_scratch_entries(Path(scratch), task_id))
        if decide and not tagged and not _has_install_states(installs):
            # Nothing a pass could take, whatever the data root says; not on its record, which this
            # process cannot tell is kept (the root may not have opted in).
            logger.info("lane close %s: no pass (no tagged scratch, no install state)", task_id)
            return False
        log_file = _audit_log_file(scratch, str(installs))
        audit = _open_prune_log(log_file) if log_file else logger
        if not decide and not tagged and not orphan_install_states(installs):
            audit.info("lane close %s: no pass (no tagged scratch, no orphan install state)", task_id)
            return False
        if decide:
            how = (f"{_spawn(task_id, scratch, str(installs), True)}, "
                   "which reads the data root's opt-in and orphan rules")
        else:
            how = _spawn(task_id, scratch, str(installs))
        audit.info("lane close %s: pass requested %s (by pid %d)", task_id, how, os.getpid())
        return True
    # health: allow BLE001 -- best-effort hygiene must never fail a completion or an archive
    except Exception as exc:
        audit.warning("lane close %s: could not start the pass (%s: %s)", task_id, type(exc).__name__, exc,
                      exc_info=True)
        return False
    finally:
        with contextlib.suppress(Exception):
            _close_audit(audit)
