"""Lock a skill from a live session, with the user's confirmation (fork).

``skill_manage`` op ``lock`` (``name``, optional ``profile``) asks the human at the session to
confirm, then records exactly what ``hermes -p <profile> curator lock <skill>`` records: ``locked:
true`` on the skill's directory name in that profile's ``skills/.usage.json``. Lock only: there is
no agent unlock, and the existing lock guards are untouched.

- Only where a person is at a prompt (``skill_lock_approval.attended_surface``): never in cron,
  ``-q``, Kanban workers, delegated children, api_server/webhook turns, a turn Hermes started by
  itself or the background review.
- The prompt is Approve once / Deny with human answerers only (in a chat: the turn's requester or a
  chat admin, never a bot). Yolo, ``approvals.mode: off`` and session/always grants do not skip it.
- Unknown profile or skill, and an unreadable lock record, refuse before asking. An already locked
  skill is reported as such without a prompt.
"""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, ContextManager, Optional

from agent.redact import redact_approval_display
from agent.runtime_scope import bind_profile_scope
from hermes_cli.profiles import (current_profile_name, get_profile_dir, list_profile_names,
                                 normalize_profile_name, profile_exists)
from hermes_constants import get_hermes_home, hermes_home_key
from tools import skill_usage
from tools.skill_lock_approval import ask_once, attended_surface

logger = logging.getLogger(__name__)

_PATTERN_KEY = "skill_lock_request"

_UNATTENDED = ("Locking a skill needs the user's confirmation at a live session, and nobody can answer "
               "here (cron, -q, a Kanban worker, a subagent or an API turn). Nothing was locked. Tell the "
               "user they can run `hermes -p {profile} curator lock {name}`.")
_DECLINED = ("The user declined to lock skill '{name}' on profile '{profile}'. Nothing changed; don't "
             "retry unless they ask again.")
_UNANSWERED = ("No answer to the lock prompt for skill '{name}' on profile '{profile}', so nothing was "
               "locked. They can ask again, or run `hermes -p {profile} curator lock {name}`.")


def _error(message: str) -> str:
    return json.dumps({"success": False, "error": message}, ensure_ascii=False)


def _target(profile: Optional[str]) -> tuple[str, Optional[Path], Optional[str]]:
    """``(profile name, home, error)``: *profile* resolved to an existing profile, or the profile
    this session runs for when it is empty. ``home`` is None for the current profile (no rebind)."""
    if profile is None or not str(profile).strip():
        return current_profile_name("default") or "default", None, None
    if not isinstance(profile, str) or not profile_exists(profile):
        return str(profile), None, (f"No profile named '{profile}'. Profiles: "
                                    f"{', '.join(list_profile_names())}. Nothing was locked.")
    canon = normalize_profile_name(profile)
    home = Path(get_profile_dir(canon))
    return canon, (None if hermes_home_key(home) == hermes_home_key(get_hermes_home()) else home), None


def _as_profile(home: Optional[Path]) -> ContextManager:
    """Run the body as profile *home* (its skills dirs and lock record), like ``hermes -p``."""
    return nullcontext() if home is None else bind_profile_scope(home, hydrate_secrets=False)


def _lookup(name: str, find_skill: Callable[[str], Optional[dict]]) -> tuple[Optional[str], bool, Optional[str]]:
    """``(lock key, already locked, error)`` for *name* in the bound profile. The key is the skill's
    directory name, the one ``hermes curator lock`` records and the guards resolve."""
    found = find_skill(name)
    if found is None:
        return None, False, None
    key = found["path"].name
    try:
        return key, skill_usage.is_locked(key), None
    except (OSError, ValueError) as e:  # damaged lock record: never read it as "unlocked"
        return key, False, str(e) or type(e).__name__


def _prompt(name: str, profile: str) -> tuple[str, str]:
    command = f"Lock skill '{name}' on profile '{profile}'"
    description = (f"skill lock: the agent can no longer change it; only you can unlock it "
                   f"(`hermes -p {profile} curator unlock {name}` or the Desktop switch)")
    return redact_approval_display(command), redact_approval_display(description)


def request_lock(name: str, profile: Optional[str], find_skill: Callable[[str], Optional[dict]]) -> str:
    """Lock skill *name* on *profile* (default: this session's profile) once the human confirms.
    *find_skill* is ``skill_manager_tool._find_skill``. Returns the tool result JSON."""
    if not isinstance(name, str) or not name.strip():
        return _error("lock needs the skill's 'name'.")
    name = name.strip()
    profile_name, home, err = _target(profile)
    if err:
        return _error(err)
    surface = attended_surface()
    if surface is None:
        return _error(_UNATTENDED.format(profile=profile_name, name=name))
    with _as_profile(home):
        key, already, damaged = _lookup(name, find_skill)
    if key is None:
        return _error(f"No skill named '{name}' on profile '{profile_name}'. Nothing was locked. "
                      f"`hermes -p {profile_name} skills list` shows the names.")
    if damaged:
        return _error(f"Profile '{profile_name}' has a damaged lock record (skills/.usage.json: {damaged}), "
                      "so nothing was locked. Tell the user; repairing or moving that file aside fixes it.")
    if already:
        return json.dumps({"success": True, "already_locked": True, "name": key, "profile": profile_name,
                           "message": f"Skill '{key}' is already locked on profile '{profile_name}'. "
                                      "Nothing changed."}, ensure_ascii=False)
    command, description = _prompt(key, profile_name)
    answer = ask_once(surface, command, description, pattern_key=_PATTERN_KEY,
                      request_id=f"{profile_name}:{key}", title="Lock skill?")
    if answer.outcome == "deny":
        return _error(_DECLINED.format(name=key, profile=profile_name))
    if answer.outcome != "approve":
        return _error(_UNANSWERED.format(name=key, profile=profile_name))
    with _as_profile(home):
        landed = skill_usage.set_locked(key, True) and skill_usage.is_locked(key)
    if not landed:
        return _error(f"The user approved locking '{key}' on profile '{profile_name}', but the lock record "
                      "(skills/.usage.json) could not be written. Nothing was locked.")
    logger.info("Skill %s locked on profile %s from a live session (surface=%s)", key, profile_name,
                surface.name)
    return json.dumps({"success": True, "locked": True, "name": key, "profile": profile_name,
                       "message": f"Locked skill '{key}' on profile '{profile_name}'. The agent can no "
                                  "longer change it, and it is pinned too; only the user can unlock it with "
                                  f"`hermes -p {profile_name} curator unlock {key}`."}, ensure_ascii=False)
