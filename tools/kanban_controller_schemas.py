"""Narrow controller APIs; lifecycle policy remains in the Kanban kernels."""
from tools.kanban_tools_schemas import _prop, _schema

_TASK = {"task_id": _prop("string", "Explicit task id; no worker default.")}
_ROUTE_FIELDS = ("thread_id", "chat_type", "parent_chat_id", "guild_id", "scope_id")

SCHEMAS = {
    "kanban_edit": _schema("kanban_edit",
        "Controller-only: edit title/body/priority or backfill a done task's result. "
        "Summary and metadata require result; returns persisted task and latest run.",
        {**_TASK, **{k: _prop("string", f"Replacement {k}.")
                    for k in ("title", "body", "result", "summary")},
         "priority": _prop("integer", "Replacement priority."),
         "metadata": _prop("object", "Completed-run handoff metadata; requires result.")},
        ["task_id"]),
    "kanban_assign": _schema("kanban_assign",
        "Controller-only: assign, reassign, or unassign one task. Refuses a claimed running "
        "task; never reclaims a worker.",
        {**_TASK, "profile": {"type": ["string", "null"],
                             "description": "Executing profile, or null to unassign."}},
        ["task_id", "profile"]),
    "kanban_promote": _schema("kanban_promote",
        "Controller-only: promote todo/blocked to ready; unfinished parents still prevent "
        "promotion. Actor comes from the calling profile. Dry-run only validates.",
        {**_TASK, "reason": _prop("string", "Reason recorded in the audit event."),
         "dry_run": _prop("boolean", "Validate without changing state (default false).")},
        ["task_id"]),
    "kanban_archive": _schema("kanban_archive",
        "Controller-only: archive one explicit task. Archiving a running task terminates "
        "its worker, closes its run, applies workspace cleanup, and releases dependent tasks. "
        "Cleanup preserves artifacts while children remain active. "
        "No purge or bulk sweep.", _TASK, ["task_id"]),
    "kanban_notify_subscribe": _schema("kanban_notify_subscribe",
        "Controller-only: subscribe one task to an explicit, approved native conversation "
        "route. Never guess chat/thread anchors. notifier_profile is the delivery routing "
        "owner, not an author override; existing ownership and cursor are preserved. "
        "Children inherit subscriptions. Returns the persisted row; sends no message.",
        {**_TASK, "platform": _prop("string", "Destination platform."),
         "chat_id": _prop("string", "Destination chat/channel/session id."),
         **{k: _prop("string", f"Approved destination {k}; omitted keeps existing value.")
            for k in _ROUTE_FIELDS},
         "notifier_profile": _prop("string", "Routing owner; defaults to calling profile."),
         "delivery_mode": {"type": "string", "enum": ["notify", "notify+wake", "wake"],
                           "description": "Omitted preserves existing mode."}},
        ["task_id", "platform", "chat_id"]),
    "kanban_specify": _schema("kanban_specify",
        "Controller-only: expand one triage task using the configured auxiliary specifier. "
        "Returns outcome and actual status (which may already be ready).",
        _TASK, ["task_id"]),
    "kanban_diagnostics": _schema("kanban_diagnostics",
        "Controller-only: read diagnostic suggestions for one task or a bounded board slice. "
        "Never executes suggested actions. Reports truncation when more tasks exist.",
        {**_TASK, "severity": {"type": "string", "enum": ["warning", "error", "critical"],
                              "description": "Minimum severity."},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200,
                   "description": "Board task cap, default 50, maximum 200."}}, []),
    "kanban_adopt_checkout": _schema("kanban_adopt_checkout",
        "Controller-only: bind an existing linked git checkout to a worktree task, so a "
        "worker that failed to start on it (path not a repo, branch ownership conflict) "
        "can run there. Records custody, then sets the task's workspace path and branch "
        "to the checkout's. Refuses a claimed running task or a checkout another task owns.",
        {**_TASK, "path": _prop("string", "Absolute path of the existing checkout.")},
        ["task_id", "path"]),
}

for _schema_value in SCHEMAS.values():
    _schema_value["parameters"]["additionalProperties"] = False
