"""Checkout custody of Kanban tasks (fork): which linked git checkout a task owns, who may take
it over, and what may happen to it once the card closes.

A task records the real checkout it owns in the repository's custody ledger
(``worktree_custody``) and as board events. Closing a card never removes a checkout: it writes a
disposition receipt, and ``hermes worktree reconcile`` (``worktree_reconcile``) retires checkouts under
its own gates. ``kanban_db_workspace`` calls in here; it re-exports the public names, which
``worktree_custody_cmd``, ``worktree_reconcile`` and the rook-controller plugin import from there.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from hermes_cli.worktree_custody import (
    SHIPPED_DEFAULT_REASON, Checkout, CheckoutOwner, checkout_records, explicit_preservation, filesystem_identity,
    lifecycle_git, _lifecycle_run,
    lifecycle_common, lifecycle_lock, observe_checkout, save_checkout_records, protect_checkout_registration,
    legacy_hold_fingerprint, source_landed, unrecoverable_content,
)

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task


def retains_checkout(task_id: str, path: str, branch_name: Optional[str]) -> bool:
    """Whether a closed task's checkout stays on disk for explicit reconciliation: always.

    Legacy paths have no verified custody record. Managed paths require fresh controller
    gates and Trash receipts. Neither can be retired by the old best-effort remover."""
    _kb._log.info("Retaining checkout %s for task %s (%s): explicit lifecycle reconciliation required",
                  path, task_id, branch_name or "unknown source ref")
    return True


def custody_under(conn: sqlite3.Connection, key: str) -> bool:
    """Whether a checkout this board adopted lies at or below path key *key*. Custody outlives
    task status and may be nested inside execution scratch."""
    adopted = conn.execute("SELECT DISTINCT task_id FROM task_events WHERE kind = 'checkout_adopted'")
    for (owner_id,) in adopted:
        record = get_checkout(conn, owner_id)
        if record is not None and Path(_kbw._path_key(record.path)).is_relative_to(Path(key)):
            return True
    return False


def preflight_worktree_path(workspace_path: str, branch_name: Optional[str]) -> None:
    """Refuse at creation a worktree path the dispatcher could never resolve.

    The creating controller still holds the context to fix the path; a dispatch-time
    failure lands on a worker that cannot (spawn_failed, then gave_up). Mirrors the
    branches of ``kanban_db_workspace._resolve_worktree_workspace`` without touching git state."""
    requested = Path(workspace_path).expanduser()
    if not requested.is_absolute():
        raise ValueError(f"worktree path {workspace_path!r} must be absolute")
    if requested.exists() and _kbw._is_linked_worktree_checkout(requested):
        # Compare as create_task stores it; a detached checkout matches no branch.
        wanted = (branch_name or "").strip() or None
        actual = _kbw._git_current_branch(requested)
        if actual and wanted == actual:
            _refuse_owned_checkout(requested)
            return
        if _kbw._repo_root_for_worktree_target(requested.parent) is not None:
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
    repo_root = _kbw._git_toplevel(requested) if requested.exists() else None
    if repo_root is not None and _kbw._path_key(requested.resolve(strict=False)) == _kbw._path_key(repo_root):
        return
    if _kbw._repo_root_for_worktree_target(requested.parent) is None:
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


def _latest_adoption(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """The card's newest adoption event on THIS board. An imported card's earlier ones
    (``kanban_transfer`` copies the event log) belong to the board that exported it: its own
    machine's paths, or a checkout the exporting card still owns."""
    return conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'checkout_adopted' AND id > "
        "COALESCE((SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'imported'), 0) "
        "ORDER BY id DESC LIMIT 1", (task_id, task_id),
    ).fetchone()


def get_checkout(conn: sqlite3.Connection, task_id: str) -> Checkout | None:
    """Actual checkout custody; absent on legacy tasks, never inferred from scratch."""
    row = _latest_adoption(conn, task_id)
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
    if not (checkout.is_absolute() and checkout.exists() and _kbw._is_linked_worktree_checkout(checkout)
            and _kbw._path_key(_kbw._git_toplevel(checkout)) == _kbw._path_key(checkout.resolve())):
        raise ValueError("path must be an existing linked git checkout (absolute)")
    if not _kbw._git_current_branch(checkout):
        raise ValueError("checkout has no current branch; switch it to a branch first")
    record = adopt_checkout(conn, task_id, checkout, expected_run_id=expected_run_id)
    _kbw.set_workspace_path(conn, task_id, record.path)
    # The branch custody observed, not a second read that a concurrent switch could move.
    _kbw.set_branch_name(conn, task_id, record.branch.removeprefix("refs/heads/"))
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
    structured hold (``worktree_custody._HOLD``). Anything else, or any probe failure, keeps
    the retain receipt the transition already wrote; each reconcile report retries it
    (``worktree_reconcile.retry_shipped_defaults``). The reconciler lets this default answer only the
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
    declared = _latest_adoption(conn, task_id)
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
    path, branch = _kbw._resolve_worktree_workspace(task, board=board)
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


# Late-bound (import cycle: ``kanban_db`` imports ``kanban_db_workspace``, which imports this).
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_workspace as _kbw
