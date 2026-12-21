"""When the respawn guard's ``active_pr`` verdict no longer applies (fork).

``kanban_db_respawn_guard.check_respawn_guard`` holds a card whose recent comment links a PR, so no
second worker opens a duplicate. Two cases lift that beyond upstream's handoff events: the owner was
deliberately re-queued after the link, or every linked PR is already merged or closed.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import time
from typing import Optional

from hermes_cli.kanban_pr_acceptance import _assignee_profile_home, _gh_env

_PR_URL_RE = re.compile(r"https?://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", re.IGNORECASE)

# PR-state lookups, cached per PR: ``(fetched_at, "open"/"closed" or None)``.
_PR_STATE_TTL = 600
_pr_state_cache: dict[str, tuple[float, Optional[str]]] = {}

# Events that leave a deliberate re-queue's one continuation unspent.
_BENIGN_AFTER_REQUEUE = ("commented", "attached", "respawn_guarded", "heartbeat", "edited", "linked", "unlinked")


def owner_may_continue(
    conn: sqlite3.Connection, task_id: str, *, since: int, newest_pr: int, lookup: bool,
) -> bool:
    """Whether the card's owner may run again although a comment since ``since`` links a PR, the
    newest one at ``newest_pr``.

    A deliberate re-queue AFTER the newest PR comment (an unblock, including a CI result of any
    conclusion, or an automatic ``promoted``; not ``promoted_manual``) grants the owner ONE
    continuation on that PR until a non-benign event (claim, run outcome, block...) spends it.
    Crash/reclaim respawns stay guarded. 2026-11-28: a failed-CI continuation (t_c240272b) and a
    controller unblock (t_a93cb692) sat refused for 10 hours.

    "Active" means open: once every linked PR is merged or closed there is no PR to duplicate
    (2026-11-28, t_7ef30c0b sat guarded after its PR merged). ``lookup`` lets a cache miss run
    ``gh``; only the live dispatch path passes it, every other caller reads the cache and fails
    closed."""
    if _unspent_requeue_since(conn, task_id, newest_pr):
        return True
    comments = _guard._rows_since(conn, "task_comments", task_id, since, cols=", body", unreadable=newest_pr)
    prs = {(m[1], m[2]) for _, c in comments for m in _PR_URL_RE.finditer(_kb._lossy_text(c["body"]) or "")}
    assignee = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
    return _all_prs_closed(prs, assignee, lookup=lookup)


def _unspent_requeue_since(conn: sqlite3.Connection, task_id: str, since: int) -> bool:
    """An ``unblocked``/``promoted`` event after the newest PR comment (at ``since``) with only
    benign events after it. Event ids order exactly; timestamps are per-second, so within that
    second the comments' own ``commented`` events bound it: a CLI unblock whose reason links the
    PR writes that comment just before the unblock, usually in the same second."""
    bound = conn.execute(
        "SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'commented' AND created_at = ?",
        (task_id, since)).fetchone()[0]
    requeue = max((e["id"] for _, e in _guard._rows_since(
        conn, "task_events", task_id, since, "AND kind IN ('unblocked', 'promoted')", cols=", id",
        strict=bound is None) if bound is None or e["id"] > bound), default=None)
    if requeue is None:
        return False
    placeholders = ", ".join("?" * len(_BENIGN_AFTER_REQUEUE))
    return conn.execute(
        f"SELECT 1 FROM task_events WHERE task_id = ? AND id > ? AND kind NOT IN ({placeholders}) LIMIT 1",
        (task_id, requeue, *_BENIGN_AFTER_REQUEUE)).fetchone() is None


def _fetch_pr_state(repo: str, number: str, assignee: Optional[str]) -> Optional[str]:
    """``open``/``closed`` (a merged PR is ``closed``) via ``gh`` as the card's assignee
    profile (its own login, as PR acceptance uses), or None when it cannot be told."""
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{number}", "--hostname", "github.com", "--jq", ".state"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=True, env=_gh_env(_assignee_profile_home(assignee)),
        ).stdout.strip()
    except Exception:  # health: allow BLE001 -- gh missing, no login, network, unresolvable profile: keep the guard
        return None
    return out if out in ("open", "closed") else None


def _all_prs_closed(prs: set[tuple[str, str]], assignee: Optional[str], *, lookup: bool) -> bool:
    """True only when every ``(repo, number)`` is known merged or closed; unknown, failed or open
    keeps the guard. ``lookup`` allows a ``gh`` fetch on a cache miss or expiry."""
    now = time.time()
    for repo, number in prs:
        key = f"{repo.lower()}#{number}"
        hit = _pr_state_cache.get(key)
        if hit is None or now - hit[0] >= _PR_STATE_TTL:
            if not lookup:
                return False
            hit = (now, _fetch_pr_state(repo, number, assignee))
            _pr_state_cache[key] = hit
        if hit[1] != "closed":
            return False
    return bool(prs)


# Late-bound (import cycle: ``kanban_db`` reaches this module through the respawn guard).
from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_respawn_guard as _guard
