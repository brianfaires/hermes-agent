"""On-demand worktree + branch reclaim (``hermes worktree`` / ``/worktree prune``).

The startup pruner (``cli._prune_stale_worktrees``) is conservative and silent — clean, fully
merged scratch past an age tier only. This module also reclaims trees whose only "dirt" is
untracked scratch (archived first) and branches whose content is on upstream.
"""

from __future__ import annotations

import contextlib
import configparser
import logging
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

import psutil

from agent.delegation_context import explicit_board_intent_is_pinned, kanban_path_is_fenced
from hermes_cli.sqlite_safe_read import connect_tracked

from hermes_cli.worktree_registry import (
    Checkout, CheckoutOwner, checkout_records, filesystem_identity, lifecycle_common,
    lifecycle_git, lifecycle_lock, observe_checkout, save_checkout_records, legacy_hold_fingerprint, lifecycle_blocker,
)
from hermes_platform.resolver import locate_command
from hermes_cli.worktree_archive import ArchiveError
from utils import atomic_json_write

logger = logging.getLogger(__name__)

# Branches never considered for deletion, in any mode.
_PROTECTED_BRANCHES = {"main", "master", "develop", "dev", "trunk"}

# Trees owned by another lifecycle (kanban dispatcher gc) — never touched.
_KANBAN_RE = re.compile(r"^t_[0-9a-f]+$")

# Bounded cherry probe: a branch this far ahead of upstream is a stale-base
# lane, not merged scratch; checking it is expensive and it stays preserved.
_MAX_CHERRY_AHEAD = 50


@dataclass
class TreeRecord:
    name: str
    path: str
    branch: str
    age_days: float
    size_mb: Optional[int]
    verdict: str          # reap | reap-archive | keep
    reason: str
    untracked: list[str] = field(default_factory=list)


@dataclass
class BranchRecord:
    name: str
    verdict: str          # delete | keep
    reason: str


def _run(cmd: list, timeout: int, cwd: Optional[str] = None,
         env: Optional[dict] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, cwd=cwd, env=env, stdin=subprocess.DEVNULL, check=False)


@dataclass
class ExternalTreeRecord:
    """A linked worktree registered on the repo but living OUTSIDE
    ``.worktrees/`` — created by hand or by another tool. Reported for
    visibility only; the reclaim paths never touch these."""

    path: str
    branch: str           # branch name, or "detached @<sha>" when detached
    locked: bool
    missing: bool         # registered but the directory no longer exists


def _git(args: list, cwd: str, timeout: int = 15) -> subprocess.CompletedProcess:
    """Run git, translating timeouts into returncode 124. Every verdict fails safe toward "keep"
    on nonzero, so a slow ``git cherry`` on a huge repo degrades to keep instead of aborting the
    audit mid-list. :func:`noninteractive_repo_git_env` because ``status`` executes the repo's
    ``core.fsmonitor`` and clean filters (GHSA-7x36-8jrh-v4pw)."""
    from hermes_cli.worktree_registry import legacy_mutation_guard
    from hermes_cli._subprocess_compat import FILTER_DISCOVERY_FAILED, noninteractive_repo_git_env
    env = noninteractive_repo_git_env(cwd)
    if env is None:
        return subprocess.CompletedProcess(args=["git", *args], returncode=1, stdout="",
                                           stderr=FILTER_DISCOVERY_FAILED)
    try:
        with legacy_mutation_guard(cwd, args) as why:
            if why:
                return subprocess.CompletedProcess(args, 1, "", why)
            return _run(["git", *args], timeout, cwd, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args=["git", *args], returncode=124, stdout="",
                                           stderr=f"timeout after {timeout}s")


def _tree_size_mb(path: Path, timeout: int = 30) -> Optional[int]:
    """Cheap directory size via ``du -sm`` — best-effort, None on failure or timeout. Not
    ``subprocess.run``: its post-kill ``wait()`` never returns for a ``du`` stuck in uninterruptible
    disk I/O, so the caller (a ``hermes -w`` launch, the cron prune thread) would hang with it."""
    from hermes_cli._subprocess_compat import bounded_probe_run

    try:
        result = bounded_probe_run(["du", "-sm", str(path)], timeout=timeout)
        return int(result.stdout.split()[0]) if result and result.returncode == 0 and result.stdout.strip() else None
    except Exception:
        return None


def _dirty_split(path: str) -> tuple[bool, list[str]]:
    """(has_tracked_modifications, untracked_paths) — tracked = real work, untracked = archivable."""
    try:
        result = _git(["status", "--porcelain", "--untracked-files=normal"], cwd=path, timeout=10)
        if result.returncode != 0:
            return True, []  # fail safe: treat as real work
        lines = [line for line in result.stdout.splitlines() if line.strip()]
        untracked = [line[3:].strip() for line in lines if line.startswith("??")]
        if len(untracked) == len(lines):
            from hermes_cli.worktree_retention import hidden_index_edits
            if hidden_index_edits(path):  # skip-worktree / assume-unchanged edits
                return True, []
        return len(untracked) != len(lines), untracked
    except Exception:
        return True, []


