"""Task workspace lifecycle: scratch/dir/worktree resolution (incl. git worktree creation), post-completion cleanup with containment guards, worker tmux teardown and the first-use scratch-workspace tip.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Optional
from typing import TYPE_CHECKING
import contextlib
import json
from dataclasses import asdict, replace

from hermes_cli.worktree_registry import (
    SHIPPED_DEFAULT_REASON, Checkout, CheckoutOwner, checkout_records, explicit_preservation, filesystem_identity,
    lifecycle_git, _lifecycle_run,
    lifecycle_common, lifecycle_lock, observe_checkout, save_checkout_records, protect_checkout_registration,
    legacy_hold_fingerprint, source_landed, unrecoverable_content,
)

from hermes_cli.worktree_ops import release_lsp_clients
from utils.git import run_git

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task

_REMOVABLE_KINDS = ("scratch", "worktree")


def _path_key(path: Path | str | None) -> str:
    """Unicode-form-insensitive identity for a filesystem path.

    macOS hands back DECOMPOSED path strings (NFD: ``o`` + U+0308) for names the
    user typed in composed form (NFC: ``ö``) — a OneDrive/FileProvider path like
    ``OneDrive-Persönlich`` round-trips through ``git rev-parse --show-toplevel``
    as NFD while the DB row holds NFC. Raw ``Path`` equality then reports a real
    repo root as "not a repo" purely on Unicode form, so every path identity
    check here goes through this key.
    """
    return unicodedata.normalize("NFC", str(path)) if path is not None else ""

# Statuses after which a task no longer needs a workspace: a child stops
# needing its parent's handoff artifacts, and a sharer stops holding a dir.
_TERMINAL_STATUSES_SQL = "('done', 'archived', 'failed', 'cancelled')"

_ACTIVE_CHILDREN_SQL = (
    "SELECT 1 FROM task_links l "
    "JOIN tasks t ON t.id = l.child_id "
    f"WHERE l.parent_id = ? AND t.status NOT IN {_TERMINAL_STATUSES_SQL} "
    "LIMIT 1"
)

_WORKSPACE_ROW_SQL = "SELECT workspace_kind, workspace_path, branch_name FROM tasks WHERE id = ?"


def _git(repo_root: Path, *args: str, timeout: int) -> subprocess.CompletedProcess:
    """``git -C repo_root args``; never raises on a non-zero exit.

    :func:`noninteractive_repo_git_env` (GHSA-7x36-8jrh-v4pw): the dispatcher runs ``worktree add``
    unattended, which executes the repo's hooks, ``core.fsmonitor`` and smudge filters.
    """
    from hermes_cli.worktree_registry import legacy_mutation_guard
    from hermes_cli._subprocess_compat import FILTER_DISCOVERY_FAILED, workspace_git
    guarded = workspace_git(repo_root, worktree_add=args[:2] == ("worktree", "add"))
    if guarded is None:
        return subprocess.CompletedProcess(["git", "-C", str(repo_root), *args], 1, "", FILTER_DISCOVERY_FAILED)
    with legacy_mutation_guard(repo_root, args) as why:
        if why:
            return subprocess.CompletedProcess(args, 1, "", why)
        return run_git(["-C", str(repo_root), *args], cwd=None, env=guarded[1], timeout=timeout, git=guarded[0])


def _has_active_children(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute(_ACTIVE_CHILDREN_SQL, (task_id,)).fetchone() is not None


_TERMINAL_TASK_SQL = (
    f"SELECT 1 FROM tasks WHERE id = ? AND status IN {_TERMINAL_STATUSES_SQL}"
)


def _is_terminal_task(conn: sqlite3.Connection, task_id: str) -> bool:
    return conn.execute(_TERMINAL_TASK_SQL, (task_id,)).fetchone() is not None


_OTHER_LIVE_PATHS_SQL = (
    "SELECT workspace_path FROM tasks "
    "WHERE id != ? AND workspace_path IS NOT NULL "
    f"AND status NOT IN {_TERMINAL_STATUSES_SQL}"
)
# Sibling boards mint their own ids, so the id being cleaned up here can
# name a different live task there. Do not exclude it.
_ANY_LIVE_PATHS_SQL = (
    "SELECT workspace_path FROM tasks "
    "WHERE workspace_path IS NOT NULL "
    f"AND status NOT IN {_TERMINAL_STATUSES_SQL}"
)


def _conn_uses_path(
    conn: sqlite3.Connection, task_id: str, key: str, *, exclude_task_id: bool = True
) -> bool:
    # Checkout custody outlives task status and may be nested inside execution scratch.
    adopted = conn.execute("SELECT DISTINCT task_id FROM task_events WHERE kind = 'checkout_adopted'")
    for (owner_id,) in adopted:
        record = get_checkout(conn, owner_id)
        if record is not None and Path(_path_key(record.path)).is_relative_to(Path(key)):
            return True
    if exclude_task_id:
        rows = conn.execute(_OTHER_LIVE_PATHS_SQL, (task_id,)).fetchall()
    else:
        rows = conn.execute(_ANY_LIVE_PATHS_SQL).fetchall()
    for row in rows:
        other = row["workspace_path"]
        if not other:
            continue
        try:
            other_key = _path_key(Path(other).expanduser().resolve(strict=False))
        except OSError:
            continue
        if other_key == key:
            return True
    return False


def _sibling_board_db_files(conn: sqlite3.Connection) -> list[Path]:
    """Every other board's ``kanban.db``. Raises ``OSError`` when the set is unknown.

    ``kanban_db_path`` follows ``HERMES_KANBAN_DB`` and would collapse every
    slug onto the pinned file, so the scan uses the on-disk layout: the
    default board at ``<home>/kanban.db`` and named boards at
    ``<home>/kanban/boards/<slug>/kanban.db``.
    """
    from hermes_cli.kanban_db_connect import _main_db_file  # late: import cycle

    current_file = _main_db_file(conn)
    current = Path(current_file).resolve() if current_file else None
    candidates = [_kb.kanban_home() / "kanban.db"]
    root = _kb.boards_root()
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir():
                candidates.append(child / "kanban.db")
    found: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        if not path.is_file():
            continue
        resolved = path.resolve()
        if current is not None and resolved == current:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append(resolved)
    return found


def _other_board_uses_path(db_file: Path, task_id: str, key: str) -> bool:
    uri = db_file.as_uri() + "?mode=ro"
    other = sqlite3.connect(uri, uri=True, timeout=1.0)
    try:
        other.row_factory = sqlite3.Row
        return _conn_uses_path(other, task_id, key, exclude_task_id=False)
    finally:
        other.close()


def _workspace_in_use_by_other(
    conn: sqlite3.Connection, task_id: str, path: Path | str
) -> Optional[str]:
    """Why *path* must be kept: ``"shared"``, ``"unknown"``, or None when free.

    ``gc``, completion and deferred parent cleanup used to ``rmtree`` a shared
    ``workspace_path`` as soon as one of its tasks went terminal. Compare the
    resolved path: a row may store ``~`` or a symlinked spelling.

    The connection covers one board. A ready task on a named board can point
    at the same directory. If that set of databases cannot be read, refuse
    the delete (``"unknown"``) and log the board DB that failed, so one broken
    sibling DB is not reported as a live sharer.
    """
    try:
        key = _path_key(Path(path).expanduser().resolve(strict=False))
    except OSError as exc:
        _kb._log.warning("Cannot resolve workspace %s for task %s: %s", path, task_id, exc)
        return "unknown"
    if not key:
        return None
    try:
        if _conn_uses_path(conn, task_id, key):
            return "shared"
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        _kb._log.warning("Cannot read live workspaces for task %s: %s", task_id, exc)
        return "unknown"
    try:
        siblings = _sibling_board_db_files(conn)
    except OSError as exc:
        _kb._log.warning("Cannot list kanban boards for task %s: %s", task_id, exc)
        return "unknown"
    for db_file in siblings:
        try:
            if _other_board_uses_path(db_file, task_id, key):
                return "shared"
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            _kb._log.warning(
                "Cannot read board db %s for task %s: %s", db_file, task_id, exc,
            )
            return "unknown"
    return None


def _defer_shared_workspace_cleanup(
    conn: sqlite3.Connection, task_id: str, path: Path | str
) -> bool:
    """Skip removal and record why, when *path* may still be used by a live task."""
    reason = _workspace_in_use_by_other(conn, task_id, path)
    if reason is None:
        return False
    if reason == "shared":
        _kb._log.warning(
            "Deferring workspace cleanup for task %s: %s is still used by "
            "another non-terminal task",
            task_id, path,
        )
    else:
        _kb._log.warning(
            "Deferring workspace cleanup for task %s: cannot tell whether "
            "another task still uses %s",
            task_id, path,
        )
    try:
        _kb._append_event(
            conn, task_id, "workspace_cleanup_deferred_shared",
            {"path": str(path), "reason": reason},
        )
    except sqlite3.Error:
        pass
    return True


def _defer_shared_worktree_cleanup(
    conn: sqlite3.Connection, task_id: str, path: Path | str
) -> bool:
    """Defer removing a linked worktree another live task may still use.

    Only a real linked worktree is ever removed, so the sharing scan runs just
    for those.
    """
    wt = Path(path).expanduser()
    return (
        wt.is_dir()
        and _is_linked_worktree_checkout(wt)
        and _defer_shared_workspace_cleanup(conn, task_id, path)
    )


def _lexical_path(path: Path | str) -> Path:
    """Absolute, ``..``-collapsed, NFC form of *path* WITHOUT following symlinks."""
    return Path(_path_key(os.path.abspath(path)))


def _managed_scratch_path_info(p: Path) -> tuple[bool, Optional[str]]:
    """Return whether *p* is managed scratch storage and the matching board.

    *p* must be strictly below a managed root both after resolving symlinks
    AND lexically (as spelled, without resolving). Resolved containment alone
    is not enough: when a root is itself a symlink to a broad directory
    (relocated storage, or a planted link), every path inside the link target
    would resolve "under" the root, so a scratch task naming such a path
    directly would get it rmtree'd. Tasks created through the root are spelled
    through it, so the lexical check keeps them managed. A root's lexical form
    is accepted both as configured and with its anchor (kanban home, or the
    override's parent) resolved, so a process spelling a symlinked home by its
    real path still matches; the managed ``kanban/.../workspaces`` components
    themselves are never resolved for the lexical check.
    """
    try:
        p_abs = p.resolve(strict=False)
    except OSError:
        return False, None
    p_lex = _lexical_path(p)
    # (resolved root, lexical spellings of the root, board)
    roots: list[tuple[Path, tuple[Path, ...], Optional[str]]] = []

    def _add_root(
        anchor: Path, anchor_real: Path, parts: tuple[str, ...], board: Optional[str]
    ) -> None:
        root = anchor.joinpath(*parts)
        with contextlib.suppress(OSError):
            roots.append((
                root.resolve(strict=False),
                (_lexical_path(root), _lexical_path(anchor_real.joinpath(*parts))),
                board,
            ))

    override = os.environ.get("HERMES_KANBAN_WORKSPACES_ROOT", "").strip()
    if override:
        override_root = Path(override).expanduser()
        with contextlib.suppress(OSError):
            override_parent = override_root.parent
            _add_root(
                override_parent,
                override_parent.resolve(strict=False),
                (override_root.name,),
                None,
            )
    try:
        home = _kb.kanban_home()
        # Resolve the shared anchor once, not once per board root.
        home_real = home.resolve(strict=False)
    except OSError:
        home = None
    if home is not None:
        _add_root(home, home_real, ("kanban", "workspaces"), _kb.DEFAULT_BOARD)
        entries: list[Path] = []
        with contextlib.suppress(OSError):
            entries = list((home / "kanban" / "boards").resolve(strict=False).iterdir())
        for entry in entries:
            with contextlib.suppress(OSError):
                if entry.is_dir():
                    _add_root(
                        home, home_real, ("kanban", "boards", entry.name, "workspaces"), entry.name
                    )
    for root, lexical_roots, board in roots:
        if p_abs == root:
            continue
        try:
            if p_abs.is_relative_to(root) and any(
                p_lex != lex and p_lex.is_relative_to(lex) for lex in lexical_roots
            ):
                return True, board
        except ValueError:
            continue
    return False, None


def _scratch_workspace(conn: sqlite3.Connection, task_id: str) -> Optional[Path]:
    """Expanded ``workspace_path`` when the task uses a scratch workspace, else ``None``."""
    row = conn.execute(
        "SELECT workspace_kind, workspace_path FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if not row or row["workspace_kind"] != "scratch" or not row["workspace_path"]:
        return None
    return Path(row["workspace_path"]).expanduser()


def _is_managed_scratch_path(p: Path) -> bool:
    """True iff *p* is a STRICT descendant of a kanban-managed ``workspaces/``
    root (``HERMES_KANBAN_WORKSPACES_ROOT``, ``<kanban_home>/kanban/workspaces``,
    or ``<kanban_home>/kanban/boards/<slug>/workspaces``). A path equal to a
    root is not managed (deleting it would wipe every task's scratch dir);
    ``<kanban_home>/kanban``, ``.../logs`` and ``.../boards/<slug>`` hold
    Hermes' own DB and metadata. :func:`_cleanup_workspace` refuses
    ``rmtree`` outside managed storage — a board ``default_workdir`` on a real
    source tree paired with ``workspace_kind='scratch'`` would otherwise make
    task completion delete user data.

    See #28818.
    """
    return _managed_scratch_path_info(p)[0]


def _cleanup_workspace(conn: sqlite3.Connection, task_id: str) -> None:
    """The card's lane is closed: its workspace (:func:`_cleanup_workspace_dirs`), then, where the
    data root opted in, its tagged scratch and orphan install states (``kanban_lane_close``)."""
    try:
        _cleanup_workspace_dirs(conn, task_id)
    finally:
        from hermes_cli.kanban_lane_close import schedule
        schedule(conn, task_id)


def _cleanup_workspace_dirs(conn: sqlite3.Connection, task_id: str) -> None:
    """Remove a task's scratch workspace dir and kill its stale tmux session.
    Called from :func:`complete_task` and :func:`archive_task` after the transaction commits;
    best-effort so cleanup never blocks completion. ``scratch`` is removed; ``worktree``
    only when provably free of work (clean tree, every commit reachable from a
    remote-tracking ref); ``dir`` is intentionally preserved. An adopted checkout first gets
    its default closing disposition (:func:`default_shipped_disposition`)."""
    default_shipped_disposition(conn, task_id)
    try:
        row = conn.execute(_WORKSPACE_ROW_SQL, (task_id,)).fetchone()
        if not row:
            return
        kind: Optional[str] = row["workspace_kind"]
        path: Optional[str] = row["workspace_path"]
        if kind not in _REMOVABLE_KINDS or not path:
            # Not removable itself, but completing may still unblock a deferred
            # parent scratch cleanup (e.g. a 'dir' child of a scratch parent).
            # See #33774.
            _try_cleanup_parent_workspaces(conn, task_id)
            return
        # Defer while any child is not yet terminal so it can still read
        # handoff artifacts from this workspace.
        if _has_active_children(conn, task_id):
            _kb._log.debug(
                "Deferring %s workspace cleanup for task %s: "
                "active children still need workspace at %s",
                kind, task_id, path,
            )
            return
        # Kill the (dead) tmux worker session BEFORE removing a worktree so a
        # lingering worker never has its cwd deleted from under it.
        if kind == "worktree":
            _cleanup_worker_tmux(conn, task_id)
            if not _defer_shared_worktree_cleanup(conn, task_id, path):
                _cleanup_worktree_workspace(task_id, path, row["branch_name"])
            _try_cleanup_parent_workspaces(conn, task_id)
            return
        wp = Path(path)
        if wp.is_dir():
            # Containment guard: a board's ``default_workdir`` can pair
            # ``workspace_kind='scratch'`` with a user path pointing at a real
            # source tree; without this, completion would rmtree the user's data.
            # See #28818. Containment runs first so an unmanaged dir that is
            # never removed does not pay for (or log) the shared-use scan.
            if _is_managed_scratch_path(wp):
                if not _defer_shared_workspace_cleanup(conn, task_id, path):
                    release_lsp_clients(str(wp))
                    shutil.rmtree(wp, ignore_errors=True)
                    _kb._log.debug("Removed scratch workspace: %s", wp)
            else:
                _kb._log.warning(
                    "Refusing to remove out-of-scratch workspace for task %s: %s "
                    "(workspace_kind='scratch' but path is outside any "
                    "kanban-managed workspaces root)",
                    task_id, wp,
                )
        # Kill the owning worker's tmux session if it is now dead, then let any
        # parent whose children are all done run its deferred cleanup.
        _cleanup_worker_tmux(conn, task_id)
        # After cleaning up this task's workspace, check if any parent tasks now have all children done —
        # their deferred cleanup can proceed (#33774).
        _try_cleanup_parent_workspaces(conn, task_id)
    except Exception:
        pass  # best-effort — never block completion


def _cleanup_worktree_workspace(
    task_id: str, path: str, branch_name: Optional[str] = None
) -> None:
    """Terminal transitions retain physical checkout custody for explicit reconciliation.

    Legacy paths have no verified custody record. Managed paths require fresh controller
    gates and Trash receipts. Neither can be retired by the old best-effort remover.
    """
    _kb._log.info("Retaining checkout %s for task %s (%s): explicit lifecycle reconciliation required",
                  path, task_id, branch_name or "unknown source ref")


def _try_cleanup_parent_workspaces(conn: sqlite3.Connection, task_id: str) -> None:
    """Run the deferred cleanup of any parent scratch/worktree workspace whose
    children are now all done/archived/failed/cancelled (called after each
    child completes).

    See #33774.
    """
    try:
        parents = conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id = ?",
            (task_id,),
        ).fetchall()
        for (parent_id,) in parents:
            row = conn.execute(_WORKSPACE_ROW_SQL, (parent_id,)).fetchone()
            if (
                not row
                or row["workspace_kind"] not in _REMOVABLE_KINDS
                or not row["workspace_path"]
                or not _is_terminal_task(conn, parent_id)
                or _has_active_children(conn, parent_id)
            ):
                continue
            ws_path = row["workspace_path"]
            if row["workspace_kind"] == "worktree":
                if _defer_shared_worktree_cleanup(conn, parent_id, ws_path):
                    continue
                _cleanup_worktree_workspace(parent_id, ws_path, row["branch_name"])
                continue
            wp = Path(ws_path)
            if not wp.is_dir():
                continue
            if _is_managed_scratch_path(wp):
                if _defer_shared_workspace_cleanup(conn, parent_id, ws_path):
                    continue
                release_lsp_clients(str(wp))
                shutil.rmtree(wp, ignore_errors=True)
                _kb._log.debug("Deferred cleanup: removed parent %s scratch workspace: %s", parent_id, wp)
    except Exception:
        pass  # best-effort


def _cleanup_worker_tmux(conn: sqlite3.Connection, task_id: str) -> None:
    """Kill the tmux session associated with a task's assignee, if dead."""
    try:
        row = conn.execute(
            "SELECT assignee FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row or not row["assignee"]:
            return
        # Workers named swarm1-12 use tmux sessions named swarm-swarm1 etc.
        session = f"swarm-{row['assignee']}"
        out = subprocess.run(
            ["tmux", "list-panes", "-t", session, "-F", "#{pane_dead}"],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5,
            check=False,
        )
        if out.stdout.strip() == "1":
            subprocess.run(["tmux", "kill-session", "-t", session], capture_output=True, timeout=5, check=False)
            _kb._log.debug("Killed stale tmux session: %s", session)
    except Exception:
        pass  # best-effort — never block completion


_SCRATCH_TIP_SENTINEL_NAME = ".scratch_tip_shown"


_SCRATCH_TIP_MESSAGE = (
    "scratch workspaces are ephemeral — they're deleted when the task "
    "completes. Use --workspace worktree: (git worktree) or "
    "--workspace dir:/abs/path (existing dir) to preserve worker output."
)


def _scratch_tip_sentinel_path() -> Path:
    """Path to the per-install scratch-workspace-tip sentinel file."""
    return _kb.kanban_home() / _SCRATCH_TIP_SENTINEL_NAME


def _scratch_tip_shown() -> bool:
    """True iff the scratch-workspace tip was already emitted on this install.
    Best-effort — any error re-emits, the safer failure mode for a help message."""
    try:
        return _scratch_tip_sentinel_path().exists()
    except OSError:
        return False


def _mark_scratch_tip_shown() -> None:
    """Touch the sentinel so future scratch workspaces stay silent. Best-effort:
    a failure means the tip may appear once more, preferable to crashing dispatch."""
    try:
        path = _scratch_tip_sentinel_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except OSError:
        pass


def _maybe_emit_scratch_tip(
    conn: sqlite3.Connection,
    task_id: str,
    workspace_kind: Optional[str],
) -> None:
    """Emit the first-use scratch-workspace tip once per install, right after a
    scratch workspace is materialized. No-op for ``worktree``/``dir`` (preserved
    by design) and once the sentinel exists."""
    if (workspace_kind or "scratch") != "scratch" or _scratch_tip_shown():
        return
    try:
        _kb._log.warning("kanban: %s (task %s)", _SCRATCH_TIP_MESSAGE, task_id)
        with _kb.write_txn(conn):
            _kb._append_event(
                conn, task_id, "tip_scratch_workspace",
                {"message": _SCRATCH_TIP_MESSAGE},
            )
    except Exception:
        # Best-effort — never block the spawn loop over a help message.
        pass
    finally:
        _mark_scratch_tip_shown()


# ---------------------------------------------------------------------------
# Workspace resolution
# ---------------------------------------------------------------------------

def _git_toplevel(path: Path) -> Optional[Path]:
    """Return the git toplevel containing ``path``, or ``None`` if not in a repo."""
    out = _kb._git_out(path, "rev-parse", "--show-toplevel")
    if out is None:
        return None
    try:
        return Path(out).expanduser().resolve()
    except Exception:
        return Path(out).expanduser()


def _git_branch_exists(repo_root: Path, branch_name: str) -> bool:
    try:
        result = _git(repo_root, "show-ref", "--verify", f"refs/heads/{branch_name}", timeout=30)
    except Exception:
        return False
    return result.returncode == 0


def _git_abs_path(path: Path, flag: str) -> Optional[Path]:
    out = _kb._git_out(path, "rev-parse", "--path-format=absolute", flag)
    return Path(out).expanduser().resolve(strict=False) if out else None


def _git_common_dir(path: Path) -> Optional[Path]:
    return _git_abs_path(path, "--git-common-dir")


def _git_current_branch(path: Path) -> Optional[str]:
    return _kb._git_out(path, "branch", "--show-current")


def _is_linked_worktree_checkout(path: Path) -> bool:
    """True when *path* is a linked worktree (git-dir differs from common-dir).

    One ``rev-parse`` call answers both directories.
    """
    out = _kb._git_out(
        path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"
    )
    lines = out.splitlines() if out else []
    return len(lines) == 2 and (
        Path(lines[0]).resolve(strict=False) != Path(lines[1]).resolve(strict=False)
    )


def _nearest_existing_path(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _repo_root_for_worktree_target(path: Path) -> Optional[Path]:
    current = _nearest_existing_path(path).resolve(strict=False)
    while True:
        repo_root = _git_toplevel(current)
        if repo_root is not None:
            return repo_root
        if current == current.parent:
            return None
        current = current.parent


def preflight_worktree_path(workspace_path: str, branch_name: Optional[str]) -> None:
    """Refuse at creation a worktree path the dispatcher could never resolve.

    The creating controller still holds the context to fix the path; a dispatch-time
    failure lands on a worker that cannot (spawn_failed, then gave_up). Mirrors the
    branches of ``_resolve_worktree_workspace`` without touching git state."""
    requested = Path(workspace_path).expanduser()
    if not requested.is_absolute():
        raise ValueError(f"worktree path {workspace_path!r} must be absolute")
    if requested.exists() and _is_linked_worktree_checkout(requested):
        # Compare as create_task stores it; a detached checkout matches no branch.
        wanted = (branch_name or "").strip() or None
        actual = _git_current_branch(requested)
        if actual and wanted == actual:
            _refuse_owned_checkout(requested)
            return
        if _repo_root_for_worktree_target(requested.parent) is not None:
            return
        if not actual:
            raise ValueError(
                f"worktree path {requested} is a detached checkout; switch it to a branch "
                "first, or point workspace_path at its repo root for a fresh worktree"
            )
        raise ValueError(
            f"worktree path {requested} is an existing checkout of branch {actual!r}; "
            f"pass branch_name={actual!r} to reuse it, or point workspace_path at its "
            "repo root for a fresh worktree"
        )
    repo_root = _git_toplevel(requested) if requested.exists() else None
    if repo_root is not None and _path_key(requested.resolve(strict=False)) == _path_key(repo_root):
        return
    if _repo_root_for_worktree_target(requested.parent) is None:
        raise ValueError(
            f"worktree path {workspace_path!r} is not inside a git repo and is not a repo "
            "root or existing checkout; point it at the repo root, or prepare the checkout first"
        )


def _refuse_owned_checkout(checkout: Path) -> None:
    """A checkout another task holds in custody can't be reused by a new task: dispatch's
    ``adopt_checkout`` refuses any record with a different owner. Read-only, no lock."""
    try:
        records = checkout_records(lifecycle_common(checkout))
    except (OSError, ValueError, subprocess.SubprocessError):
        return  # unreadable custody is dispatch's to judge; don't refuse on a guess
    resolved = str(checkout.resolve())
    record = records.get(resolved)
    if record is not None:
        raise ValueError(
            f"worktree path {checkout} is already in another task's custody; transfer or "
            "share it explicitly, or point workspace_path at its repo root for a fresh worktree"
        )


def _ensure_git_worktree(repo_root: Path, target: Path, branch_name: str) -> None:
    """Materialize ``target`` as a linked git worktree under ``repo_root``."""
    target = target.expanduser()
    repo_common = _git_common_dir(repo_root)
    if target.exists() and repo_common is not None and _path_key(_git_common_dir(target)) == _path_key(repo_common):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if _git_branch_exists(repo_root, branch_name):
        args = ["worktree", "add", str(target), branch_name]
    else:
        args = ["worktree", "add", "-b", branch_name, str(target), "HEAD"]
    result = _git(repo_root, *args, timeout=60)
    if result.returncode != 0:
        stderr = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"git worktree add failed for {target} on branch {branch_name}: {stderr}"
        )


def _anchored_worktree(repo_root: Path, task_id: str, branch_name: str) -> tuple[Path, str]:
    """Materialize the canonical ``<repo>/.worktrees/<task-id>`` worktree."""
    target = repo_root / ".worktrees" / task_id
    _ensure_git_worktree(repo_root, target, branch_name)
    return target, branch_name


def _resolve_worktree_workspace(task: Task, *, board: Optional[str] = None) -> tuple[Path, str]:
    """Resolve + materialize a linked git worktree for ``task``. With no
    ``task.workspace_path`` the anchor is the board's ``default_workdir`` so
    every worktree lands under a board-owned repo (``<repo>/.worktrees/<id>``)
    instead of the dispatcher's incidental CWD (whatever dir the gateway was
    launched from); with no anchor configured we fail loudly rather than guess."""
    branch_name = (task.branch_name or "").strip() or f"wt/{task.id}"
    if not task.workspace_path:
        board_slug = board if board else _kb.get_current_board()
        board_default = (_kb.read_board_metadata(board_slug).get("default_workdir") or "").strip()
        if not board_default:
            raise ValueError(
                f"task {task.id} has workspace_kind=worktree but no workspace_path, "
                f"and board {board_slug!r} has no default_workdir set. Set a board "
                "default workdir (a git repo) or create the task with "
                "--workspace worktree:<absolute-repo-path>."
            )
        anchor = Path(board_default).expanduser()
        if not anchor.is_absolute():
            raise ValueError(
                f"board {board_slug!r} default_workdir {board_default!r} is not "
                "absolute; use an absolute path to a git repo"
            )
        repo_root = _git_toplevel(anchor)
        if repo_root is None:
            raise ValueError(
                f"task {task.id} has workspace_kind=worktree but board "
                f"{board_slug!r} default_workdir {board_default!r} is not inside a git repo"
            )
        return _anchored_worktree(repo_root, task.id, branch_name)

    requested = Path(task.workspace_path).expanduser()
    if not requested.is_absolute():
        raise ValueError(
            f"task {task.id} has non-absolute worktree path "
            f"{task.workspace_path!r}; use an absolute path"
        )
    requested_resolved = requested.resolve(strict=False)

    if requested.exists() and _is_linked_worktree_checkout(requested):
        actual_branch = _git_current_branch(requested)
        if actual_branch == branch_name:
            return requested_resolved, actual_branch
        # The requested path is an existing checkout of a DIFFERENT task's
        # branch (decompose children inherit the root's workspace_path
        # verbatim, so siblings all point here). Reusing it would run this task
        # on the other task's branch — silent cross-task provenance corruption,
        # unsafe under concurrency — so fall back to our own worktree.
        fallback_root = _repo_root_for_worktree_target(requested.parent)
        if fallback_root is not None:
            fallback = fallback_root / ".worktrees" / task.id
            if _path_key(fallback.resolve(strict=False)) != _path_key(requested_resolved):
                _ensure_git_worktree(fallback_root, fallback, branch_name)
                return fallback.resolve(strict=False), branch_name
        raise ValueError(
            f"task {task.id}: branch ownership conflict at {requested_resolved}: "
            f"expected {branch_name!r}, found {actual_branch!r}; explicitly adopt "
            "the checkout or choose an unoccupied path"
        )

    repo_root = _git_toplevel(requested)
    if repo_root is not None and _path_key(requested_resolved) == _path_key(repo_root):
        return _anchored_worktree(repo_root, task.id, branch_name)

    repo_root = _repo_root_for_worktree_target(requested.parent)
    if repo_root is None:
        raise ValueError(
            f"task {task.id} worktree path {task.workspace_path!r} is not inside a git repo "
            "and does not point at a git repo root"
        )
    _ensure_git_worktree(repo_root, requested, branch_name)
    return requested, branch_name


def resolve_workspace(task: Task, *, board: Optional[str] = None) -> Path:
    """Resolve (and create if needed) the workspace for a task.

    ``scratch``: ``<board-root>/workspaces/<id>/`` — path-stable across the
    dispatcher and every profile worker. ``dir``: ``workspace_path``, created
    if missing; MUST be absolute (relative paths would resolve against the
    dispatcher's CWD — confused-deputy traversal). ``worktree``: a linked git
    worktree; a repo-root ``workspace_path`` anchors ``<repo>/.worktrees/<id>``,
    a concrete path is created/reused, none -> the board's ``default_workdir``
    (raises if unset rather than guessing). Persist via ``set_workspace_path``.
    """
    kind = task.workspace_kind or "scratch"
    if kind == "worktree":
        return _resolve_worktree_workspace(task, board=board)[0]
    if kind == "scratch" and not task.workspace_path:
        p = _kb.workspaces_root(board=board) / task.id
    elif kind == "scratch":
        # Legacy explicit-path scratch tasks get the same absolute-path guard
        # as dir: — same threat model.
        p = Path(task.workspace_path).expanduser()
        if not p.is_absolute():
            raise ValueError(
                f"task {task.id} has non-absolute workspace_path "
                f"{task.workspace_path!r}; workspace paths must be absolute"
            )
    elif kind == "dir":
        if not task.workspace_path:
            raise ValueError(f"task {task.id} has workspace_kind=dir but no workspace_path")
        p = Path(task.workspace_path).expanduser()
        if not p.is_absolute():
            raise ValueError(
                f"task {task.id} has non-absolute workspace_path "
                f"{task.workspace_path!r}; use an absolute path "
                f"(relative paths are ambiguous against the dispatcher's CWD)"
            )
    else:
        raise ValueError(f"unknown workspace_kind: {kind}")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _set_task_column(conn: sqlite3.Connection, task_id: str, column: str, value: str) -> None:
    with _kb.write_txn(conn):
        conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, task_id))


def set_workspace_path(conn: sqlite3.Connection, task_id: str, path: Path | str) -> None:
    _set_task_column(conn, task_id, "workspace_path", str(path))


def set_branch_name(conn: sqlite3.Connection, task_id: str, branch_name: str) -> None:
    _set_task_column(conn, task_id, "branch_name", str(branch_name))


def _checkout_owner(conn: sqlite3.Connection, task_id: str) -> CheckoutOwner:
    files = [file for _, name, file in conn.execute("PRAGMA database_list") if name == "main"]
    if not files or not files[0]:
        raise ValueError("Checkout ownership requires a durable board database")
    if _kb.get_task(conn, task_id) is None:
        raise ValueError(f"Unknown checkout owner task {task_id}")
    return CheckoutOwner(str(Path(files[0]).resolve()), task_id)


def _checkout_authority(conn: sqlite3.Connection, task_id: str, expected_run_id: int | None) -> None:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown task {task_id}")
    if expected_run_id is not None and row["current_run_id"] != expected_run_id:
        raise ValueError("Stale checkout run identity")
    if expected_run_id is None and _kb._claim_is_live(row):
        raise _kb.LiveClaimError(task_id)


def get_checkout(conn: sqlite3.Connection, task_id: str) -> Checkout | None:
    """Actual checkout custody; absent on legacy tasks, never inferred from scratch."""
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'checkout_adopted' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if row is None:
        return None
    value = json.loads(row["payload"])
    return checkout_records(Path(value["common"]))[value["path"]]


def adopt_checkout(conn: sqlite3.Connection, task_id: str, path: Path | str, *,
                   expected_run_id: int | None = None) -> Checkout:
    """Adopt the actual checkout without replacing execution scratch or clearing prose holds.

    Repository custody is written pending before the board event. An interrupted adoption
    remains protected; repeating the same adoption completes it without duplicating events.
    """
    owner = _checkout_owner(conn, task_id)
    observed = observe_checkout(Path(path), owner)
    common = Path(observed.common)
    with lifecycle_lock(common), _kb.write_txn(conn):
        _checkout_authority(conn, task_id, expected_run_id)
        records = checkout_records(common)
        previous = get_checkout(conn, task_id)
        if previous is not None and previous.path != observed.path:
            raise ValueError("Task already owns a different checkout; transfer or dispose it explicitly")
        record = records.get(observed.path)
        if record is not None:
            if record.owner != owner:
                raise ValueError("Checkout already owned; use explicit share or transfer")
            for field in ("common", "path", "admin", "branch", "path_identity", "admin_identity", "common_identity"):
                if getattr(record, field) != getattr(observed, field):
                    raise ValueError(f"Checkout {field} drift; adoption refused")
            if record.state != "pending":
                return record
        else:
            record = observed
            if any(r.feature == record.feature and r.path != record.path for r in records.values()):
                raise ValueError("Feature already has a checkout; explicit successor mapping required")
            records[record.path] = record
            save_checkout_records(common, records)
        record = replace(record, managed_lock=protect_checkout_registration(record))
        records[record.path] = record
        save_checkout_records(common, records)
        if previous is None:
            _kb._append_event(conn, task_id, "checkout_adopted", asdict(record))
    # A failed board COMMIT leaves pending protection; never publish ready beforehand.
    with lifecycle_lock(common):
        records = checkout_records(common)
        current = records[record.path]
        if current != record:
            raise ValueError("Checkout changed during adoption; retained pending reconciliation")
        ready = replace(record, state="ready")
        records[ready.path] = ready
        save_checkout_records(common, records)
    return ready


def adopt_task_checkout(conn: sqlite3.Connection, task_id: str, path: Path | str, *,
                        expected_run_id: int | None = None) -> Checkout:
    """Bind an existing linked checkout to a worktree task: custody, then its path and branch.

    For a task whose worker could not start on its own path (not a repo, branch ownership
    conflict): the next dispatch reuses this checkout because path and branch now agree.
    Refuses a live-claimed task and a checkout another task owns (``adopt_checkout``). Passing
    ``expected_run_id`` skips the live-claim refusal: only that run's own worker may pass it."""
    task = _kb.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"Unknown task {task_id}")
    if task.workspace_kind != "worktree":
        raise ValueError("only a worktree task can adopt a checkout")
    checkout = Path(path).expanduser()
    # A subdirectory of a checkout also reads as linked; custody needs the checkout root.
    if not (checkout.is_absolute() and checkout.exists() and _is_linked_worktree_checkout(checkout)
            and _path_key(_git_toplevel(checkout)) == _path_key(checkout.resolve())):
        raise ValueError("path must be an existing linked git checkout (absolute)")
    if not _git_current_branch(checkout):
        raise ValueError("checkout has no current branch; switch it to a branch first")
    record = adopt_checkout(conn, task_id, checkout, expected_run_id=expected_run_id)
    set_workspace_path(conn, task_id, record.path)
    # The branch custody observed, not a second read that a concurrent switch could move.
    set_branch_name(conn, task_id, record.branch.removeprefix("refs/heads/"))
    return record


