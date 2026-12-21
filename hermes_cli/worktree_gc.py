"""On-demand worktree + branch reclaim (``hermes worktree`` / ``/worktree prune``).

The startup pruner (``cli._prune_stale_worktrees``) is conservative and silent — clean, fully
merged scratch past an age tier only. This module also reclaims trees whose only "dirt" is
untracked scratch (archived first) and branches whose content is on upstream.
"""

from __future__ import annotations

import contextlib
import ctypes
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
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

import psutil

from agent.delegation_context import explicit_board_intent_is_pinned, kanban_path_is_fenced
from hermes_cli.sqlite_safe_read import connect_tracked

from hermes_cli.worktree_registry import (
    DEFAULT_HOLD_SECONDS, SHIPPED_DEFAULT_REASON, Checkout, CheckoutOwner, checkout_records, explicit_preservation,
    filesystem_identity, lifecycle_common,
    lifecycle_git, lifecycle_lock, observe_checkout, save_checkout_records, legacy_hold_fingerprint, lifecycle_blocker,
    source_landed, unrecoverable_content, _lifecycle_run,
)
from hermes_platform.resolver import locate_command
from hermes_cli.worktree_archive import ArchiveError
from utils import atomic_json_write

from utils.git import run_git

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
    from hermes_cli._subprocess_compat import FILTER_DISCOVERY_FAILED, workspace_git
    guarded = workspace_git(cwd)
    if guarded is None:
        return subprocess.CompletedProcess(args=["git", *args], returncode=1, stdout="",
                                           stderr=FILTER_DISCOVERY_FAILED)
    try:
        with legacy_mutation_guard(cwd, args) as why:
            if why:
                return subprocess.CompletedProcess(args, 1, "", why)
            return run_git(args, cwd=cwd, env=guarded[1], timeout=timeout, git=guarded[0])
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


def reclaim_dependencies(repo_root: str, *, dry_run: bool = False) -> list[str]:
    """Delete the reinstallable, git-ignored dependency directories of every tree under
    ``.worktrees/`` that nothing is using. Unlike the sweep, age does not matter (none of it is
    work) and no free space is needed, which is why an emergency reclaim starts here."""
    from hermes_cli import worktree_ops as ops
    from hermes_cli.worktree_archive import ArchiveError
    from hermes_cli.worktree_retention import disposable_dirs
    from hermes_cli.worktree_sweep import live_process_pids, pinned_now
    actions: list[str] = []
    for tree in sorted((Path(os.path.realpath(repo_root)) / ".worktrees").glob("*/")):
        path = str(tree)
        # A symlink or a Windows junction resolves elsewhere: another checkout's files, not this repo's.
        if (os.path.realpath(path) != path or _KANBAN_RE.match(tree.name) or pinned_now(path)
                or ops._worktree_lock_is_live(repo_root, path) == "live" or live_process_pids([path]).get(path)):
            continue
        try:
            dirs = disposable_dirs(tree)
        except ArchiveError:  # git could not list its ignored files: leave the tree alone
            continue
        for rel, keep in dirs:
            if keep:
                actions.append(f"kept {tree.name}/{rel} ({keep})")
                continue
            if dry_run:
                actions.append(f"would delete {tree.name}/{rel} ({_tree_size_mb(tree / rel) or 0} MB)")
                continue
            parent = (tree / rel).parent
            stamp = parent.stat()
            shutil.rmtree(tree / rel, ignore_errors=True)
            # The prune that follows ages trees by mtime. Setting it needs ownership, which deleting
            # does not: on a tree we may empty but not own, that tree just reads as young.
            with contextlib.suppress(OSError):
                os.utime(parent, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            actions.append(f"{'could not delete' if (tree / rel).exists() else 'deleted'} {tree.name}/{rel}")
    return actions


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
    # Selected timestamps (notably run ended_at) are part of the safety snapshot too.
    return _fingerprint(board)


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



@dataclass
class _InventoryBudget:
    seconds: float = 5
    deadline: float = field(init=False)
    entries: int = 0
    bytes: int = 0

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.seconds

    def charge(self, size: int = 0) -> None:
        self.entries += 1
        self.bytes += size
        if self.entries > 10000 or self.bytes > 16 * 1024 * 1024 or time.monotonic() > self.deadline:
            raise ValueError(f"Inventory budget exhausted (10000 entries, 16 MiB, {self.seconds:g} seconds); "
                             "retain and narrow/reconcile the store before retrying")


def _bounded_rows(conn, query: str, budget: _InventoryBudget, params=()) -> list[dict]:
    rows = []
    for row in conn.execute(query, params):
        value = dict(row)
        budget.charge(len(json.dumps(value, ensure_ascii=True).encode()))
        rows.append(value)
    return rows


def _bound_connection(conn, budget: _InventoryBudget) -> None:
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
    conn.set_progress_handler(lambda: int(time.monotonic() > budget.deadline), 1000)


def _bounded_entries(root: Path, budget: _InventoryBudget):
    with os.scandir(root) as entries:
        for entry in entries:
            budget.charge()
            yield Path(entry.path)


def _bounded_text(path: Path, budget: _InventoryBudget) -> str:
    with path.open("rb") as source:
        raw = source.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError(f"Metadata byte budget exhausted (1 MiB): {path}; retain and inspect")
    budget.charge(len(raw))
    return raw.decode("utf-8")

def _board_files(scope: ReconcileScope, records: dict[str, Checkout]) -> list[Path]:
    from hermes_cli.kanban_db import kanban_home
    budget = _InventoryBudget()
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
            for board in sorted(_bounded_entries(boards, budget)):
                if not stat.S_ISDIR(board.stat().st_mode):
                    continue
                db = board / "kanban.db"
                if _path_present(db):
                    paths.add(db)
    return sorted(path.resolve(strict=True) for path in paths)


def _board_storage_identity(path: Path) -> list:
    """Pin main-file custody; SQLite owns ordinary WAL/journal/checkpoint changes.

    Never open/close raw SQLite fds here: that can release this process's POSIX locks.
    """
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode):
        raise ValueError(f"Board is not a regular database file: {path}")
    return [value.st_dev, value.st_ino]