def _archive_untracked(tree: Path, untracked: list[str]) -> Optional[Path]:
    """Copy untracked files out of a doomed tree; None on any failure (caller must then keep)."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    from hermes_constants import get_hermes_home
    dest = get_hermes_home() / "archive" / "worktree-prune" / f"{tree.name}-{stamp}"
    try:
        for rel in untracked:
            src = tree / rel
            if not src.exists() or src.is_symlink():
                continue
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dest / rel, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest / rel)
        return dest if dest.exists() else None
    except Exception as exc:
        logger.warning("Could not archive untracked files from %s: %s", tree, exc)
        return None


def _classify_tree(_ops, repo_root: str, entry: Path, merge_cache, remote_heads) -> tuple[str, str, list[str]]:
    """Return (verdict, reason, untracked) for one tree under ``.worktrees/``."""
    path = str(entry)
    blocked = lifecycle_blocker(repo_root, path=path)
    if blocked:
        return "keep", blocked, []
    if _KANBAN_RE.match(entry.name):
        return "keep", "kanban task tree (owned by kanban gc)", []
    if _ops._worktree_lock_is_live(repo_root, path, timeout=5) == "live":
        return "keep", "in use by a running hermes session", []
    tracked_dirty, untracked = _dirty_split(path)
    if tracked_dirty:
        return "keep", "uncommitted tracked changes (real work)", []
    archive_note = f"{len(untracked)} untracked file(s) will be archived"
    if _ops._worktree_has_unpushed_commits(path, timeout=5) and not _ops._worktree_commits_all_merged_upstream(
        path, timeout=30, cache=merge_cache, max_ahead=_MAX_CHERRY_AHEAD):
        # Pushed-branch tier: single-branch fetch refspecs (managed-install default) leave pushed
        # PR branches with no refs/remotes/* entry, so `git log HEAD --not --remotes` reads them
        # as unpushed forever. A head EXACTLY matching the remote branch has nothing origin lacks.
        if not _ops._worktree_branch_pushed_exact(path, remote_heads, timeout=10):
            return "keep", "unpushed commits not found upstream", []
        blocked = _ops.removal_blocked(path)
        if blocked:
            return "keep", blocked[1], []
        if untracked:
            return "reap-keep-branch", f"pushed to origin (open-PR lane); branch kept; {archive_note}", untracked
        return "reap-keep-branch", "pushed to origin (open-PR lane); branch kept", []
    blocked = _ops.removal_blocked(path)
    if blocked:
        return "keep", blocked[1], []
    if untracked:
        return "reap-archive", f"merged/pushed; {archive_note}", untracked
    return "reap", "clean and fully merged/pushed", []


def audit_external_trees(repo_root: str) -> list[ExternalTreeRecord]:
    """List linked worktrees registered OUTSIDE ``.worktrees/``.

    ``hermes -w`` scratch trees all live under ``<repo>/.worktrees/``, but
    ``git worktree list --porcelain`` also knows about trees the user (or
    another tool) registered elsewhere. Those are someone else's state, so
    the reclaim paths never touch them — but hiding them entirely makes the
    audit lie about what the repo is carrying. Report them read-only, and
    flag registrations whose directory has vanished (safe to
    ``git worktree prune``).
    """
    result = _git(["worktree", "list", "--porcelain"], cwd=repo_root, timeout=10)
    if result.returncode != 0:
        return []

    managed_root = os.path.realpath(str(Path(repo_root) / ".worktrees"))
    main_root = os.path.realpath(repo_root)

    records: list[ExternalTreeRecord] = []
    current: dict = {}

    def _flush():
        path = current.get("path")
        if not path:
            return
        real = os.path.realpath(path)
        if real == main_root:
            return  # the main checkout itself
        if real == managed_root or real.startswith(managed_root + os.sep):
            return  # hermes-managed scratch tree — covered by audit_worktrees
        branch = current.get("branch", "")
        if not branch and current.get("head"):
            branch = f"detached @{current['head'][:10]}"
        records.append(ExternalTreeRecord(
            path=path,
            branch=branch,
            locked=bool(current.get("locked")),
            missing=not os.path.exists(path),
        ))

    for line in result.stdout.splitlines():
        line = line.rstrip()
        if not line:
            _flush()
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree "):]
        elif line.startswith("branch refs/heads/"):
            current["branch"] = line[len("branch refs/heads/"):]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
    _flush()
    return records


def prune_missing_registrations(repo_root: str, *, dry_run: bool = False) -> list[str]:
    """Drop registrations whose directory no longer exists (any location).

    The equivalent of a targeted ``git worktree prune``: purely
    metadata-level, never removes files, so it is safe even for external
    trees — a missing directory means there is nothing left to protect.
    """
    stale = [r for r in audit_external_trees(repo_root) if r.missing and not r.locked]
    if not stale:
        return []
    if dry_run:
        return [f"would prune stale registration {r.path}" for r in stale]
    result = _git(["worktree", "prune"], cwd=repo_root, timeout=15)
    if result.returncode != 0:
        return [f"failed to prune stale registrations: {result.stderr.strip()}"]
    return [f"pruned stale registration {r.path}" for r in stale]


def audit_worktrees(repo_root: str, *, with_sizes: bool = True,
                    older_than_days: Optional[float] = None) -> list[TreeRecord]:
    """Classify every tree under ``.worktrees/`` without mutating anything.

    ``older_than_days`` only ever RESTRICTS: a reapable tree younger than the threshold is kept
    ("too recent"). It never widens eligibility — age alone can't doom a tree carrying unmerged work.
    """
    from hermes_cli import worktree_ops as _ops
    worktrees_dir = Path(repo_root) / ".worktrees"
    if not worktrees_dir.exists():
        return []

    if _ops._repo_is_shallow(repo_root):
        _ops._deepen_shallow_repo(repo_root)

    merge_cache = _ops._load_worktree_merge_cache()
    cache_size_before = len(merge_cache)
    # One ls-remote for the whole sweep; None (offline) degrades pushed-tier verdicts to keep.
    remote_heads = _ops._fetch_remote_branch_heads(repo_root)

    now = time.time()
    records: list[TreeRecord] = []
    for entry in sorted(worktrees_dir.iterdir()):
        if not entry.is_dir():
            continue
        try:
            age_days = (now - entry.stat().st_mtime) / 86400.0
        except Exception:
            continue
        try:
            branch = _git(["branch", "--show-current"], cwd=str(entry), timeout=5).stdout.strip()
        except Exception:
            branch = ""
        verdict, reason, untracked = _classify_tree(_ops, repo_root, entry, merge_cache, remote_heads)
        if older_than_days is not None and verdict in _REAP_VERDICTS and age_days < older_than_days:
            verdict, reason, untracked = "keep", (
                f"reapable but only {age_days:.1f}d old (--older-than {older_than_days:g})"), []
        records.append(TreeRecord(
            name=entry.name, path=str(entry), branch=branch,
            age_days=age_days, size_mb=_tree_size_mb(entry) if with_sizes else None,
            verdict=verdict, reason=reason, untracked=untracked))

    if len(merge_cache) != cache_size_before:
        _ops._save_worktree_merge_cache(merge_cache)
    return records


_REAP_VERDICTS = {"reap", "reap-archive", "reap-keep-branch"}


def reclaim_worktrees(
    repo_root: str, *, dry_run: bool = False, records: Optional[list[TreeRecord]] = None
) -> list[str]:
    """Remove every reap-verdict tree from a frozen audit list — never re-globs inside the
    destructive loop, so trees created by concurrent sessions after the audit are out of scope."""
    if records is None:
        records = audit_worktrees(repo_root, with_sizes=False)
    actions: list[str] = []
    for record in records:
        if record.verdict not in _REAP_VERDICTS:
            continue
        blocked = lifecycle_blocker(repo_root, path=record.path)
        if blocked:
            actions.append(f"kept {record.name} ({blocked})")
            continue
        if dry_run:
            actions.append(f"would remove {record.name} ({record.reason})")
            continue

        entry = Path(record.path)
        if record.untracked:
            archive = _archive_untracked(entry, record.untracked)
            if archive is None:
                actions.append(f"kept {record.name} (archive of untracked files failed)")
                continue
            actions.append(f"archived {len(record.untracked)} untracked file(s) → {archive}")

        # Dead-pid locks must be unlocked or `remove --force` refuses.
        with contextlib.suppress(Exception):
            _git(["worktree", "unlock", record.path], cwd=repo_root, timeout=10)
        try:
            remove_result = _git(["worktree", "remove", record.path, "--force"], cwd=repo_root, timeout=30)
            if remove_result.returncode != 0:
                actions.append(f"failed to remove {record.name}: {remove_result.stderr.strip()}")
                continue
            if record.verdict == "reap-keep-branch":
                actions.append(f"removed {record.name} (branch {record.branch} kept — pushed open-PR lane)")
                continue
            if record.branch and record.branch not in _PROTECTED_BRANCHES:
                _git(["branch", "-D", record.branch], cwd=repo_root, timeout=10)
            actions.append(f"removed {record.name}")
        except Exception as exc:
            actions.append(f"failed to remove {record.name}: {exc}")

    if not dry_run:
        with contextlib.suppress(Exception):
            _git(["worktree", "prune"], cwd=repo_root, timeout=15)
    return actions


def audit_branches(repo_root: str) -> list[BranchRecord]:
    """Classify EVERY local branch: deletable when fully merged OR every commit is patch-equivalent
    upstream (``git cherry``) and not checked out. The gate is content reachability, not name."""
    from hermes_cli import worktree_ops as _ops
    if _ops._repo_is_shallow(repo_root):
        _ops._deepen_shallow_repo(repo_root)

    def _lines(result) -> list[str]:
        return [b.strip() for b in result.stdout.splitlines() if b.strip()]

    # No remote at all -> the local trunk; no trunk either -> nothing can be judged, report nothing.
    try:
        upstream = _ops._worktree_merge_base_ref(repo_root)
    except Exception:
        upstream = None
    if upstream is None:
        return []

    result = _git(["branch", "--format=%(refname:short)"], cwd=repo_root, timeout=10)
    if result.returncode != 0:
        return []
    branches = _lines(result)

    wt = _git(["worktree", "list", "--porcelain"], cwd=repo_root, timeout=10)
    active = {
        line.removeprefix("branch refs/heads/").strip()
        for line in wt.stdout.splitlines() if line.startswith("branch refs/heads/")}
    merged = set(_lines(_git(["branch", "--merged", upstream, "--format=%(refname:short)"], cwd=repo_root, timeout=15)))

    def _classify_branch(branch: str) -> BranchRecord:
        if branch in _PROTECTED_BRANCHES or branch in active:
            return BranchRecord(branch, "keep", "protected or checked out")
        if branch in merged:
            return BranchRecord(branch, "delete", "fully merged into " + upstream)
        # Rebase merges rewrite SHAs, so --merged misses them; cherry patch-equivalence catches
        # the dominant leak. Bounded: a branch far ahead is a stale-base lane, keep it.
        ahead = _git(["rev-list", "--count", f"{upstream}..{branch}"], cwd=repo_root, timeout=10)
        try:
            ahead_count = int(ahead.stdout.strip() or "0")
        except ValueError:
            ahead_count = _MAX_CHERRY_AHEAD + 1
        if ahead_count == 0:
            return BranchRecord(branch, "delete", "no commits beyond " + upstream)
        if ahead_count > _MAX_CHERRY_AHEAD:
            return BranchRecord(branch, "keep", f"{ahead_count} commits ahead (stale-base lane)")
        cherry = _git(["cherry", upstream, branch], cwd=repo_root, timeout=30)
        if cherry.returncode != 0:
            return BranchRecord(branch, "keep", "could not verify (git cherry failed)")
        lines = _lines(cherry)
        if lines and all(ln.startswith("-") for ln in lines):
            return BranchRecord(branch, "delete", "all commits patch-equivalent upstream")
        unique = sum(1 for ln in lines if ln.startswith("+"))
        return BranchRecord(branch, "keep", f"{unique} unique commit(s) not upstream")

    # Read-only, so parallel: hundreds of local branches × ~0.2-1s cherry probes would be minutes.
    import concurrent.futures
    workers = max(1, min(8, (os.cpu_count() or 4), len(branches)))
    if workers > 1:
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hermes-branch-gc") as pool:
                return list(pool.map(_classify_branch, branches))
        except Exception:
            pass
    return [_classify_branch(b) for b in branches]


def reclaim_branches(
    repo_root: str, *, dry_run: bool = False, records: Optional[list[BranchRecord]] = None
) -> list[str]:
    """Delete every delete-verdict branch from a frozen audit list."""
    if records is None:
        records = audit_branches(repo_root)
    actions: list[str] = []
    for record in records:
        if record.verdict != "delete":
            continue
        blocked = lifecycle_blocker(repo_root, branch=record.name)
        if blocked:
            actions.append(f"kept branch {record.name} ({blocked})")
            continue
        if dry_run:
            actions.append(f"would delete branch {record.name} ({record.reason})")
            continue
        result = _git(["branch", "-D", record.name], cwd=repo_root, timeout=10)
        actions.append(
            f"deleted branch {record.name}" if result.returncode == 0
            else f"failed to delete {record.name}: {result.stderr.strip()}")
    return actions


def worktrees_summary(repo_root: str, *, size_below_count: Optional[int] = None) -> tuple[int, Optional[int]]:
    """(tree_count, total_size_mb) for the escalation notice; size is best-effort with a timeout,
    and skipped (None) once the count reaches *size_below_count*: sizing walks every file of every
    tree, node_modules included."""
    worktrees_dir = Path(repo_root) / ".worktrees"
    if not worktrees_dir.exists():
        return 0, None
    try:
        count = sum(1 for e in worktrees_dir.iterdir() if e.is_dir())
    except Exception:
        return 0, None
    if size_below_count is not None and count >= size_below_count:
        return count, None
    return count, _tree_size_mb(worktrees_dir, timeout=20)


@dataclass(frozen=True)
class ReconcileScope:
    repo: Path
    roots: tuple[Path, ...]
    board_roots: tuple[Path, ...] = ()
    board_dbs: tuple[Path, ...] = ()

    @classmethod
    def from_args(cls, args) -> ReconcileScope:
        def absolute(value):
            path = Path(value)
            if not path.is_absolute() or path.is_symlink():
                raise ValueError(f"Explicit absolute non-symlink path required: {path}")
            return path.resolve()
        return cls(absolute(args.repo), tuple(sorted({absolute(p) for p in args.root})),
                   tuple(sorted({absolute(p) for p in args.board_root})),
                   tuple(sorted({absolute(p) for p in args.board_db})))


def _fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _board_identity(board: dict) -> str:
    def timeless(value):
        if isinstance(value, dict):
            return {key: timeless(item) for key, item in value.items()
                    if not key.endswith("_at") and key not in {"timestamp", "claim_expires"}}
        if isinstance(value, list):
            return [timeless(item) for item in value]
        return value
    return _fingerprint(timeless(board))


def registered_checkouts(repo: Path) -> dict[str, dict]:
    """Porcelain NUL records preserve spaces, newlines and undecodable path bytes."""
    result = {}
    for block in lifecycle_git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = {}
        for entry in block.split("\0"):
            if entry:
                name, _, value = entry.partition(" ")
                fields[name] = value
        if fields:
            path = fields.pop("worktree")
            if path in result:
                raise ValueError(f"Duplicate worktree registration: {path}")
            result[path] = fields
    return result


def _path_present(path: Path) -> bool:
    """Only absence is empty inventory; permission and I/O failures must propagate."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _inventory_error(error: OSError) -> None:
    raise error


