"""Per-profile registry of every repository Hermes has created a worktree in.

The 6-hourly cron sweep (``cron.scheduler._worktree_maintenance_repos``) only knew the Hermes
checkout and cron job workdirs, so trees made by ``hermes -w`` / ``/worktree new`` / subagent
isolation / the Desktop git pane in any other repo were never swept. Each creation path records
its repo here; the sweep unions this list with its other sources.

The file lives under the ACTIVE profile's home (``get_hermes_home()``), so one profile's sweep
never visits another profile's repos. Writes are atomic under a cross-process lock; entries whose
repo no longer exists are dropped on every read-modify-write and filtered on read.
"""

from __future__ import annotations

import logging
import json
import hashlib
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from hermes_cli._subprocess_compat import workspace_git
from utils import atomic_json_write
from utils.git import run_git

logger = logging.getLogger(__name__)

_REGISTRY_NAME = "worktree_repos.json"
_holder = threading.local()


def registry_path() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / _REGISTRY_NAME


def _repo_exists(repo: str) -> bool:
    return (Path(repo) / ".git").exists()


def _read(path: Path) -> list[str]:
    from utils import read_json_or_empty
    repos = read_json_or_empty(path).get("repos")
    return [r for r in repos if isinstance(r, str) and r] if isinstance(repos, list) else []


def registered_repos() -> list[str]:
    """Registered repo roots that still exist (read-only; never creates the file)."""
    try:
        return [r for r in _read(registry_path()) if _repo_exists(r)]
    except Exception:
        logger.debug("worktree registry read failed", exc_info=True)
        return []


def record_worktree_repo(repo_root) -> None:
    """Remember *repo_root* as a repo with Hermes-made worktrees. Never raises."""
    if not repo_root:
        return
    try:
        from hermes_cli.auth import _file_lock
        from utils import atomic_json_write

        repo = os.path.realpath(str(repo_root))
        path = registry_path()
        with _file_lock(path.with_name(path.name + ".lock"), _holder, 5.0,
                        "Timed out waiting for the worktree registry lock"):
            current = _read(path)
            kept = [r for r in dict.fromkeys(current) if _repo_exists(r)]
            if repo in kept and kept == current:
                return
            if repo not in kept:
                kept.append(repo)
            atomic_json_write(path, {"version": 1, "repos": kept})
    except Exception:
        logger.debug("worktree registry update failed for %s", repo_root, exc_info=True)


@dataclass(frozen=True)
class CheckoutOwner:
    db: str
    task_id: str


@dataclass(frozen=True)
class Checkout:
    """Version-one checkout custody, independent of a task's execution workspace."""

    common: str
    path: str
    admin: str
    branch: str
    tip: str
    owner: CheckoutOwner
    feature: str
    path_identity: tuple[int, int]
    admin_identity: tuple[int, int]
    common_identity: tuple[int, int] = ()
    managed_lock: str = ""
    holders: tuple[CheckoutOwner, ...] = ()
    former_owners: tuple[CheckoutOwner, ...] = ()
    legacy_releases: tuple[tuple[str, str], ...] = ()
    source_hold: str = ""
    physical_hold: str = ""
    physical: str = "retain"
    source: str = "retain"
    reason: str = "Retained until cleanup owner explicitly records post-work disposition"
    revision: int = 1
    version: int = 1
    state: str = "pending"

    @classmethod
    def from_dict(cls, value: dict) -> Checkout:
        data = dict(value)
        data["owner"] = CheckoutOwner(**data["owner"])
        data["holders"] = tuple(CheckoutOwner(**o) for o in data["holders"])
        data["former_owners"] = tuple(CheckoutOwner(**o) for o in data.get("former_owners", ()))
        data["legacy_releases"] = tuple(tuple(pair) for pair in data.get("legacy_releases", ()))
        for key in ("path_identity", "admin_identity", "common_identity"):
            data[key] = tuple(data.get(key, ()))
        record = cls(**data)
        if (record.version != 1 or record.revision < 1
                or record.physical not in {"retain", "trash"}
                or record.source not in {"retain", "retire"}
                or record.state not in {"pending", "ready", "trashed", "retired", "failed"}
                or not record.reason.strip()):
            raise ValueError("Invalid checkout lifecycle record")
        return record