def set_checkout_disposition(
    conn: sqlite3.Connection, task_id: str, *, expected_revision: int,
    physical: str, source: str, reason: str, source_hold: str | None = None, physical_hold: str | None = None,
    expected_run_id: int | None = None,
    resolve_legacy_hold: str | None = None,
) -> Checkout:
    """Request custody disposition, never removal. Explicit holds survive all task statuses."""
    if physical not in {"retain", "trash"} or source not in {"retain", "retire"} or not reason.strip():
        raise ValueError("Disposition needs retain/trash, retain/retire and a concrete reason")
    current = get_checkout(conn, task_id)
    if current is None:
        raise ValueError("Adopt the actual checkout before requesting disposition")
    common = Path(current.common)
    with lifecycle_lock(common), _kb.write_txn(conn):
        _checkout_authority(conn, task_id, expected_run_id)
        records = checkout_records(common)
        current = records[current.path]
        if current.owner != _checkout_owner(conn, task_id) or current.revision != expected_revision:
            raise ValueError("Checkout owner or revision drift")
        if current.state != "ready":
            raise ValueError("Checkout custody is pending or already acted upon")
        observed = observe_checkout(Path(current.path), current.owner, allow_detached=True)
        # A detached HEAD keeps its custody: the recorded branch is no longer what the checkout
        # holds, so it can only be left alone, and reconcile requires the detached commit to
        # survive on a ref before it trashes the tree.
        detached = not observed.branch
        if detached and source != "retain":
            raise ValueError(f"Checkout HEAD is detached, so it no longer holds {current.branch}; "
                             "source retirement is refused: request --source retain")
        branch = () if detached else ("branch",)
        for field in ("common", "path", "admin", *branch, "path_identity", "admin_identity", "common_identity"):
            if getattr(current, field) != getattr(observed, field):
                raise ValueError(f"Checkout {field} drift")
        releases = dict(current.legacy_releases)
        if resolve_legacy_hold is not None:
            task = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
            related = [dict(row) for table in ("task_comments", "task_events", "task_runs")
                       for row in conn.execute(f"SELECT * FROM {table} WHERE task_id = ?", (task_id,))]
            digest = legacy_hold_fingerprint(task, related)
            if not digest or digest != resolve_legacy_hold:
                raise ValueError("Legacy hold fingerprint changed; obtain a fresh report")
            releases[f"{current.owner.db}#{task_id}"] = digest
        updated = replace(current, tip=observed.tip, physical=physical, source=source,
                          reason=reason.strip(), source_hold=current.source_hold if source_hold is None else source_hold.strip(),
                          physical_hold=current.physical_hold if physical_hold is None else physical_hold.strip(), revision=current.revision + 1,
                          legacy_releases=tuple(sorted(releases.items())),
                          state="pending")
        records[current.path] = updated
        save_checkout_records(common, records)
        _kb._append_event(conn, task_id, "checkout_requested", asdict(updated))
    with lifecycle_lock(common):
        records = checkout_records(common)
        if records[updated.path] != updated:
            raise ValueError("Checkout changed while recording disposition")
        updated = replace(updated, state="ready")
        records[updated.path] = updated
        save_checkout_records(common, records)
    return updated


