"""Controller-only tool adapters over the existing Kanban operations."""
from contextlib import nullcontext
from dataclasses import asdict
from functools import partial

from tools.kanban_controller_schemas import SCHEMAS
from tools.registry import no_cache_check_fn, registry


def create_assignee(args):
    """Only non-worker controllers may record an unassigned request."""
    from tools import kanban_tools as kt
    assignee = args.get("assignee")
    kt._check(assignee is None or (isinstance(assignee, str) and assignee.strip()),
              "assignee must be a non-empty profile name or null")
    if assignee is None:
        kt._require_orchestrator_tool("kanban_create without assignee")
    return assignee


@no_cache_check_fn
def _available():
    from tools import kanban_tools as kt
    return kt._check_kanban_orchestrator_mode()


def _validate(name, args):
    from tools import kanban_tools as kt
    schema = SCHEMAS[name]["parameters"]
    for key in schema["required"]:
        kt._check(key in args, f"{key} is required")
    types = {"string": str, "integer": int, "boolean": bool, "object": dict, "null": type(None)}
    for key, value in args.items():
        prop = schema["properties"][key]
        kinds = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
        kt._check(type(value) in [types[k] for k in kinds], f"invalid type for {key}")
        if "enum" in prop:
            kt._check(value in prop["enum"], f"invalid {key}; choose {prop['enum']}")
        if isinstance(value, str) and key not in {"body", "result", "summary", "reason"}:
            kt._check(value.strip(), f"{key} must not be empty")
    if "limit" in args:
        kt._check(1 <= args["limit"] <= 200, "limit must be between 1 and 200")


def _dispatch(name, handler, args, **kw):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db as kb

    @kt._kanban_handler(name)
    def execute(args, **kw):
        kt._reject_delegated_child_mutation(name)
        kt._require_orchestrator_tool(name)
        _validate(name, args)
        board = kb._normalize_board_slug(args.get("board"))
        # Indirect connections (specifier, observers, workspace cleanup) must
        # resolve the same board without changing the process or current pointer.
        with kb.scoped_current_board(board) if board else nullcontext():
            with kt._board(board) as (db, conn):
                tid = args.get("task_id")
                if tid is not None:
                    kt._existing_task(db, conn, tid)
                return handler(db, conn, tid, args)
    return execute(args, **kw)


def _landed(kb, conn, tid, **extra):
    from tools import kanban_tools as kt
    run = kb.latest_run(conn, tid)
    return kt._ok(task=asdict(kb.get_task(conn, tid)),
                  run=asdict(run) if run else None, **extra)


def _edit(kb, conn, tid, args):
    from tools import kanban_tools as kt
    kt._check(args.get("result") is not None or not {"summary", "metadata"}.intersection(args),
              "summary and metadata require result")
    fields = {k: args[k] for k in ("title", "body", "priority", "result", "summary", "metadata")
              if k in args}
    for key in ("result", "summary"):
        if key in fields:
            fields[key] = kt._redact_opt(fields[key])
    if isinstance(fields.get("metadata"), dict):
        fields["metadata"] = kt._redact_metadata(fields["metadata"]) or fields["metadata"]
    kt._check(kb.edit_task(conn, tid, **fields, board=args.get("board")),
              "nothing edited; result backfill requires a done task")
    return _landed(kb, conn, tid)


def _assign(kb, conn, tid, args):
    from tools import kanban_tools as kt
    kt._check(kb.assign_task(conn, tid, args["profile"]), "task could not be assigned")
    return _landed(kb, conn, tid)


def _promote(kb, conn, tid, args):
    from tools import kanban_tools as kt
    ok, reason = kb.promote_task(conn, tid, actor=kt._persisted_identity(),
                                 reason=args.get("reason"), dry_run=args.get("dry_run", False))
    kt._check(ok, reason or "promotion refused")
    return _landed(kb, conn, tid, dry_run=args.get("dry_run", False))