def _board_files(scope: ReconcileScope, records: dict[str, Checkout]) -> list[Path]:
    from hermes_cli.kanban_db import kanban_home
    roots = {kanban_home().resolve(), *scope.board_roots}
    paths = set(scope.board_dbs)
    pinned = os.environ.get("HERMES_KANBAN_DB")
    if pinned:
        paths.add(Path(pinned).resolve())
    for record in records.values():
        paths.update(Path(o.db) for o in (record.owner, *record.holders, *record.former_owners))
    for root in sorted(roots):
        if root in scope.board_roots and not _path_present(root):
            raise OSError(f"Board root missing: {root}")
        default = root / "kanban.db"
        if _path_present(default):
            paths.add(default)
        boards = root / "kanban" / "boards"
        if _path_present(boards):
            for board in sorted(boards.iterdir()):
                if not stat.S_ISDIR(board.stat().st_mode):
                    continue
                db = board / "kanban.db"
                if _path_present(db):
                    paths.add(db)
    return sorted(path.resolve(strict=True) for path in paths)


def _read_board(path: Path) -> dict:
    """Read existing native tables only; never connect through the migration/repair path."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    with contextlib.closing(connect_tracked(path.as_uri() + "?mode=ro", tracking_path=path,
                                            connect_fn=sqlite3.connect, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        tasks = [dict(row) for row in conn.execute("SELECT * FROM tasks ORDER BY id")]
        comments = [dict(row) for row in conn.execute("SELECT * FROM task_comments ORDER BY id")]
        events = [dict(row) for row in conn.execute("SELECT * FROM task_events ORDER BY id")]
        runs = [dict(row) for row in conn.execute("SELECT * FROM task_runs ORDER BY id")]
        required = {
            "tasks": {"id", "status", "workspace_path", "branch_name", "body", "result",
                      "worker_pid", "claim_lock", "current_run_id"},
            "task_comments": {"id", "task_id", "body"},
            "task_events": {"id", "task_id", "kind", "payload"},
            "task_runs": {"id", "task_id", "status", "ended_at", "worker_pid", "summary", "metadata"},
        }
        for table, fields in required.items():
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not fields <= columns:
                raise ValueError(f"Unknown board schema: {path}/{table}")
    board = {"db": str(path), "tasks": tasks, "comments": comments, "events": events, "runs": runs}
    _board_identity(board)
    return board


def _board_reasons(record: Checkout, boards: list[dict]) -> list[str]:
    reasons = []
    owner_seen = False
    known = {record.owner, *record.holders, *record.former_owners}
    for board in boards:
        for task in board["tasks"]:
            owner = CheckoutOwner(board["db"], task["id"])
            text = "\n".join(str(task.get(key) or "") for key in ("body", "result"))
            related = [r for table in ("comments", "events", "runs") for r in board[table]
                       if r["task_id"] == task["id"]]
            prose = text + "\n" + "\n".join(str(row.get(key) or "") for row in related
                                             for key in ("body", "summary", "metadata"))
            prose += "\n" + "\n".join(str(row.get("payload") or "") for row in related
                                       if not str(row.get("kind", "")).startswith("checkout_"))
            matched = (owner in known or task["workspace_path"] == record.path
                       or task["branch_name"] in {record.branch, record.branch.removeprefix("refs/heads/")}
                       or task["id"] in Path(record.path).parts or task["id"] in record.branch.split("/")
                       or (task["workspace_path"] and Path(task["workspace_path"]).is_relative_to(record.path))
                       or record.path in prose
                       or record.branch.removeprefix("refs/heads/") in prose)
            if not matched:
                continue
            label = f"{owner.db}#{owner.task_id}"
            if owner == record.owner:
                owner_seen = True
                parked = task["status"] in {"blocked", "scheduled"} and record.physical == "trash"
                if task["status"] not in {"done", "archived", "failed", "cancelled"} and not parked:
                    reasons.append(f"active-owner:{label}")
            elif owner in record.holders or owner not in record.former_owners:
                reasons.append(f"other-owner:{label}")
            elif task["status"] not in {"done", "archived", "failed", "cancelled"}:
                reasons.append(f"active-former-owner:{label}")
            if any(task.get(key) for key in ("worker_pid", "claim_lock", "current_run_id")):
                reasons.append(f"worker-or-run:{label}")
            for run in board["runs"]:
                if run["task_id"] != task["id"]:
                    continue
                if run["ended_at"] is None or run["status"] not in {
                    "done", "completed", "blocked", "crashed", "timed_out", "failed", "released",
                    "reclaimed", "review", "review_requested", "scheduled", "gave_up", "cancelled",
                    "spawn_failed", "todo",
                }:
                    reasons.append(f"active-or-unknown-run:{label}")
                if run.get("worker_pid") and psutil.pid_exists(int(run["worker_pid"])):
                    reasons.append(f"recorded-worker-live-or-reused:{label}")
            digest = legacy_hold_fingerprint(task, related)
            if digest and dict(record.legacy_releases).get(label) != digest:
                reasons.append(f"legacy-prose-hold:{label}:{digest}")
    if not owner_seen:
        reasons.append("owner-task-missing")
    return reasons


def _strict_checkout_reasons(record: Checkout, registration: dict) -> list[str]:
    from hermes_cli.worktree_retention import scan_tree
    from hermes_cli.worktree_archive import submodule_work
    reasons = []
    observed = observe_checkout(Path(record.path), record.owner)
    for name in ("common", "admin", "branch", "tip", "path_identity", "admin_identity", "common_identity"):
        if getattr(observed, name) != getattr(record, name):
            reasons.append(f"{name}-drift")
    if registration.get("HEAD") != record.tip or registration.get("branch") != record.branch:
        reasons.append("registration-drift")
    if "locked" in registration and (not record.managed_lock or registration["locked"] != record.managed_lock):
        reasons.append("worktree-locked")
    if record.managed_lock and registration.get("locked") != record.managed_lock:
        reasons.append("lifecycle-lock-drift")
    short_branch = record.branch.removeprefix("refs/heads/")
    if short_branch in _PROTECTED_BRANCHES or re.search(r"(^|/)(history|archive|backup)(/|$)", short_branch):
        reasons.append("protected-source-ref")
    if lifecycle_git(record.path, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"):
        reasons.append("dirty-staged-untracked-or-ignored")
    # A hidden index entry is not full byte-level proof, even if clean filters
    # would normalize it to the index. Require the owner to expose it first.
    flags = lifecycle_git(record.path, "ls-files", "-v", "-z").split("\0")
    if any(entry and (entry[0] == "S" or entry[0].islower()) for entry in flags):
        reasons.append("hidden-index-edits")
    if lifecycle_git(record.path, "for-each-ref", "--format=%(refname)",
                     "refs/worktree/", "refs/bisect/", "refs/rewritten/").strip():
        reasons.append("private-worktree-refs")
    if submodule_work(record.path, gitlinks=True):
        reasons.append("submodule-work")
    scan = scan_tree(record.path)
    if scan.embedded or scan.truncated:
        reasons.append("nested-or-unverifiable-repository")
    tip = lifecycle_git(record.path, "rev-parse", "--verify", record.branch + "^{commit}").strip()
    if tip != record.tip:
        reasons.append("source-tip-drift")
    return reasons


def _source_retirement_reasons(repo: Path, record: Checkout) -> list[str]:
    if record.source != "retire":
        return []
    reasons = []
    short = record.branch.removeprefix("refs/heads/")
    if not short.startswith(("wt/", "ang/", "hermes/", "pr-", "feature/")):
        reasons.append("not-eligible-feature-ref")
    if record.source_hold:
        reasons.append("source-hold:" + record.source_hold)
    if lifecycle_git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        reasons.append("shallow-source-history")
    if (Path(record.common) / "info" / "grafts").exists():
        reasons.append("grafted-source-history")
    for main in ("refs/heads/main", "refs/remotes/origin/main"):
        if lifecycle_git(repo, "rev-list", record.tip, "--not", main).strip():
            reasons.append("source-not-contained:" + main)
    return reasons


def _source_proof(repo: Path, record: Checkout) -> dict[str, str]:
    if record.source != "retire":
        return {}
    return {ref: lifecycle_git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()
            for ref in (record.branch, "refs/heads/main", "refs/remotes/origin/main")}


def _process_consumers(paths: list[str]) -> dict[str, list[str]]:
    """Fail closed on inaccessible process state; no argv-based process identity guesses."""
    hits = {path: [] for path in paths}
    for process in psutil.process_iter():
        try:
            locations = [process.cwd(), process.exe(), *[f.path for f in process.open_files()]]
            arguments = process.cmdline() if process.pid != os.getpid() else []
            for path in paths:
                if (any(Path(p).is_relative_to(path) for p in locations if p)
                        or any(path in argument for argument in arguments)):
                    hits[path].append(f"live-process:{process.pid}")
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError) as exc:
            for path in paths:
                hits[path].append(f"unknown-process-state:{process.pid}:{type(exc).__name__}")
    return hits


def _stored_consumers(paths: list[str]) -> dict[str, list[str]]:
    """Conservative read-only session/delegate, install and launcher reference inventory."""
    from hermes_constants import get_default_hermes_root, get_hermes_home
    from hermes_platform.resolver import locate_command
    homes = {get_default_hermes_root(), get_hermes_home()}
    profiles = get_default_hermes_root() / "profiles"
    if _path_present(profiles):
        homes.update(p for p in profiles.iterdir() if stat.S_ISDIR(p.stat().st_mode))
    hits = {path: [] for path in paths}

    def reference(value, label):
        text = json.dumps(value, ensure_ascii=False, default=str)
        for path in paths:
            if path in text or json.dumps(path, ensure_ascii=False)[1:-1] in text:
                hits[path].append(label)

    for home in sorted(homes):
        db = home / "state.db"
        if _path_present(db):
            with contextlib.closing(connect_tracked(db.resolve().as_uri() + "?mode=ro", tracking_path=db,
                                                    connect_fn=sqlite3.connect, uri=True)) as conn:
                tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                if "sessions" not in tables:
                    raise ValueError(f"Unknown session store schema: {db}")
                for table in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    rows = conn.execute(f"SELECT * FROM {quoted} LIMIT 100001").fetchall()
                    if len(rows) > 100000:
                        raise ValueError(f"Session reference scan exceeded bound: {db}/{table}")
                    reference(rows, f"session-or-delegate-reference:{db}/{table}")
        for root in (home / "installs", home / "cron"):
            if _path_present(root):
                for directory, dirs, files in os.walk(root, onerror=_inventory_error):
                    for name in dirs:
                        entry = Path(directory) / name
                        if entry.is_symlink():
                            reference(str(entry.resolve(strict=True)), f"install-or-job-reference:{entry}")
                    for name in set(files) & {".project-root", "facts.json", "jobs.json", "active.json"}:
                        entry = Path(directory) / name
                        reference(entry.read_text(encoding="utf-8"), f"install-or-job-reference:{entry}")
    locations = [sys.executable, str(Path(__file__).resolve()), *[p for p in sys.path if os.path.isabs(p)]]
    reference(locations, "running-install-reference")
    for candidate in locate_command("hermes").present:
        launcher = Path(candidate.value)
        reference(str(launcher.resolve()), "launcher-reference")
        if launcher.stat().st_size < 1024 * 1024:
            reference(launcher.read_bytes().decode("utf-8", "replace"), "launcher-source-reference")
        else:
            raise ValueError(f"Unverifiable launcher: {launcher}")
    return hits


def reconcile_report(scope: ReconcileScope) -> dict:
    if explicit_board_intent_is_pinned():
        raise PermissionError("Cross-board reconciliation requires a controller context")
    errors = []
    common = lifecycle_common(scope.repo)
    registrations = registered_checkouts(scope.repo)
    try:
        records = checkout_records(common)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        records = {}
        errors.append(f"custody-inventory:{exc}")
    paths = set(registrations) | set(records)
    for root in scope.roots:
        try:
            with os.scandir(root) as entries:
                paths.update(entry.path for entry in entries if entry.is_symlink() or entry.is_dir())
        except OSError as exc:
            errors.append(f"checkout-root-inventory:{root}:{exc}")
            paths.add(str(root))
    boards = []
    try:
        boards = [_read_board(path) for path in _board_files(scope, records)]
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        errors.append(f"board-inventory:{exc}")
    consumers = {path: [] for path in paths}
    try:
        for inventory in (_process_consumers(sorted(paths)), _stored_consumers(sorted(paths))):
            for path, why in inventory.items():
                consumers[path].extend(why)
    except (OSError, ValueError, ImportError, sqlite3.Error) as exc:
        errors.append(f"consumer-inventory:{exc}")
    targets = []
    for path in sorted(paths):
        source_proof = {}
        registration = registrations.get(path)
        record = records.get(path)
        reasons = list(consumers[path])
        if not Path(path).exists():
            reasons.append("missing-path")
        if registration is None:
            reasons.append("unregistered-path")
        if not any(Path(path).is_relative_to(root) and Path(path) != root for root in scope.roots):
            reasons.append("outside-selected-roots")
        if record is None:
            reasons.append("legacy-ownership-requires-adoption")
        else:
            reasons.extend(_board_reasons(record, boards))
            if record.state != "ready":
                reasons.append(f"custody-{record.state}")
            if record.physical != "trash":
                reasons.append("retained-disposition")
            if record.physical_hold:
                reasons.append("physical-hold:" + record.physical_hold)
            if registration is not None and Path(path).is_dir():
                try:
                    reasons.extend(_strict_checkout_reasons(record, registration))
                    reasons.extend(_source_retirement_reasons(scope.repo, record))
                    source_proof = _source_proof(scope.repo, record)
                except (OSError, ValueError, ArchiveError, subprocess.SubprocessError) as exc:
                    reasons.append(f"unverifiable-checkout:{exc}")
        targets.append({"path": path, "registration": registration, "checkout": asdict(record) if record else None,
                        "source_proof": source_proof,
                        "reasons": sorted(set(reasons)),
                        "action": "retain" if reasons or errors else "trash-checkout", "errors": []})
    report = {"version": 1, "scope": {"repo": str(scope.repo), "roots": list(map(str, scope.roots)),
              "board_roots": list(map(str, scope.board_roots)), "board_dbs": list(map(str, scope.board_dbs))},
              "common": str(common), "boards": [{"db": b["db"], "identity": _board_identity(b)} for b in boards],
              "targets": targets, "errors": sorted(errors)}
    report["fingerprint"] = _fingerprint(report)
    return report


def write_reconcile_report(scope: ReconcileScope, receipt: Path) -> dict:
    report = reconcile_report(scope)
    destination = receipt.resolve()
    if any(destination.is_relative_to(Path(row["path"])) for row in report["targets"]):
        raise ValueError("Receipt must be outside every candidate checkout")
    if receipt.exists():
        raise ValueError("Receipt already exists; choose a new report path to preserve evidence")
    atomic_json_write(receipt, {"version": 1, "report": report, "actions": []}, fsync_dir=True)
    return report


def _trash_exact(path: Path, identity: tuple[int, int]) -> str:
    """Move one exact directory to freedesktop Trash, then verify payload custody.

    A non-home/mount Trash or unobservable custody fails closed after the move. The durable
    intent then requires operator recovery; registration/ref mutation must not proceed.
    """
    if filesystem_identity(path) != identity:
        raise ValueError(f"Path identity changed before Trash: {path}")
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    if not data.is_absolute() or data.resolve().is_relative_to(path):
        raise ValueError("Trash data root must be absolute and outside the retiring directory")
    command = locate_command("gio").command
    if not command:
        raise OSError("gio is required for lifecycle retirement")
    result = subprocess.run([*command, "trash", str(path)], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, timeout=60, check=False)
    if result.returncode:
        raise OSError(f"gio trash failed ({result.returncode}): {result.stderr.strip()}")
    if path.exists() or path.is_symlink():
        raise OSError(f"Trash did not retire exact path: {path}")
    trash = data / "Trash"
    for info in sorted((trash / "info").glob("*.trashinfo")):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(info.read_text(encoding="utf-8"))
        if unquote(parser.get("Trash Info", "Path")) != str(path):
            continue
        payload = trash / "files" / info.name.removesuffix(".trashinfo")
        if payload.exists() and filesystem_identity(payload) == identity:
            return str(payload)
    raise OSError(f"Trash custody could not be verified for {path}; inspect intent before recovery")


def _write_action(receipt: Path, journal: dict, path: str, phase: str, **details) -> None:
    journal["actions"].append({"path": path, "phase": phase, **details})
    atomic_json_write(receipt, journal, fsync_dir=True)


def _verify_board_and_consumers(scope: ReconcileScope, report: dict, record: Checkout,
                                custody: str | None = None) -> None:
    records = checkout_records(Path(record.common))
    boards = [_read_board(path) for path in _board_files(scope, records)]
    identities = [{"db": b["db"], "identity": _board_identity(b)} for b in boards]
    if identities != report["boards"]:
        raise ValueError("Board discovery or ownership changed since report")
    reasons = _board_reasons(record, boards)
    paths = [record.path, *([custody] if custody else [])]
    for inventory in (_process_consumers(paths), _stored_consumers(paths)):
        reasons.extend(reason for values in inventory.values() for reason in values)
    if reasons:
        raise ValueError("Consumer gate: " + "; ".join(sorted(set(reasons))))


def _verify_registration(repo: Path, target: dict, record: Checkout) -> None:
    if filesystem_identity(Path(record.common)) != record.common_identity:
        raise ValueError("Common repository identity changed")
    registration = registered_checkouts(repo).get(record.path)
    expected = target["registration"]
    if registration is None or any(registration.get(key) != expected.get(key)
                                   for key in ("HEAD", "branch", "bare", "detached")):
        raise ValueError("Exact worktree registration changed")
    if registration.get("locked") != expected.get("locked"):
        raise ValueError("Worktree registration lock changed")
    admin = Path(record.admin)
    if admin.parent != Path(record.common) / "worktrees" or filesystem_identity(admin) != record.admin_identity:
        raise ValueError("Worktree admin identity changed")
    if (admin / "gitdir").read_text().strip() != str(Path(record.path) / ".git"):
        raise ValueError("Registration path backpointer changed")
    if (admin / (admin / "commondir").read_text().strip()).resolve() != Path(record.common):
        raise ValueError("Registration common repository changed")
    if lifecycle_git(repo, "rev-parse", "--verify", record.branch).strip() != record.tip:
        raise ValueError("Source branch tip changed")


def _apply_checkout(scope: ReconcileScope, target: dict, report: dict,
                    receipt: Path, journal: dict, actor: str) -> None:
    record = Checkout.from_dict(target["checkout"])
    common = Path(record.common)
    records = checkout_records(common)
    if records.get(record.path) != record:
        raise ValueError("Checkout custody revision changed")
    _verify_board_and_consumers(scope, report, record)
    _verify_registration(scope.repo, target, record)
    reasons = _strict_checkout_reasons(record, target["registration"])
    reasons.extend(_source_retirement_reasons(scope.repo, record))
    if reasons:
        raise ValueError("Fresh checkout gate: " + "; ".join(reasons))
    _write_action(receipt, journal, record.path, "checkout-intent", actor=actor,
                  checkout=asdict(record), registration=target["registration"])
    records[record.path] = replace(record, state="pending")
    save_checkout_records(common, records)
    custody = _trash_exact(Path(record.path), record.path_identity)
    _write_action(receipt, journal, record.path, "checkout-trashed", checkout_custody=custody)
    _verify_board_and_consumers(scope, report, record, custody)
    _verify_registration(scope.repo, target, record)
    _write_action(receipt, journal, record.path, "registration-intent", admin=record.admin)
    admin_custody = _trash_exact(Path(record.admin), record.admin_identity)
    _write_action(receipt, journal, record.path, "registration-trashed", registration_custody=admin_custody)
    source_state = "retained"
    if record.source == "retire":
        _verify_board_and_consumers(scope, report, record, custody)
        if (_source_retirement_reasons(scope.repo, record)
                or _source_proof(scope.repo, record) != target["source_proof"]):
            raise ValueError("Source retirement eligibility changed")
        _write_action(receipt, journal, record.path, "source-intent", branch=record.branch, tip=record.tip)
        lifecycle_git(scope.repo, "update-ref", "-d", record.branch, record.tip)
        source_state = "retired"
    records[record.path] = replace(record, state="retired" if source_state == "retired" else "trashed")
    save_checkout_records(common, records)
    _write_action(receipt, journal, record.path, "complete", checkout_custody=custody,
                  registration_custody=admin_custody, source=source_state)


def apply_reconcile(scope: ReconcileScope, receipt: Path, *, selected: list[str],
                    fingerprint: str, actor: str) -> dict:
    """Controller-only explicit selection. Durable unknown effects are never replayed."""
    if not selected or not fingerprint or not actor.strip():
        raise ValueError("Apply requires explicit --select, --fingerprint and --actor")
    if explicit_board_intent_is_pinned() or os.environ.get("HERMES_KANBAN_RUN_ID"):
        raise ValueError("Worker context cannot apply lifecycle retirement")
    common = lifecycle_common(scope.repo)
    with lifecycle_lock(common):
        if receipt.is_symlink():
            raise ValueError("Symlink receipt refused")
        journal = json.loads(receipt.read_text(encoding="utf-8"))
        report = journal["report"]
        if journal["version"] != 1 or report["fingerprint"] != fingerprint:
            raise ValueError("Receipt fingerprint mismatch")
        if _fingerprint({k: v for k, v in report.items() if k != "fingerprint"}) != fingerprint:
            raise ValueError("Receipt report identity is invalid")
        targets = {row["path"]: row for row in report["targets"]}
        selected = sorted(set(selected))
        for path in selected:
            if path not in targets or targets[path]["action"] != "trash-checkout":
                raise ValueError(f"Not an explicitly eligible candidate: {path}")
            if receipt.resolve().is_relative_to(Path(path)):
                raise ValueError("Receipt is inside candidate checkout")
            record = targets[path]["checkout"]
            if kanban_path_is_fenced(record["owner"]["db"]):
                raise ValueError("Delegated worker cannot apply lifecycle retirement")
        completed = {a["path"] for a in journal["actions"] if a["phase"] == "complete"}
        remaining = [p for p in selected if p not in completed]
        if not remaining:
            return journal
        if any(a["path"] in remaining and a["phase"].endswith("intent") for a in journal["actions"]):
            raise ValueError("Unresolved intent: do not replay; inspect custody and recover explicitly")
        fresh = reconcile_report(scope)
        if fresh["fingerprint"] != fingerprint:
            _write_action(receipt, journal, remaining[0], "skip", error="report-drift")
            return journal
        for path in remaining:
            try:
                _apply_checkout(scope, targets[path], report, receipt, journal, actor)
            except (OSError, ValueError, ArchiveError, subprocess.SubprocessError, sqlite3.Error) as exc:
                _write_action(receipt, journal, path, "failure", error=str(exc))
                break
        return journal