def default_shipped_disposition(conn: sqlite3.Connection, task_id: str) -> None:
    """After a card closes, retire a checkout its owner never gave a disposition when the
    tree holds nothing unrecoverable, the branch has landed, and the card carries no active
    structured hold (``worktree_registry._HOLD``). Anything else, or any probe failure, keeps
    the retain receipt the transition already wrote; each reconcile report retries it
    (``worktree_gc.retry_shipped_defaults``). The reconciler lets this default answer only the
    owner card's own earlier words, never another card's.
    """
    try:
        record = get_checkout(conn, task_id)
        if (record is None or record.state != "ready" or record.owner != _checkout_owner(conn, task_id)
                or (record.physical, record.source, record.reason) != ("retain", "retain", Checkout.reason)
                or record.holders or record.source_hold or record.physical_hold):
            return
        task = dict(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
        related = [dict(row) for table in ("task_comments", "task_events", "task_runs")
                   for row in conn.execute(f"SELECT * FROM {table} WHERE task_id = ?", (task_id,))]
        if explicit_preservation(task, related):
            return
        tip = lifecycle_git(record.path, "rev-parse", "--verify", record.branch + "^{commit}").strip()
        if unrecoverable_content(record.path) or not all(
                source_landed(record.path, tip, main) for main in ("refs/heads/main", "refs/remotes/origin/main")):
            return
        set_checkout_disposition(conn, task_id, expected_revision=record.revision,
                                 physical="trash", source="retire", reason=SHIPPED_DEFAULT_REASON)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        _kb._log.warning("Checkout for task %s keeps its retain disposition: %s", task_id, exc)


def _record_checkout_transition(conn: sqlite3.Connection, task_id: str, transition: str) -> None:
    """Write the disposition receipt in the SAME transaction as terminal/park events."""
    if transition not in {"completed", "scheduled", "blocked", "archived", "gave_up", "failed", "cancelled"}:
        return
    task = _kb.get_task(conn, task_id)
    declared = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'checkout_adopted' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if declared is None and task.workspace_kind != "worktree":
        return
    payload = {
        "version": 1, "revision": 0, "owner": asdict(_checkout_owner(conn, task_id)),
        "path": task.workspace_path if task.workspace_kind == "worktree" else None,
        "physical": "retain", "source": "retain",
        "reason": "Legacy checkout identity is undeclared; owner must adopt before cleanup",
    }
    if declared is not None:
        try:
            declaration = json.loads(declared["payload"])
            payload["path"] = declaration["path"]
            payload["common"] = declaration["common"]
            record = get_checkout(conn, task_id)
            payload = asdict(record)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            payload["reason"] = "Declared checkout custody unknown; reconcile before cleanup"
            payload["error"] = str(exc)
    payload["transition"] = transition
    conn.execute(
        "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
        (task_id, "checkout_disposition", json.dumps(payload), int(time.time())),
    )


def _reattach_detached_checkout(record: Checkout) -> dict | None:
    """Put a recorded checkout whose HEAD a worker detached back on its custody branch.

    Workers have run ``git checkout --detach`` in their dispatcher worktree to free the branch
    for a second checkout; the next respawn then died on ``symbolic-ref HEAD``. Only the exact
    recorded checkout is touched, and never so that work moves or is lost: a missing branch is
    recreated at HEAD, an existing one is switched to when it points at HEAD, or when it already
    contains HEAD and the tree has no tracked changes. A branch checked out in another worktree
    stays refused (git's own check): two checkouts must never share one branch. Returns the
    repair made, or None when HEAD is already on a branch.
    """
    path = Path(record.path)
    probe = _lifecycle_run(path, "symbolic-ref", "-q", "HEAD")
    if probe.returncode != 1:  # attached (0), or an error observe_checkout reports as before
        return None
    branch = record.branch.removeprefix("refs/heads/")
    with lifecycle_lock(Path(record.common)):
        admin = Path(lifecycle_git(path, "rev-parse", "--absolute-git-dir").strip())
        if (filesystem_identity(path) != record.path_identity or str(admin.resolve()) != record.admin
                or filesystem_identity(admin) != record.admin_identity):
            raise ValueError("Recorded checkout identity drift; refusing to re-attach its HEAD")
        head = lifecycle_git(path, "rev-parse", "--verify", "HEAD^{commit}").strip()
        tip = _lifecycle_run(path, "rev-parse", "--verify", "-q", record.branch + "^{commit}")
        if tip.returncode:
            args, how = ("switch", "--no-track", "-c", branch), "recreated at HEAD"
        elif tip.stdout.strip() == head:
            args, how = ("switch", branch), "re-attached at HEAD"
        elif _lifecycle_run(path, "merge-base", "--is-ancestor", head, tip.stdout.strip()).returncode:
            raise ValueError(
                f"Checkout {path} has a detached HEAD {head[:12]} with commits that are not on "
                f"{branch}; keep them on a branch (git branch <name> {head[:12]}), then "
                f"`git switch {branch}` there")
        elif not lifecycle_git(path, "status", "--porcelain", "--untracked-files=no").strip():
            args, how = ("switch", branch), "switched to the branch tip"
        else:
            raise ValueError(
                f"Checkout {path} has a detached HEAD {head[:12]} with uncommitted changes and "
                f"{branch} points elsewhere; commit or stash them, then `git switch {branch}` there")
        result = _lifecycle_run(path, *args)
        if result.returncode:
            raise ValueError(f"Checkout {path} has a detached HEAD and could not return to "
                             f"{branch}: {result.stderr.strip()}")
    return {"path": record.path, "branch": record.branch, "detached_head": head, "repair": how}


def resolve_task_checkout(conn: sqlite3.Connection, task: Task, *, board: str | None = None
                          ) -> tuple[Path, str]:
    """Native materialization captures custody before a dispatcher can launch its worker."""
    record = get_checkout(conn, task.id)
    if record is not None:
        owner = _checkout_owner(conn, task.id)
        if owner != record.owner and owner not in record.holders:
            raise ValueError("Checkout was transferred; this task no longer owns it")
        if record.state == "ready" and (repair := _reattach_detached_checkout(record)):
            _kb._log.warning("Task %s checkout %s: detached HEAD %s", task.id, record.path, repair["repair"])
            with _kb.write_txn(conn):
                _kb._append_event(conn, task.id, "checkout_reattached", repair, run_id=task.current_run_id)
        actual = observe_checkout(Path(record.path), owner)
        if (record.state != "ready" or actual.branch != record.branch
                or actual.path_identity != record.path_identity or actual.admin_identity != record.admin_identity
                or actual.common_identity != record.common_identity):
            raise ValueError("Recorded checkout identity drift; refusing another worktree")
        return Path(record.path), record.branch.removeprefix("refs/heads/")
    path, branch = _resolve_worktree_workspace(task, board=board)
    adopt_checkout(conn, task.id, path, expected_run_id=task.current_run_id)
    return path, branch


def transfer_checkout(
    conn: sqlite3.Connection, task_id: str, successor_conn: sqlite3.Connection,
    successor_id: str, *, expected_revision: int, reason: str, share: bool = False,
    expected_run_id: int | None = None,
) -> Checkout:
    """Explicit cross-board succession/sharing, preserving feature identity and every hold.

    Two board commits cannot be atomic. Pending repository custody fences every cleaner
    until both audit events are durable. Interrupted transitions require reconciliation.
    """
    if not reason.strip():
        raise ValueError("Successor ownership requires a concrete reason")
    record = get_checkout(conn, task_id)
    if record is None:
        raise ValueError("Adopt checkout before assigning a successor")
    successor = _checkout_owner(successor_conn, successor_id)
    common = Path(record.common)
    with lifecycle_lock(common):
        records = checkout_records(common)
        record = records[record.path]
        if record.owner != _checkout_owner(conn, task_id) or record.revision != expected_revision:
            raise ValueError("Checkout owner or revision drift")
        if record.state != "ready" or successor == record.owner:
            raise ValueError("Checkout is pending or successor is already the owner")
        previous = get_checkout(successor_conn, successor_id)
        if previous is not None and previous.path != record.path:
            raise ValueError("Successor already owns another checkout")
        with _kb.write_txn(successor_conn):
            _checkout_authority(successor_conn, successor_id, None)
        holders = tuple(dict.fromkeys((*record.holders, successor))) if share else tuple(
            owner for owner in record.holders if owner != successor)
        updated = replace(
            record, owner=record.owner if share else successor, holders=holders,
            former_owners=record.former_owners if share else tuple(dict.fromkeys(
                (*record.former_owners, record.owner))),
            physical="retain", source="retain", reason=reason.strip(),
            revision=record.revision + 1, state="pending",
        )
        with _kb.write_txn(conn):
            _checkout_authority(conn, task_id, expected_run_id)
            records[record.path] = updated
            save_checkout_records(common, records)
            _kb._append_event(conn, task_id, "checkout_shared" if share else "checkout_transferred",
                              asdict(updated))
        with _kb.write_txn(successor_conn):
            _checkout_authority(successor_conn, successor_id, None)
            if previous is None:
                _kb._append_event(successor_conn, successor_id, "checkout_adopted", asdict(updated))
            _kb._append_event(successor_conn, successor_id, "checkout_received", asdict(updated))
        updated = replace(updated, state="ready")
        records[record.path] = updated
        save_checkout_records(common, records)
    return updated


def recover_checkout(conn: sqlite3.Connection, task_id: str, *, expected_revision: int,
                     reason: str) -> Checkout:
    """Accept an operator-restored exact checkout; never recreate or overwrite its data.

    A new revision retains both resources; old apply receipts cannot authorize it.
    """
    if not reason.strip():
        raise ValueError("Recovery requires an accountable reason")
    record = get_checkout(conn, task_id)
    if record is None:
        raise ValueError("No recorded checkout to recover")
    common = Path(record.common)
    with lifecycle_lock(common), _kb.write_txn(conn):
        _checkout_authority(conn, task_id, None)
        records = checkout_records(common)
        record = records[record.path]
        if record.owner != _checkout_owner(conn, task_id) or record.revision != expected_revision:
            raise ValueError("Checkout owner or revision drift")
        observed = observe_checkout(Path(record.path), record.owner)
        for field in ("common", "path", "admin", "branch", "tip", "path_identity", "admin_identity", "common_identity"):
            if getattr(record, field) != getattr(observed, field):
                raise ValueError(f"Restored checkout {field} does not match custody")
        if protect_checkout_registration(record) != record.managed_lock:
            raise ValueError("Restored checkout lock does not match custody")
        updated = replace(record, physical="retain", source="retain", reason=reason.strip(),
                          revision=record.revision + 1, state="pending")
        records[record.path] = updated
        save_checkout_records(common, records)
        _kb._append_event(conn, task_id, "checkout_recovered", asdict(updated))
    with lifecycle_lock(common):
        records = checkout_records(common)
        if records[updated.path] != updated:
            raise ValueError("Checkout changed during recovery")
        updated = replace(updated, state="ready")
        records[updated.path] = updated
        save_checkout_records(common, records)
    return updated


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