def _archive(kb, conn, tid, args):
    from tools import kanban_tools as kt
    kt._check(kb.archive_task(conn, tid), "task could not be archived")
    return _landed(kb, conn, tid)


def _subscribe(kb, conn, tid, args):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db_notify as notify
    from gateway.session_context import get_session_env
    from hermes_cli.profiles import current_profile_name

    route = {k: args[k] for k in ("platform", "chat_id", "thread_id", "chat_type", "delivery_mode")
             if k in args}
    metadata = {k: args[k] for k in ("parent_chat_id", "guild_id", "scope_id") if k in args}
    notify.add_notify_sub(
        conn, task_id=tid, **route, delivery_metadata=metadata or None,
        notifier_profile=args.get("notifier_profile") or current_profile_name("default"),
        user_id=get_session_env("HERMES_SESSION_USER_ID", "") or None,
        user_id_alt=get_session_env("HERMES_SESSION_USER_ID_ALT", "") or None)
    sub = next(s for s in notify.list_notify_subs(conn, tid)
               if s["platform"] == args["platform"] and s["chat_id"] == args["chat_id"]
               and (s["thread_id"] or "") == (args.get("thread_id") or ""))
    return kt._ok(subscription=sub)


def _specify(kb, conn, tid, args):
    from tools import kanban_tools as kt
    from hermes_cli.kanban_specify import specify_task
    outcome = specify_task(tid, author=kt._persisted_identity())
    return _landed(kb, conn, tid, outcome=asdict(outcome), ok=outcome.ok)


def _diagnostics(kb, conn, tid, args):
    from tools import kanban_tools as kt
    from hermes_cli import kanban_diagnostics as kd
    config = kd.config_from_runtime_config(kt.load_config())
    limit = args.get("limit", 50)
    tasks = [kb.get_task(conn, tid)] if tid else kb.list_tasks(conn, limit=limit + 1)
    rows = []
    for task in tasks[:limit]:
        diags = kd.compute_task_diagnostics(
            task, kb.list_events(conn, task.id), kb.list_runs(conn, task.id), config=config,
            graph=kb.task_graph_context(conn, task.id))
        rows.append({"task_id": task.id, "diagnostics": [d.to_dict() for d in diags
                     if kd.severity_at_or_above(d.severity, args.get("severity"))]})
    return kt._ok(tasks=rows, truncated=len(tasks) > limit, limit=limit)


def _adopt_checkout(kb, conn, tid, args):
    """Bind an existing linked checkout to a worktree card: custody, path, branch."""
    from pathlib import Path
    from tools import kanban_tools as kt
    from hermes_cli import kanban_db_workspace as ws
    kt._check(kb.get_task(conn, tid).workspace_kind == "worktree",
              "only a worktree task can adopt a checkout")
    path = Path(args["path"]).expanduser()
    kt._check(path.is_absolute() and path.exists() and ws._is_linked_worktree_checkout(path),
              "path must be an existing linked git checkout (absolute)")
    branch = ws._git_current_branch(path)
    kt._check(branch, "checkout has no current branch; switch it to a branch first")
    record = ws.adopt_checkout(conn, tid, path)
    ws.set_workspace_path(conn, tid, record.path)
    ws.set_branch_name(conn, tid, branch)
    return _landed(kb, conn, tid, checkout=asdict(record))


_HANDLERS = {
    "kanban_edit": _edit, "kanban_assign": _assign, "kanban_promote": _promote,
    "kanban_archive": _archive, "kanban_notify_subscribe": _subscribe,
    "kanban_specify": _specify, "kanban_diagnostics": _diagnostics,
    "kanban_adopt_checkout": _adopt_checkout,
}
for _name, _handler in _HANDLERS.items():
    registry.register(name=_name, toolset="kanban", schema=SCHEMAS[_name],
                      handler=partial(_dispatch, _name, _handler), check_fn=_available, emoji="📋")
