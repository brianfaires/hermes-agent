"""Strict read-only, bounded current-done-card interval reporting."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from agent.redact import redact_sensitive_text
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.sqlite_safe_read import connect_tracked


@dataclass(frozen=True)
class CompletionQuery:
    path: Path
    board: str | None
    since: int
    until: int
    assignee: str | None
    tenant: str | None
    scope: str
    after: tuple[int, str] | None


def _epoch(value, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError(f"{name} must be a nonnegative SQLite-safe integer Unix timestamp")
    return value


def _decode_cursor(token, scope: str, since: int, until: int) -> tuple[int, str]:
    if not isinstance(token, str) or not 1 <= len(token) <= 2048:
        raise ValueError("cursor must be a nonempty opaque token of at most 2048 characters")
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        data = json.loads(raw)
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ValueError("malformed completion cursor") from exc
    if not isinstance(data, list) or len(data) != 4:
        raise ValueError("invalid completion cursor shape")
    version, bound_scope, completed_at, task_id = data
    if type(version) is not int or version != 1 or bound_scope != scope:
        raise ValueError("cursor version or scope mismatch (board, interval, assignee, tenant)")
    completed_at = _epoch(completed_at, "cursor completed_at")
    if not since <= completed_at < until:
        raise ValueError("cursor is outside the completion interval")
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 256:
        raise ValueError("invalid cursor task id")
    return completed_at, task_id


def parse_query(args: dict) -> CompletionQuery:
    since = _epoch(args.get("completed_since"), "completed_since")
    until = _epoch(args.get("completed_until"), "completed_until")
    if since >= until:
        raise ValueError("completed_since must be less than completed_until")
    if "status" in args and args["status"] != "done":
        raise ValueError("completion intervals require status=done or omitted status")
    for key in ("assignee", "tenant", "board"):
        if args.get(key) is not None and not isinstance(args[key], str):
            raise ValueError(f"{key} must be a string")
    path = kb.kanban_db_path(board=args.get("board")).resolve()
    assignee = kb._canonical_assignee(args.get("assignee"))
    tenant = args.get("tenant")
    scope = hashlib.sha256(json.dumps(
        [str(path), since, until, assignee, tenant], separators=(",", ":"),
    ).encode()).hexdigest()
    after = _decode_cursor(args["cursor"], scope, since, until) if args.get("cursor") is not None else None
    return CompletionQuery(path, args.get("board"), since, until, assignee, tenant, scope, after)


def connect_readonly(db_path: Path | None = None, *, board: str | None = None) -> sqlite3.Connection:
    """Open an existing initialized board without initialization or migrations."""
    path = db_path if db_path is not None else kb.kanban_db_path(board=board)
    kbc._refuse_dead_board_resurrection(path, board)
    conn = connect_tracked(
        path.resolve().as_uri() + "?mode=ro", tracking_path=path,
        connect_fn=sqlite3.connect, uri=True, isolation_level=None,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = kb._lossy_text
        conn.execute("PRAGMA query_only=ON")
        if not kbc._schema_is_present(conn):
            raise ValueError("Recent completions require an existing initialized Kanban board")
        return conn
    except BaseException:
        conn.close()
        raise


def list_completions(query: CompletionQuery, limit: int) -> dict:
    # Bound free text in SQL so neither stored bodies nor huge summary strings
    # enter the tool result. Redact before applying the display-length cap.
    sql = (
        "SELECT id, substr(title,1,4096) AS title, status, priority, completed_at, "
        "substr(assignee,1,4096) AS assignee, substr(tenant,1,4096) AS tenant "
        "FROM tasks WHERE status='done' AND completed_at>=? AND completed_at<?"
    )
    params = [query.since, query.until]
    for column, value in (("assignee", query.assignee), ("tenant", query.tenant)):
        if value is not None:
            sql += f" AND {column}=?"
            params.append(value)
    if query.after is not None:
        sql += " AND (completed_at, id) < (?, ?)"
        params.extend(query.after)
    sql += " ORDER BY completed_at DESC, id DESC LIMIT ?"
    params.append(limit + 1)
    with closing(connect_readonly(query.path, board=query.board)) as conn:
        rows = conn.execute(sql, params).fetchall()
    truncated = len(rows) > limit
    page = rows[:limit]
    cursor = None
    if truncated:
        last = page[-1]
        cursor = base64.urlsafe_b64encode(json.dumps(
            [1, query.scope, last["completed_at"], last["id"]], separators=(",", ":"),
        ).encode()).decode("ascii")
    tasks = []
    for row in page:
        task = dict(row)
        for name in ("title", "assignee", "tenant"):
            if task[name] is not None:
                task[name] = redact_sensitive_text(task[name], force=True)[:256]
        tasks.append(task)
    return {"tasks": tasks, "count": len(tasks), "limit": limit,
            "truncated": truncated, "next_cursor": cursor, "next_limit": None, "promoted": 0}