def _checkout_prose_references(record: Checkout) -> set[str]:
    values = {record.path, record.branch.removeprefix("refs/heads/")}
    escaped = {json.dumps(value, ensure_ascii=ascii_only)[1:-1]
               for value in values for ascii_only in (False, True)}
    return values | escaped | {value.replace("/", "\\/") for value in escaped}


def _board_task_ids(conn, path: Path, records: dict[str, Checkout], budget: _InventoryBudget) -> list[str]:
    ids, branches, references = set(), set(), set()
    roots = {Path(record.path) for record in records.values()}
    for record in records.values():
        ids.update(owner.task_id for owner in (record.owner, *record.holders, *record.former_owners)
                   if owner.db == str(path))
        ids.update(Path(record.path).parts)
        ids.update(record.branch.split("/"))
        branches.update((record.branch, record.branch.removeprefix("refs/heads/")))
        # A literal newline in a path may span the prose fields joined by _board_reasons.
        references.update(max(value.split("\n"), key=len) for value in _checkout_prose_references(record))
    # Lexical containment as Path.is_relative_to, without its per-call parent walk.
    root_parts = [root.parts for root in roots]
    conn.create_function("hermes_checkout_path", 1,
                         lambda value: bool(value) and any(Path(value).parts[:len(parts)] == parts
                                                           for parts in root_parts))
    # One pass per row in C substring search: a per-row json_each needle join re-parses the
    # needle list for every event and blew the read budget on a 60k-event board. A non-text
    # value raises inside SQLite, so it fails the read closed instead of silently not matching.
    needles = sorted(references)
    conn.create_function("hermes_mentions_checkout", 1,
                         lambda value: any(map(value.__contains__, needles)))
    queries = ["SELECT id FROM tasks WHERE id IN (SELECT value FROM json_each(?)) "
               "OR branch_name IN (SELECT value FROM json_each(?)) OR hermes_checkout_path(workspace_path)"]
    params = [json.dumps(sorted(ids)), json.dumps(sorted(branches))]
    for table, key, fields, guard in (
        ("tasks", "id", ("body", "result"), "1"),
        ("task_comments", "task_id", ("body",), "1"),
        ("task_events", "task_id", ("payload",), "substr(kind,1,9) != 'checkout_'"),
        ("task_runs", "task_id", ("summary", "metadata"), "1"),
    ):
        contains = " OR ".join(f"hermes_mentions_checkout(COALESCE({field},''))" for field in fields)
        queries.append(f"SELECT {key} AS id FROM {table} WHERE {guard} AND ({contains})")
    try:
        return [row["id"] for row in _bounded_rows(conn, " UNION ".join(queries), budget, params)]
    finally:
        conn.create_function("hermes_checkout_path", 1, None)
        conn.create_function("hermes_mentions_checkout", 1, None)