def _lifecycle_run(repo: str | Path, *args: str) -> subprocess.CompletedProcess:
    """Offline git on the gated workspace binary (no repo hooks, filters or transport).

    ``surrogateescape``: a path git prints is passed back as a pathspec byte-for-byte.
    """
    guarded = workspace_git(repo)
    if guarded is None:
        raise OSError("Cannot establish noninteractive Git environment")
    env = {**guarded.env, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    return run_git(["--no-replace-objects", "-C", str(repo), *args], cwd=None, env=env, timeout=30,
                   git=guarded.git, errors="surrogateescape")


def lifecycle_git(repo: str | Path, *args: str) -> str:
    """Strict, offline Git probe: failures never become empty successful inventory."""
    result = _lifecycle_run(repo, *args)
    if result.returncode:
        raise OSError(f"git {args[0]} failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout


# Ignored content a tool rebuilds from the tracked tree; anything else ignored is evidence.
# Cache names are unambiguous anywhere; an environment directory counts only at the root.
_REGENERABLE_NAMES = frozenset({
    "__pycache__", ".pytest_cache", ".pytest-cache", ".ruff_cache", ".mypy_cache", ".hypothesis",
    "node_modules",
    "test_durations.json",  # scripts/run_tests_parallel.py timing cache
})
_REGENERABLE_ROOT_NAMES = frozenset({".venv", "venv", ".tox", ".nox"})
_REGENERABLE_SUFFIXES = (".pyc", ".pyo")
_REGENERABLE_ROOT_DIRS = (".hermes/bin/",)  # PM-written checkout launchers (pm/environments.py)


def _regenerable(entry: str) -> bool:
    parts = entry.rstrip("/").split("/")
    return (any(part in _REGENERABLE_NAMES for part in parts) or parts[0] in _REGENERABLE_ROOT_NAMES
            or entry.endswith(_REGENERABLE_SUFFIXES)
            or any((entry.rstrip("/") + "/").startswith(root) for root in _REGENERABLE_ROOT_DIRS))


def unrecoverable_content(path: str | Path) -> bool:
    """Staged, modified, untracked or non-regenerable ignored content in a checkout.

    ``matching`` reports an ignored directory once; a directory outside the allowlist is
    expanded so evidence inside it (``.hermes/`` beside its launchers) still counts.
    """
    entries = lifecycle_git(path, "status", "--porcelain", "-z", "--ignored=matching",
                            "--untracked-files=all").split("\0")
    for entry in filter(None, entries):
        if not entry.startswith("!! "):
            return True
        relative = entry[3:]
        if _regenerable(relative):
            continue
        if not relative.endswith("/"):
            return True
        inside = lifecycle_git(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                               "--", relative).split("\0")
        if not all(_regenerable(item) for item in inside if item):
            return True
    return False


def source_landed(repo: str | Path, tip: str, main: str) -> bool:
    """Every change on ``tip`` is already on ``main``: ancestry, patch-equivalent commits
    (``git cherry``, only when no merge commit could carry changes it skips), or a squash
    merge proven offline by a conflict-free merge of ``tip`` that gives back the merged-into
    tree: either ``main`` itself, or a commit on ``main``'s first-parent line merged into its
    own parent (the squash commit, still provable after ``main`` later edits the same lines).
    A conflicted merge never counts (merge-ort may write main's side of a binary or
    modify/delete conflict without markers), and the merge proof runs with attributes off and
    is refused where configuration or ``info/attributes`` could select a merge driver that
    resolves to main's side.
    """
    if not lifecycle_git(repo, "rev-list", tip, "--not", main).strip():
        return True
    if not lifecycle_git(repo, "rev-list", "--merges", tip, "--not", main).strip():
        cherry = lifecycle_git(repo, "cherry", main, tip).splitlines()
        if cherry and all(line.startswith("- ") for line in cherry):
            return True
    drivers = _lifecycle_run(repo, "config", "--get-regexp", r"^merge\.(default|.+\.driver)$")
    info = Path(lifecycle_git(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/attributes").strip())
    if drivers.returncode != 1 or (info.is_file() and "merge" in info.read_text(encoding="utf-8-sig", errors="replace")):
        return False
    return _merge_gives_back(repo, main, tip, main) or _squash_commit_on(repo, tip, main)


# Bounds on the squash-commit search; past them the branch is kept, never guessed landed.
_SQUASH_PROOF_MAX_PATHS = 2000
_SQUASH_PROOF_PATHSPEC = 8
_SQUASH_PROOF_MAX_COMMITS = 50


def _squash_commit_on(repo: str | Path, tip: str, main: str) -> bool:
    """Whether a commit on ``main``'s first-parent line is ``tip`` merged into its own parent.

    A squash commit is made after the tip and touches the branch's paths, so a few of them
    find it (a pathspec per changed file makes the history walk minutes long). Every merge-tree
    across a long-diverged base costs seconds, so a candidate runs one only when its sampled
    paths look like that merge's output (``_squash_could_leave``).
    """
    base = lifecycle_git(repo, "merge-base", main, tip).strip()
    paths = [p for p in lifecycle_git(repo, "diff", "--no-renames", "--name-only", "-z", base, tip).split("\0") if p]
    if not paths or len(paths) > _SQUASH_PROOF_MAX_PATHS:
        return False
    sample = paths[:_SQUASH_PROOF_PATHSPEC]
    made = lifecycle_git(repo, "show", "-s", "--format=%ct", tip).strip()
    candidates = lifecycle_git(repo, "--literal-pathspecs", "rev-list", "--first-parent", "--min-parents=1",
                               f"--max-count={_SQUASH_PROOF_MAX_COMMITS}", f"--max-age={made}",
                               main, "^" + base, "--", *sample).split()
    if not candidates:
        return False
    at_base, at_tip = _blobs(repo, base, sample), _blobs(repo, tip, sample)
    for commit in candidates:
        parent, landed = _blobs(repo, commit + "^1", sample), _blobs(repo, commit, sample)
        if all(_squash_could_leave(parent.get(p), landed.get(p), at_base.get(p), at_tip.get(p)) for p in sample) \
                and _merge_gives_back(repo, commit + "^1", tip, commit):
            return True
    return False


def _squash_could_leave(parent: str | None, landed: str | None, base: str | None, tip: str | None) -> bool:
    """Cheap pre-check of one branch-changed path before the merge proof (which alone decides).

    Where main's side still holds the base, the merge takes the tip's version; where it holds
    neither, a squash brings the branch's edit in. A wrong guess only keeps a landed branch;
    it can never mark one landed.
    """
    if parent == base:
        return landed == tip
    return parent == tip or landed != parent


def _blobs(repo: str | Path, commit: str, paths: list[str]) -> dict[str, str]:
    """Mode, type and object id per path in ``commit``; an absent path is missing from the map."""
    entries = lifecycle_git(repo, "--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", commit, "--", *paths).split("\0")
    return {path: meta for meta, _, path in (e.partition("\t") for e in entries if e)}


def _merge_gives_back(repo: str | Path, into: str, tip: str, expected: str) -> bool:
    """Whether merging ``tip`` into ``into`` is conflict-free and yields ``expected``'s tree."""
    # In-tree .gitattributes could pick a built-in driver (union) that hides the branch's side.
    merged = _lifecycle_run(repo, "-c", "core.attributesFile=/dev/null", f"--attr-source={_EMPTY_TREE}",
                            "merge-tree", "--write-tree", "--no-messages", into, tip)
    if merged.returncode == 1:
        return False
    if merged.returncode:
        raise OSError(f"git merge-tree failed ({merged.returncode}): {merged.stderr.strip()}")
    return merged.stdout.strip() == lifecycle_git(repo, "rev-parse", expected + "^{tree}").strip()


# Set by the closeout default (kanban_db_workspace.default_shipped_disposition). The reconciler
# reads it to tell that default from an owner's explicit trash disposition.
SHIPPED_DEFAULT_REASON = ("Default at card close: clean checkout, branch landed on main and origin/main; "
                          "trash checkout and retire branch (reconciler re-verifies every gate)")

# Retention policy (t_8c3d3275): "preserve", "keep" or "don't touch" in card prose is not a
# hold. Free-text matching held 6 of 13 recent cards on incidental phrases ("preserving all
# 13 assertions") and nothing ever expired. A hold is one structured line on a card naming
# the object, its owner and an expiry:
#     hold: <object> owner=<owner> [until=YYYY-MM-DD] [reason...]
# Without ``until`` it lapses DEFAULT_HOLD_SECONDS after the text was written (ORG's default
# 24h hold expiry); ``until`` holds through that local date, and an unreadable ``until``
# holds until the line is fixed. Renewing means writing a new line.
_HOLD = re.compile(
    r"^[ \t>*#\d.)-]*hold:\**[ \t]*(?P<object>\S+)[ \t]+owner=(?P<owner>[\w.@-]+)"
    r"(?:[ \t]+(?:until|expires?)=(?P<until>\S+))?(?![^\s])[^\n]*",
    re.IGNORECASE | re.MULTILINE)
DEFAULT_HOLD_SECONDS = 24 * 3600
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _prose(value) -> str:
    """Stored text as written: JSON payloads decode to their string leaves; typographic
    apostrophes read as ASCII."""
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        decoded = value
    leaves = []

    def walk(node):
        if isinstance(node, dict):
            for item in node.values():
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif node is not None:
            leaves.append(str(node))

    walk(decoded)
    return "\n".join(leaves).replace("\u2019", "'")


def _card_texts(task: dict, related: list[dict]) -> list[tuple[str, float | None]]:
    """Every stored card text a hold may live in, with when it was written."""
    created = task.get("created_at")
    texts = [(str(task.get("body") or ""), created),
             (str(task.get("result") or ""), task.get("completed_at") or created)]
    for row in related:
        when = row.get("created_at") or row.get("ended_at") or row.get("started_at") or created
        texts.extend((str(row.get(key) or ""), when) for key in ("body", "summary", "metadata"))
        if not str(row.get("kind", "")).startswith("checkout_"):
            texts.append((str(row.get("payload") or ""), when))
    return texts


def active_holds(task: dict, related: list[dict], *, now: float | None = None) -> list[str]:
    """Unexpired structured hold lines on a card (see ``_HOLD``); prose never counts."""
    now = time.time() if now is None else now
    held = set()
    for text, written in _card_texts(task, related):
        for match in _HOLD.finditer(_prose(text)):
            if match["until"]:
                try:
                    until = date.fromisoformat(match["until"].rstrip(".,;"))
                except ValueError:
                    until = date.max  # an unreadable expiry holds until someone fixes the line
                active = until >= datetime.fromtimestamp(now, tz=UTC).astimezone().date()
            else:
                active = written is None or now < float(written) + DEFAULT_HOLD_SECONDS
            if active:
                held.add(match.group(0).strip())
    return sorted(held)


def explicit_preservation(task: dict, related: list[dict]) -> bool:
    return bool(active_holds(task, related))


def lifecycle_common(repo: str | Path) -> Path:
    return Path(lifecycle_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()


def lifecycle_path(common: Path) -> Path:
    return common / "hermes-worktree-lifecycle.json"


def checkout_records(common: Path) -> dict[str, Checkout]:
    """Read without creating, migrating or suppressing malformed custody state."""
    path = lifecycle_path(common)
    if path.is_symlink():
        raise ValueError(f"Symlink lifecycle store: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if raw["version"] != 1:
        raise ValueError("Unsupported checkout store version")
    records = {key: Checkout.from_dict(value) for key, value in raw["checkouts"].items()}
    if any(key != record.path or record.common != str(common) for key, record in records.items()):
        raise ValueError("Checkout store identity mismatch")
    return records


@contextmanager
def lifecycle_lock(common: Path):
    """The existing registry's cooperative file-lock protocol, scoped to one repository."""
    from hermes_cli.auth import _file_lock
    with _file_lock(common / "hermes-worktree-lifecycle.lock", threading.local(), 5.0,
                    "Checkout lifecycle is busy"):
        yield


def save_checkout_records(common: Path, records: dict[str, Checkout]) -> None:
    atomic_json_write(lifecycle_path(common), {
        "version": 1, "checkouts": {key: asdict(records[key]) for key in sorted(records)},
    }, fsync_dir=True)


def filesystem_identity(path: Path) -> tuple[int, int]:
    stat = path.lstat()
    if path.is_symlink():
        raise ValueError(f"Symlink checkout identity: {path}")
    return stat.st_dev, stat.st_ino


def head_branch(path: str | Path) -> str:
    """The branch ref a checkout has checked out, or ``""`` when its HEAD is detached.

    Any other ``symbolic-ref`` failure (no repository, unreadable HEAD) still raises.
    """
    result = _lifecycle_run(path, "symbolic-ref", "-q", "HEAD")
    if result.returncode == 1:
        return ""
    if result.returncode:
        raise OSError(f"git symbolic-ref failed ({result.returncode}): {result.stderr.strip()}")
    return result.stdout.strip()


def observe_checkout(path: Path, owner: CheckoutOwner, *, allow_detached: bool = False) -> Checkout:
    """What custody would record for *path* now.

    A detached HEAD is refused unless *allow_detached*: adoption and respawn need the checkout
    on a branch. Disposition and reconciliation pass it to keep judging a recorded checkout
    whose HEAD was detached; the observation then has ``branch == ""``.
    """
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("Checkout must be an absolute non-symlink path")
    path = path.resolve(strict=True)
    common = lifecycle_common(path)
    admin = Path(lifecycle_git(path, "rev-parse", "--absolute-git-dir").strip()).resolve()
    if admin.parent != common / "worktrees":
        raise ValueError("Only registered linked checkouts can be adopted")
    branch = head_branch(path)
    if not branch and not allow_detached:
        raise OSError(f"Checkout {path} has a detached HEAD; it must be on a branch")
    tip = lifecycle_git(path, "rev-parse", "--verify", "HEAD^{commit}").strip()
    return Checkout(str(common), str(path), str(admin), branch, tip, owner,
                    f"{owner.db}#{owner.task_id}", filesystem_identity(path), filesystem_identity(admin),
                    filesystem_identity(common))


def protect_checkout_registration(record: Checkout) -> str:
    """A native Git lock also fences older external clients that do not read our ledger."""
    reason = "hermes lifecycle " + hashlib.sha256(record.feature.encode()).hexdigest()
    lock = Path(record.admin) / "locked"
    try:
        existing = lock.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        lifecycle_git(record.path, "worktree", "lock", "--reason", reason, record.path)
        return reason
    return reason if existing == reason else ""


def legacy_hold_fingerprint(task: dict, related: list[dict]) -> str:
    """Fingerprint a card's active hold lines; acknowledgment never edits the original evidence."""
    held = active_holds(task, related)
    return hashlib.sha256(json.dumps(held, ensure_ascii=True).encode()).hexdigest() if held else ""


def lifecycle_blocker(repo: str | Path, *, path: str | Path | None = None,
                      branch: str | None = None) -> str | None:
    """Old cleaners must never mutate lifecycle-owned checkout or source objects."""
    try:
        records = checkout_records(lifecycle_common(repo))
        key = str(Path(path).resolve()) if path is not None else None
        ref = branch if not branch or branch.startswith("refs/") else f"refs/heads/{branch}"
        for record in records.values():
            if (key == record.path or ref == record.branch
                    or (path is None and branch is None)):
                return f"lifecycle owner {record.owner.db}#{record.owner.task_id}: {record.reason}"
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return f"unknown lifecycle ownership: {exc}"
    return None


def lifecycle_held_branches(repo: str | Path, branches: list[str]) -> set[str]:
    """The *branches* lifecycle custody holds, from one ledger read; all of them when unknown.

    Batch deleters filter with this so one held branch does not refuse the whole batch.
    """
    try:
        held = {record.branch for record in checkout_records(lifecycle_common(repo)).values()}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return set(branches)
    return {b for b in branches if (b if b.startswith("refs/") else f"refs/heads/{b}") in held}


def legacy_mutation_blocker(repo: str | Path, args: list | tuple) -> str | None:
    """Guard legacy Git deletion/unlock routes, including broad registration pruning."""
    if len(args) >= 2 and args[0] == "worktree":
        if args[1] == "prune":
            return lifecycle_blocker(repo)
        if args[1] in {"remove", "unlock"}:
            paths = [arg for arg in args[2:] if not arg.startswith("-")]
            for path in paths:
                if why := lifecycle_blocker(repo, path=path):
                    return why
    if args and args[0] == "branch" and any(a in {"-D", "-d", "--delete"} for a in args):
        for branch in (a for a in args[1:] if not a.startswith("-")):
            if why := lifecycle_blocker(repo, branch=branch):
                return why
    return None


@contextmanager
def legacy_mutation_guard(repo: str | Path, args: list | tuple):
    destructive = (len(args) >= 2 and args[0] == "worktree" and args[1] in {"remove", "unlock", "prune"})
    destructive = destructive or (args and args[0] == "branch" and any(
        arg in {"-D", "-d", "--delete"} for arg in args))
    if not destructive:
        yield None
        return
    try:
        common = lifecycle_common(repo)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        yield f"unknown lifecycle repository: {exc}"
        return
    with lifecycle_lock(common):
        yield legacy_mutation_blocker(repo, args)
