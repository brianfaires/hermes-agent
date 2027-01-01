"""``platform_agent_overrides``: the ``agent.*`` keys and compaction point an automated session type runs with.

A cron fire or a Kanban worker runs on its profile's ``agent`` section with its row's allowlisted
keys laid over it, so a profile can run chat fast while its automated sessions stay at normal speed
(the shipped rows). Interactive chat never reads a row. Every construction path overlays through
:func:`apply_session_type_overrides` and pins :func:`session_type_compaction_point`;
``hermes config check`` reports what it ignores (:func:`override_problems`).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from agent.fast_mode import NORMAL_TIER_WORDS, SERVICE_TIER_WORDS
from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_constants import parse_compaction_point, parse_reasoning_effort

SESSION_TYPES = frozenset({"cron", "kanban"})
# The one row key that is not an ``agent.<key>``: it replaces the profile's ``compression`` trigger.
_COMPACTION_POINT = "compression_threshold_tokens"
# Allowlisted key -> whether a value parses (the parsers every other surface uses for agent.<key>).
_VALID = {
    "service_tier": lambda value: str(value or "").strip().lower() in NORMAL_TIER_WORDS | SERVICE_TIER_WORDS.keys(),
    "reasoning_effort": lambda value: parse_reasoning_effort(value) is not None,
    _COMPACTION_POINT: lambda value: parse_compaction_point(value) is not None,
}


def session_type_row(config: Any, session_type: Any) -> dict[str, Any]:
    """The values *session_type* runs with: its shipped row, then each valid key of the
    user's row over it. Empty for any type but cron and Kanban."""
    if session_type not in SESSION_TYPES:
        return {}
    row = dict(DEFAULT_CONFIG["platform_agent_overrides"].get(session_type) or {})
    block = config.get("platform_agent_overrides") if isinstance(config, dict) else None
    user = block.get(session_type) if isinstance(block, dict) else None
    if isinstance(user, dict):
        row.update({key: value for key, value in user.items() if key in _VALID and _VALID[key](value)})
    return row


def apply_session_type_overrides(config: Any, session_type: Any, *, keep: Iterable[str] = ()) -> dict[str, Any]:
    """A copy of *config* whose ``agent`` section carries *session_type*'s row; *config* is never
    mutated. *keep* names keys the session picked itself (a launch or ``/reasoning`` choice), which
    the row must not replace. Resolution then runs unchanged on the result, so a per-model
    ``agent.reasoning_overrides`` entry still beats the row's ``reasoning_effort``."""
    base, keep = (config if isinstance(config, dict) else {}), set(keep)
    keep.add(_COMPACTION_POINT)
    row = {key: value for key, value in session_type_row(base, session_type).items() if key not in keep}
    if not row:
        return dict(base)
    agent = base.get("agent")
    return {**base, "agent": {**(agent if isinstance(agent, dict) else {}), **row}}


def session_type_compaction_point(config: Any, session_type: Any) -> int | None:
    """The prompt size (tokens) *session_type*'s sessions compact at; None = the profile's ``compression`` trigger."""
    return parse_compaction_point(session_type_row(config, session_type).get(_COMPACTION_POINT))


def is_override_key_path(parts: list[str]) -> bool:
    """True for a split ``platform_agent_overrides.<session type>.<key>`` path a row may set."""
    return len(parts) == 3 and parts[0] == "platform_agent_overrides" and parts[1] in SESSION_TYPES and parts[2] in _VALID


def override_problems(config: dict[str, Any]) -> list[str]:
    """One line per ``platform_agent_overrides`` entry the runtime ignores."""
    block = config.get("platform_agent_overrides")
    if block is None:
        return []
    if not isinstance(block, dict):
        return [f"platform_agent_overrides is a {type(block).__name__}, not a mapping of session types; it is ignored"]
    problems = []
    for session_type, row in block.items():
        path = f"platform_agent_overrides.{session_type}"
        if session_type not in SESSION_TYPES:
            problems.append(f"{path}: unsupported session type (supported: {', '.join(sorted(SESSION_TYPES))}); ignored")
            continue
        if not isinstance(row, dict):
            if row is not None:  # a bare ``cron:`` is an empty row
                problems.append(f"{path} is a {type(row).__name__}, not a mapping of agent keys; ignored")
            continue
        for key, value in row.items():
            if key not in _VALID:
                problems.append(f"{path}.{key}: not an allowed key (allowed: {', '.join(sorted(_VALID))}); ignored")
            elif not _VALID[key](value):
                problems.append(f"{path}.{key}: invalid value {value!r}; ignored")
    return problems