def _read_board(path: Path, records: dict[str, Checkout]) -> dict:
    """Read existing native tables only; never connect through the migration/repair path."""
    # A full scan of every prose field grows with the board; 5 s failed closed on a 30 MB board
    # under load, so the board read gets a wider but still finite wall-clock bound.
    budget = _InventoryBudget(seconds=30)
    storage = _board_storage_identity(path)
    with contextlib.closing(connect_tracked(path.as_uri() + "?mode=ro", tracking_path=path,
                                            connect_fn=sqlite3.connect, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        _bound_connection(conn, budget)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        required = {
            "tasks": {"id", "status", "workspace_path", "branch_name", "body", "result",
                      "worker_pid", "claim_lock", "current_run_id"},
            "task_comments": {"id", "task_id", "body"},
            "task_events": {"id", "task_id", "kind", "payload"},
            "task_runs": {"id", "task_id", "status", "outcome", "ended_at", "worker_pid", "summary", "metadata"},
        }
        schema = _bounded_rows(conn, "SELECT type,name,tbl_name,sql FROM sqlite_schema "
                               "WHERE tbl_name IN (SELECT value FROM json_each(?)) ORDER BY type,name",
                               budget, (json.dumps(sorted(required)),))
        for table, fields in required.items():
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if not fields <= columns:
                raise ValueError(f"Unknown board schema: {path}/{table}")
        ids = json.dumps(_board_task_ids(conn, path, records, budget))
        board = {"db": str(path), "storage": storage, "schema": schema}
        for table, key, label in (("tasks", "id", "tasks"), ("task_comments", "task_id", "comments"),
                                  ("task_events", "task_id", "events"), ("task_runs", "task_id", "runs")):
            board[label] = _bounded_rows(conn, f"SELECT * FROM {table} WHERE {key} IN "
                                         "(SELECT value FROM json_each(?)) ORDER BY id", budget, (ids,))
    if _board_storage_identity(path) != storage:
        raise ValueError(f"Board changed during inventory: {path}")
    _board_identity(board)
    return board


_TERMINAL_HOLD_STATUSES = frozenset({"done", "archived"})
# Ended sessions of these sources are never resumed in their cwd (delegate pins are separate).
_WORKER_SESSION_SOURCES = frozenset({"kanban", "subagent"})


@dataclass(frozen=True)
class _DispositionMark:
    db: str
    event_id: int
    created_at: int
    owner: str
    default: bool  # the closeout default, which answers only the owner card's own words


def _disposition_mark(record: Checkout, boards: list[dict]) -> _DispositionMark | None:
    """The owner's board event that requested the current trash disposition."""
    if record.physical != "trash":
        return None
    for board in boards:
        if board["db"] != record.owner.db:
            continue
        for event in board["events"]:
            if event["task_id"] != record.owner.task_id or event["kind"] != "checkout_requested":
                continue
            payload = json.loads(event["payload"] or "{}")
            if payload.get("revision") == record.revision and payload.get("physical") == "trash":
                return _DispositionMark(board["db"], event["id"], event["created_at"], record.owner.task_id,
                                        payload.get("reason") == SHIPPED_DEFAULT_REASON)
    return None


def _superseded(board: dict, task: dict, mark: _DispositionMark | None) -> bool:
    """A finished card whose every word predates the owner's explicit trash disposition.

    On the owner's board the event log orders exactly (every native comment, run and result
    lands with an event; payload-less status events such as ``archived`` carry no words);
    across boards only a strictly earlier second counts. A card with no events has no
    provable order and keeps its hold.
    """
    if mark is None or task["status"] not in _TERMINAL_HOLD_STATUSES:
        return False
    same_board = board["db"] == mark.db
    rows = [row for table in ("comments", "events", "runs") for row in board[table] if row["task_id"] == task["id"]]
    if mark.default and not (same_board and task["id"] == mark.owner and not explicit_preservation(task, rows)):
        return False
    times = [task.get("created_at") or 0]
    times += [row["created_at"] for row in board["comments"] if row["task_id"] == task["id"]]
    times += [row.get(key) or 0 for row in board["runs"] if row["task_id"] == task["id"]
              for key in ("started_at", "ended_at")]
    events = [event for event in board["events"] if event["task_id"] == task["id"] and event["payload"]
              and not str(event["kind"]).startswith("checkout_")]
    if not events or (same_board and max(event["id"] for event in events) > mark.event_id):
        return False
    times += [event["created_at"] for event in events]
    return max(times) <= mark.created_at if same_board else max(times) < mark.created_at


_ENDED_RUN_STATUSES = frozenset({
    "done", "completed", "blocked", "crashed", "timed_out", "failed", "released",
    "reclaimed", "review", "review_requested", "scheduled", "gave_up", "cancelled",
    "spawn_failed", "todo", "rate_limited",
})


def _run_ended(run: dict) -> bool:
    """An ended run with a known terminal shape; anything else holds (fail closed).

    ``request_changes`` stamps the closed review run with the task's landing status
    (``ready`` or ``todo``), so its outcome, not its status, says the run ended.
    """
    if run["ended_at"] is None:
        return False
    return run["status"] in _ENDED_RUN_STATUSES or run["outcome"] == "changes_requested"


def _live_run_reasons(task: dict, runs: list[dict], label: str) -> list[str]:
    reasons = []
    if any(task.get(key) for key in ("worker_pid", "claim_lock", "current_run_id")):
        reasons.append(f"worker-or-run:{label}")
    for run in runs:
        if run["task_id"] != task["id"]:
            continue
        if not _run_ended(run):
            reasons.append(f"active-or-unknown-run:{label}")
        if run.get("worker_pid") and psutil.pid_exists(int(run["worker_pid"])):
            reasons.append(f"recorded-worker-live-or-reused:{label}")
    return reasons


def _yields_to_owner(task: dict, mark: _DispositionMark | None, structural: bool, live: bool) -> bool:
    """Another card that only mentions the checkout in prose stops holding it.

    Prose cannot tell a hold from a report: the cards that request a retirement name the path
    next to "retained" and "keeps". A finished card never resumes into the checkout, so its
    words never hold it; an unfinished one's yield only to the owner's explicit trash
    disposition, never the closeout default. A live run or a structural tie (workspace,
    branch or task id) always holds. The caller keeps the owner and native holders out.
    """
    if structural or live:
        return False
    return task["status"] in _TERMINAL_HOLD_STATUSES or (mark is not None and not mark.default)


def _board_reasons(record: Checkout, boards: list[dict]) -> list[str]:
    reasons = []
    owner_seen = False
    known = {record.owner, *record.holders, *record.former_owners}
    mark = _disposition_mark(record, boards)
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
            structural = (owner in known or task["workspace_path"] == record.path
                          or task["branch_name"] in {record.branch, record.branch.removeprefix("refs/heads/")}
                          or task["id"] in Path(record.path).parts or task["id"] in record.branch.split("/")
                          or (task["workspace_path"] and Path(task["workspace_path"]).is_relative_to(record.path)))
            if not structural and not any(value in prose for value in _checkout_prose_references(record)):
                continue
            label = f"{owner.db}#{owner.task_id}"
            runs = _live_run_reasons(task, board["runs"], label)
            reasons.extend(runs)
            superseded = owner not in record.holders and (
                _superseded(board, task, mark)
                or (owner != record.owner and _yields_to_owner(task, mark, structural, bool(runs))))
            if owner == record.owner:
                owner_seen = True
                parked = task["status"] in {"blocked", "scheduled"} and record.physical == "trash"
                if task["status"] not in {"done", "archived", "failed", "cancelled"} and not parked:
                    reasons.append(f"active-owner:{label}")
                default = record.reason == SHIPPED_DEFAULT_REASON or (mark is not None and mark.default)
                if default and explicit_preservation(task, related):
                    reasons.append(f"owner-preservation-over-default:{label}")
            elif owner in record.holders or (owner not in record.former_owners and not superseded):
                reasons.append(f"other-owner:{label}")
            elif owner in record.former_owners and task["status"] not in {"done", "archived", "failed", "cancelled"}:
                reasons.append(f"active-former-owner:{label}")
            digest = legacy_hold_fingerprint(task, related)
            if digest and not superseded and dict(record.legacy_releases).get(label) != digest:
                reasons.append(f"card-hold:{label}:{digest}")
    if not owner_seen:
        reasons.append("owner-task-missing")
    return reasons


def _strict_checkout_reasons(record: Checkout, registration: dict) -> list[str]:
    from hermes_cli.worktree_retention import scan_tree
    from hermes_cli.worktree_archive import submodule_work
    reasons = []
    observed = observe_checkout(Path(record.path), record.owner, allow_detached=True)
    detached = not observed.branch
    branch = () if detached else ("branch",)
    for name in ("common", "admin", *branch, "tip", "path_identity", "admin_identity", "common_identity"):
        if getattr(observed, name) != getattr(record, name):
            reasons.append(f"{name}-drift")
    if (registration.get("HEAD") != record.tip or ("detached" in registration) != detached
            or registration.get("branch") != (None if detached else record.branch)):
        reasons.append("registration-drift")
    if "locked" in registration and (not record.managed_lock or registration["locked"] != record.managed_lock):
        reasons.append("worktree-locked")
    if record.managed_lock and registration.get("locked") != record.managed_lock:
        reasons.append("lifecycle-lock-drift")
    short_branch = record.branch.removeprefix("refs/heads/")
    if short_branch in _PROTECTED_BRANCHES or re.search(r"(^|/)(history|archive|backup)(/|$)", short_branch):
        reasons.append("protected-source-ref")
    if unrecoverable_content(record.path):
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
    if scan.embedded or scan.blind:
        reasons.append("nested-or-unverifiable-repository")
    if detached:
        return reasons + _detached_head_reasons(record)
    tip = lifecycle_git(record.path, "rev-parse", "--verify", record.branch + "^{commit}").strip()
    if tip != record.tip:
        reasons.append("source-tip-drift")
    return reasons


def _detached_head_reasons(record: Checkout) -> list[str]:
    """A checkout whose HEAD was detached no longer holds its recorded branch, so that branch
    is never retired from here; and trashing the tree must not drop the detached commit, which
    must already be on the (retained) recorded branch or landed on both mains.
    """
    reasons = ["detached-head-source-retire"] if record.source == "retire" else []
    exists = _lifecycle_run(record.path, "rev-parse", "--verify", "--quiet", record.branch + "^{commit}")
    if exists.returncode not in (0, 1):
        raise OSError(f"git rev-parse failed ({exists.returncode}): {exists.stderr.strip()}")
    on_branch = False
    if exists.returncode == 0:
        ancestry = _lifecycle_run(record.path, "merge-base", "--is-ancestor", record.tip, record.branch)
        if ancestry.returncode not in (0, 1):
            raise OSError(f"git merge-base failed ({ancestry.returncode}): {ancestry.stderr.strip()}")
        on_branch = ancestry.returncode == 0
    if not on_branch and not all(source_landed(record.path, record.tip, main)
                                 for main in ("refs/heads/main", "refs/remotes/origin/main")):
        reasons.append("detached-head-unique-commits")
    return reasons


# Feature-branch namespaces the reconciler may retire once landed. ``feat/``, ``fix/`` and
# ``perf/`` are the delivery path's PR branches; without them no landed PR branch ever retired.
_RETIRABLE_PREFIXES = ("wt/", "ang/", "hermes/", "pr-", "feature/", "feat/", "fix/", "perf/")


def _source_retirement_reasons(repo: Path, record: Checkout) -> list[str]:
    if record.source != "retire":
        return []
    reasons = []
    short = record.branch.removeprefix("refs/heads/")
    if not short.startswith(_RETIRABLE_PREFIXES):
        reasons.append("not-eligible-feature-ref")
    if record.source_hold:
        reasons.append("source-hold:" + record.source_hold)
    if lifecycle_git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        reasons.append("shallow-source-history")
    if (Path(record.common) / "info" / "grafts").exists():
        reasons.append("grafted-source-history")
    for main in ("refs/heads/main", "refs/remotes/origin/main"):
        if not source_landed(repo, record.tip, main):
            reasons.append("source-not-contained:" + main)
    return reasons


def _source_proof(repo: Path, record: Checkout) -> dict[str, str]:
    if record.source != "retire":
        return {}
    return {ref: lifecycle_git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()
            for ref in (record.branch, "refs/heads/main", "refs/remotes/origin/main")}


# An unreadable terminal process holds candidates no longer than an unstated hold (ORG: 24h).
_INTERACTIVE_HOLD_SECONDS = DEFAULT_HOLD_SECONDS


def _interactive(pid: int) -> bool:
    """Whether the process may be this user's terminal work, from world-readable
    ``/proc/<pid>/stat`` (raw ``tty_nr``, not a ``/dev`` lookup a private devpts would hide).

    With a terminal: this UID on the process or its session leader (a root ``sudo`` child of
    the user's shell counts; a root ``agetty`` login prompt does not). Without one: this
    user's process in a session whose leader is gone (``nohup``/``disown`` after its terminal
    closed). A process leading its own tty-less session, or one whose leader is alive, is a
    service.
    """
    with open(f"/proc/{pid}/stat", "rb") as stat_file:
        fields = stat_file.read().rpartition(b")")[2].split()
    session, terminal = int(fields[3]), int(fields[4])
    user = psutil.Process().uids().real
    if not terminal:
        if session in (0, pid) or user not in psutil.Process(pid).uids():
            return False
        try:
            psutil.Process(session)
        except psutil.NoSuchProcess:
            return True
        return False
    for member in {pid, session}:
        try:
            if user in psutil.Process(member).uids():
                return True
        except psutil.NoSuchProcess:
            return True  # an orphaned terminal session has no provable owner
    return False


def _opaque_process_hits(process: psutil.Process, paths: list[str], error: Exception) -> dict[str, str]:
    """A process whose cwd, exe and fds the kernel hides from us.

    Same-UID processes in another user namespace (the gateway runs in one), with capabilities
    (``systemd --user``) or non-dumpable are as hidden as root's; failing closed on all of them
    made retirement unreachable. What stays readable still bounds them: argv naming the
    checkout is a consumer, and a process in this user's terminal session (or one a closed
    terminal left behind) may sit in it, so both retain. A daemon leading its own tty-less
    session, or another user's console, is not a checkout consumer. Residual, accepted for an
    explicit ``--apply --select``: a same-UID tty-less process outside the sandbox whose session
    leader is alive (an editor or VS Code server, a non-pty ``ssh host cmd``, a ``setsid`` or
    ``systemd-run`` job) is not seen unless its argv names the checkout. Kanban, session, job
    and install bindings cover agent use, and Trash keeps such a miss recoverable.

    An unreadable terminal process is an implicit hold on every candidate, so it lapses like
    any hold without an expiry (ORG default, 24h): one forgotten SSH shell or ``nano`` left
    open for days retained every checkout and the nightly backstop applied nothing. Past
    ``_INTERACTIVE_HOLD_SECONDS`` of process age only argv naming a checkout still retains.
    """
    try:
        arguments = process.cmdline()
        interactive = _interactive(process.pid)
        recent = interactive and time.time() - process.create_time() < _INTERACTIVE_HOLD_SECONDS
    except psutil.NoSuchProcess:
        return {}
    except (psutil.Error, OSError, ValueError, IndexError) as exc:
        return {path: f"unknown-process-state:{process.pid}:{type(exc).__name__}" for path in paths}
    hits = {}
    for path in paths:
        if any(path in argument for argument in arguments):
            hits[path] = f"live-process:{process.pid}"
        elif recent:
            hits[path] = f"unknown-process-state:{process.pid}:{type(error).__name__}:interactive"
    return hits


def _process_consumers(paths: list[str]) -> dict[str, list[str]]:
    """No argv-based process identity guesses; argv is only checked for checkout paths."""
    hits = {path: [] for path in paths}
    for process in psutil.process_iter():
        own = process.pid == os.getpid()
        try:
            locations, hidden = [], None
            # Our own fds are this run's lifecycle lock and stores, not a consumer.
            for read in (lambda: [process.cwd()], lambda: [process.exe()],
                         lambda: [] if own else [f.path for f in process.open_files()]):
                try:
                    locations.extend(read())
                except psutil.NoSuchProcess:
                    raise
                except (psutil.Error, OSError) as exc:
                    hidden = exc
            arguments = process.cmdline() if not own and hidden is None else []
            for path in paths:
                if (any(Path(p).is_relative_to(path) for p in locations if p)
                        or any(path in argument for argument in arguments)):
                    hits[path].append(f"live-process:{process.pid}")
            if hidden is not None:
                for path, reason in _opaque_process_hits(process, paths, hidden).items():
                    hits[path].append(reason)
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError) as exc:
            for path in paths:
                hits[path].append(f"unknown-process-state:{process.pid}:{type(exc).__name__}")
    return hits



def _parts(location) -> tuple[str, ...]:
    """Lexical components for prefix matching; equivalent to Path.is_relative_to but computed once.

    Path.is_relative_to walks .parents on every call, which made path x record matching
    dominate the inventory's time budget on wide candidate roots.
    """
    return tuple(os.path.normcase(part) for part in Path(location).parts)


def _within(location: tuple[str, ...], path: tuple[str, ...]) -> bool:
    return location[:len(path)] == path


def _active_jobs(jobs: list, budget: _InventoryBudget) -> list[tuple[tuple[str, ...] | None, str | None]]:
    """Read each stored job record once; the budget counts records read, not path comparisons.

    Returns (workdir parts, local chat id) for runnable jobs only.
    """
    from cron.jobs import is_job_runnable, is_terminal_job
    active = []
    for job in jobs:
        budget.charge()
        if not isinstance(job, dict):
            raise ValueError("Unknown scheduled-job record")
        if not is_job_runnable(job) or is_terminal_job(job):
            continue
        origin = job.get("origin") or {}
        workdir = job.get("workdir")
        local = str(origin.get("platform", "")).lower() == "local"
        active.append((_parts(workdir) if workdir else None,
                       str(origin.get("chat_id", "")) if local else None))
    return active


def _job_consumes(jobs, path: tuple[str, ...], chats) -> bool:
    """In-memory match over already-read runnable jobs (see _active_jobs)."""
    return any((workdir is not None and _within(workdir, path)) or (chat is not None and chat in chats)
               for workdir, chat in jobs)

def _session_consumers(db: Path, paths: list[str], budget: _InventoryBudget, jobs: list) -> dict[str, list[str]]:
    # Share the native maintenance predicates, but bypass empty-on-error compatibility helpers.
    # The explicitly named profile DB is read-only: no ambient profile, migration or secret hydration.
    from persistence.sqlite.housekeeping.maintenance import read_tree_sessions
    hits = {path: [] for path in paths}
    with contextlib.closing(connect_tracked(db.resolve().as_uri() + "?mode=ro", tracking_path=db,
                                            connect_fn=sqlite3.connect, uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        _bound_connection(conn, budget)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        served, bound = set(), set()
        chats = {path: set() for path in paths}
        with contextlib.closing(read_tree_sessions(conn, paths)) as sessions:
            for matches, row in sessions:
                budget.charge(len(json.dumps(row, ensure_ascii=True).encode()))
                for path in matches:
                    if row["served"]:
                        served.add(path)
                    # An ended worker session is never resumed in place and its transcript
                    # lives in state.db; a resumable interactive one may come back to its cwd.
                    if row["served"] or row["pending"] or (
                            row["retained"] and row["source"] not in _WORKER_SESSION_SOURCES):
                        bound.add(path)
                    if row["chat_id"] is not None:
                        chats[path].add(row["chat_id"])
        delegates = _bounded_rows(conn,
            "SELECT state, record_json FROM resumable_subagents WHERE pinned=1 "
            "AND state IN ('resumable','superseded','running','claimed') "
            "AND (expires_at IS NULL OR expires_at > ?) LIMIT 10001", budget, (time.time(),))
        # Resolve each delegate's locations once (one repository discovery per baseline root),
        # then match every path in memory: budget charges follow records read, not paths x records.
        delegate_locations = []
        for row in delegates:
            document = json.loads(row["record_json"])
            if not isinstance(document, dict):
                raise ValueError(f"Unknown delegate record: {db}")
            locations = list(document.get("pin_paths") or ())
            if row["state"] in {"running", "claimed"}:
                locations.extend([document.get("cwd"), document.get("start_cwd"),
                                  (document.get("worktree") or {}).get("path")])
                # A running child can create a checkout after its baseline was taken.
                # Unknown repository discovery retains rather than using empty-on-error helpers.
                baselines = dict(document.get("repo_baselines") or {})
                start = document.get("start_cwd") or document.get("cwd")
                if start and document.get("worktrees_at_start"):
                    baselines[start] = document["worktrees_at_start"]
                for root, baseline in baselines.items():
                    budget.charge()
                    locations.extend(p for p in registered_checkouts(Path(root)) if p not in baseline)
            delegate_locations.append([_parts(p) for p in locations if p])
        for path in paths:
            parts = _parts(path)
            if path in bound:
                hits[path].append(f"session-binding:{db}")
            if _job_consumes(jobs, parts, () if path in served else chats[path]):
                hits[path].append(f"session-job-binding:{db}")
            for locations in delegate_locations:
                if any(_within(p, parts) for p in locations):
                    hits[path].append(f"delegate-binding:{db}")
    return hits


def _install_metadata(home: Path, budget: _InventoryBudget):
    """Only PM metadata levels, never dependency payloads or generation/venv contents."""
    root = home / "installs"
    if root.is_symlink():
        yield root
    elif _path_present(root):
        for install in _bounded_entries(root, budget):
            if install.is_symlink():
                yield install
                continue
            if not install.is_dir():
                continue
            for entry in _bounded_entries(install, budget):
                if entry.is_symlink() or entry.name in {"facts.json", ".project-root", "active.json"}:
                    yield entry
                elif entry.name in {"inputs", "test-environment", "environments"} and entry.is_dir():
                    for metadata in _bounded_entries(entry, budget):
                        if metadata.is_symlink() or metadata.name in {".project-root", "active.json", "facts.json"}:
                            yield metadata


def _stored_consumers(paths: list[str]) -> dict[str, list[str]]:
    """Bounded authoritative session/delegate bindings and install/launcher metadata."""
    from hermes_constants import get_default_hermes_root, get_hermes_home
    # Load the job predicates before the deadline starts: it bounds store reads, not cold imports.
    import cron.jobs
    budget = _InventoryBudget()
    homes = {get_default_hermes_root(), get_hermes_home()}
    profiles = get_default_hermes_root() / "profiles"
    if _path_present(profiles):
        homes.update(p for p in _bounded_entries(profiles, budget) if stat.S_ISDIR(p.stat().st_mode))
    hits = {path: [] for path in paths}

    def reference(value, label):
        text = json.dumps(value, ensure_ascii=False, default=str)
        for path in paths:
            if path in text or json.dumps(path, ensure_ascii=False)[1:-1] in text:
                hits[path].append(label)

    for home in sorted(homes):
        jobs_file = home / "cron" / "jobs.json"
        jobs = []
        if _path_present(jobs_file):
            value = json.loads(_bounded_text(jobs_file, budget))
            jobs = value.get("jobs") if isinstance(value, dict) else value
            if not isinstance(jobs, list):
                raise ValueError(f"Unknown scheduled-job store: {jobs_file}")
            jobs = _active_jobs(jobs, budget)
        for path in paths:
            if _job_consumes(jobs, _parts(path), ()):
                hits[path].append(f"job-binding:{jobs_file}")
        db = home / "state.db"
        if _path_present(db):
            for path, reasons in _session_consumers(db, paths, budget, jobs).items():
                hits[path].extend(reasons)
        for entry in _install_metadata(home, budget):
            value = str(entry.resolve(strict=True)) if entry.is_symlink() else _bounded_text(entry, budget)
            reference(value, f"install-or-job-reference:{entry}")
    locations = [sys.executable, str(Path(__file__).resolve()), *[p for p in sys.path if os.path.isabs(p)]]
    reference(locations, "running-install-reference")
    for candidate in locate_command("hermes").present:
        launcher = Path(candidate.value)
        reference(str(launcher.resolve()), "launcher-reference")
        reference(_bounded_text(launcher, budget), "launcher-source-reference")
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
    paths = set(registrations) | {path for path, record in records.items()
                                  if not _settled(scope.repo, path, record, registrations)}
    for root in scope.roots:
        try:
            with os.scandir(root) as entries:
                paths.update(entry.path for entry in entries if entry.is_symlink() or entry.is_dir())
        except OSError as exc:
            errors.append(f"checkout-root-inventory:{root}:{exc}")
            paths.add(str(root))
    boards = []
    try:
        boards = [_read_board(path, records) for path in _board_files(scope, records)]
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        errors.append(f"board-inventory (bounded read; inspect schema/size or narrow scope):{exc}")
    consumers = {path: [] for path in paths}
    try:
        for inventory in (_process_consumers(sorted(paths)), _stored_consumers(sorted(paths))):
            for path, why in inventory.items():
                consumers[path].extend(why)
    except (OSError, ValueError, ImportError, sqlite3.Error) as exc:
        errors.append(f"consumer-inventory (bounded read; inspect schema/size or narrow scope):{exc}")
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


def retry_shipped_defaults(scope: ReconcileScope) -> list[str]:
    """Retry the closeout default for finished cards whose checkout still has no disposition.

    The default ran once at card close and kept the registry's retain receipt on any doubt (a
    PR not merged yet, a probe error, a since-removed hold), and nothing ever asked again, so
    those checkouts stayed forever (retention policy t_8c3d3275: dispose by default once a
    card closes). Each reconcile report retries it first, on the owner's existing board. Every gate
    in ``default_shipped_disposition`` still applies, and the report re-verifies them all.
    Returns the checkout features that now carry the default.
    """
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_workspace import default_shipped_disposition, get_checkout
    if explicit_board_intent_is_pinned():
        raise PermissionError("Cross-board reconciliation requires a controller context")
    try:
        records = checkout_records(lifecycle_common(scope.repo))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Shipped-default retry skipped: %s", exc)
        return []
    recorded = []
    for record in sorted(records.values(), key=lambda r: r.path):
        db = Path(record.owner.db)
        if (record.state != "ready" or record.holders or record.source_hold or record.physical_hold
                or (record.physical, record.source, record.reason) != ("retain", "retain", Checkout.reason)
                or not db.is_absolute() or db.is_symlink() or not db.is_file()):  # never create a board
            continue
        try:
            # Read status without the init/migration path; write only for an eligible card.
            with contextlib.closing(connect_tracked(db.resolve().as_uri() + "?mode=ro", tracking_path=db,
                                                    connect_fn=sqlite3.connect, uri=True, timeout=1)) as conn:
                conn.execute("PRAGMA query_only=ON")
                row = conn.execute("SELECT status FROM tasks WHERE id = ?", (record.owner.task_id,)).fetchone()
            if row is None or row[0] not in {"done", "archived"}:
                continue
            with contextlib.closing(connect(db)) as conn:
                default_shipped_disposition(conn, record.owner.task_id)
                after = get_checkout(conn, record.owner.task_id)
        except Exception as exc:  # one odd board must never stop the report
            logger.warning("Shipped-default retry for %s failed: %s", record.feature, exc, exc_info=True)
            continue
        if after is not None and after.reason == SHIPPED_DEFAULT_REASON:
            recorded.append(record.feature)
    return recorded


def _settled(repo: Path, path: str, record: Checkout, registered: dict) -> bool:
    """A record that protects nothing any more: its checkout directory, Git registration,
    admin directory and branch are all gone (trashed and retired, or cleaned up by hand).
    Such records stayed in every report as retained targets forever; reports now leave them
    out. The ledger keeps them, so custody lookups for their cards are unchanged. Any doubt
    (an unreadable path, a failed probe) keeps the record in the report.
    """
    from hermes_cli.worktree_registry import _lifecycle_run
    try:
        return not (_path_present(Path(path)) or path in registered or _path_present(Path(record.admin))
                    or _lifecycle_run(repo, "rev-parse", "--verify", "--quiet",
                                      record.branch + "^{commit}").returncode != 1)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def write_reconcile_report(scope: ReconcileScope, receipt: Path) -> dict:
    retry_shipped_defaults(scope)
    report = reconcile_report(scope)
    destination = receipt.resolve()
    if any(destination.is_relative_to(Path(row["path"])) for row in report["targets"]):
        raise ValueError("Receipt must be outside every candidate checkout")
    if receipt.exists():
        raise ValueError("Receipt already exists; choose a new report path to preserve evidence")
    atomic_json_write(receipt, {"version": 1, "report": report, "actions": []}, fsync_dir=True)
    return report


def _rename_noreplace(source_fd: int, source: str, target_fd: int, target: str) -> None:
    """Require the kernel's atomic no-clobber rename; never emulate it with stat/rename."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError("Safe acquisition unavailable: renameat2(RENAME_NOREPLACE) required")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(source_fd, os.fsencode(source), target_fd, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, f"Safe acquisition/restore refused: {os.strerror(error)}")


@contextlib.contextmanager
def _pinned_directory(path: Path):
    """Pin every ancestor without following symlinks, retaining fds through mutation."""
    if not path.is_absolute() or ".." in path.parts or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError(f"Safe directory pin unavailable: {path}")
    parts = path.parts[1:]
    if not parts:
        raise ValueError("A filesystem root cannot be a retirement custody directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        # Start at a trusted real ancestor: hardened hosts may refuse opening '/'.
        fd = os.open(str(Path(path.anchor) / parts[0]), flags)
        stack.callback(os.close, fd)
        chain = []
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, child)
            chain.append((fd, part, child))
            fd = child

        def validate():
            for parent, name, child in chain:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                pinned = os.fstat(child)
                if (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino):
                    raise ValueError(f"Pinned ancestor changed: {path}")
        validate()
        yield fd, validate


def _trash_exact(path: Path, identity: tuple[int, int], *, common: Path,
                 common_identity: tuple[int, int], record_action, revalidate=None) -> str:
    """Acquire reversible private custody before gio can see the target.

    The common Git directory is trusted controller custody, not a boundary against malicious
    same-UID code. Source-path replacement cannot redirect gio to the new original-path entry.
    Every unresolved move remains named in the receipt; never overwrite a recovery destination.
    """
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    if not data.is_absolute() or data.resolve().is_relative_to(path):
        raise ValueError("Trash data root must be absolute and outside the retiring directory")
    with _pinned_directory(path.parent) as (parent_fd, validate_parent), \
            _pinned_directory(common) as (common_fd, validate_common):
        source_fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        with contextlib.ExitStack() as stack:
            stack.callback(os.close, source_fd)
            source = os.fstat(source_fd)
            if (source.st_dev, source.st_ino) != identity:
                raise ValueError(f"Path identity changed before acquisition: {path}")
            pinned_common = os.fstat(common_fd)
            if (pinned_common.st_dev, pinned_common.st_ino) != common_identity:
                raise ValueError("Common repository identity changed before acquisition")
            name = "hermes-retirement-" + uuid.uuid4().hex
            os.mkdir(name, mode=0o700, dir_fd=common_fd)
            os.fsync(common_fd)
            stage_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=common_fd)
            stack.callback(os.close, stage_fd)
            stage_identity = os.fstat(stage_fd)
            staging = common / name / "payload"
            details = {"original": str(path), "staging": str(staging), "expected_identity": identity,
                       "parent_identity": (os.fstat(parent_fd).st_dev, os.fstat(parent_fd).st_ino),
                       "staging_identity": (stage_identity.st_dev, stage_identity.st_ino)}

            def validate_stage():
                validate_common()
                current = os.stat(name, dir_fd=common_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (stage_identity.st_dev, stage_identity.st_ino):
                    raise ValueError("Private staging identity changed")

            record_action("acquisition-intent", **details)
            validate_parent()
            validate_stage()
            _rename_noreplace(parent_fd, path.name, stage_fd, "payload")
            os.fsync(parent_fd)
            os.fsync(stage_fd)
            acquired = os.stat("payload", dir_fd=stage_fd, follow_symlinks=False)
            acquired_identity = (acquired.st_dev, acquired.st_ino)
            record_action("acquired", **details, acquired_identity=acquired_identity)
            try:
                if acquired_identity != identity:
                    raise ValueError("Acquired entry differs from pinned source; refusing Trash")
                record_action("trash-intent", **details)
                validate_stage()
                if revalidate is not None:
                    revalidate(staging)
                validate_stage()
                if filesystem_identity(staging) != identity:
                    raise ValueError("Acquired identity changed before Trash")
            except (OSError, ValueError, ArchiveError, subprocess.SubprocessError) as exc:
                try:
                    validate_parent()
                    _rename_noreplace(stage_fd, "payload", parent_fd, path.name)
                    os.fsync(stage_fd)
                    os.fsync(parent_fd)
                except (OSError, ValueError) as restore_error:
                    record_action("acquisition-retained", **details, acquired_identity=acquired_identity,
                                  error=str(exc), recovery_error=str(restore_error))
                else:
                    record_action("acquisition-restored", **details, acquired_identity=acquired_identity, error=str(exc))
                raise
            validate_stage()
            custody = _trash_acquired(staging, identity)
            validate_stage()
            os.fsync(stage_fd)
            record_action("acquired-trashed", **details, trash_custody=custody)
            return custody


def _trash_acquired(path: Path, identity: tuple[int, int]) -> str:
    """gio sees only the exclusively acquired name inside trusted private custody."""
    data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    if not data.is_absolute() or data.resolve().is_relative_to(path):
        raise ValueError("Trash data root must be absolute and outside the retiring directory")
    command = locate_command("gio").command
    if not command:
        raise OSError("gio is required for lifecycle retirement")
    result = subprocess.run([*command, "trash", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL, timeout=60, check=False)
    if result.returncode:
        raise OSError(f"gio trash failed ({result.returncode}): {result.stderr.strip()}")
    if path.exists() or path.is_symlink():
        raise OSError(f"Trash did not retire exact path: {path}")
    trash = data / "Trash"
    for info in sorted((trash / "info").glob("*.trashinfo")):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(info.read_text(encoding="utf-8-sig"))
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
    boards = [_read_board(path, records) for path in _board_files(scope, records)]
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
    if (admin / "gitdir").read_text(encoding="utf-8-sig").strip() != str(Path(record.path) / ".git"):
        raise ValueError("Registration path backpointer changed")
    if (admin / (admin / "commondir").read_text(encoding="utf-8-sig").strip()).resolve() != Path(record.common):
        raise ValueError("Registration common repository changed")
    if "detached" not in expected and lifecycle_git(repo, "rev-parse", "--verify", record.branch).strip() != record.tip:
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
    def action(phase, **details):
        _write_action(receipt, journal, record.path, phase, **details)

    def revalidate(staging):
        _verify_board_and_consumers(scope, report, record, str(staging))
        _verify_registration(scope.repo, target, record)
        acquired = replace(record, path=str(staging))
        reasons = _strict_checkout_reasons(acquired, target["registration"])
        if reasons:
            raise ValueError("Acquired checkout gate: " + "; ".join(reasons))

    custody = _trash_exact(Path(record.path), record.path_identity, common=common,
                           common_identity=record.common_identity, record_action=action, revalidate=revalidate)
    _write_action(receipt, journal, record.path, "checkout-trashed", checkout_custody=custody)
    _verify_board_and_consumers(scope, report, record, custody)
    _verify_registration(scope.repo, target, record)
    _write_action(receipt, journal, record.path, "registration-intent", admin=record.admin)
    admin_custody = _trash_exact(Path(record.admin), record.admin_identity, common=common,
                                 common_identity=record.common_identity, record_action=action)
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
        journal = json.loads(receipt.read_text(encoding="utf-8-sig"))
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
