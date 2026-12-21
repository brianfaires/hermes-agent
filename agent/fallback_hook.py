"""The ``fallback_activated`` plugin/shell hook (fork): an operator is alerted out of band when a fallback
provider/model takes effect.

Fired by every real switch: the turn-time walk (``chat_completion_helpers.try_activate_fallback``), the
init-time chain walk, and the auth-resolution walkers that pick a fallback before an agent exists. The
payload is route identifiers and a reason label only.
"""

from __future__ import annotations

import logging

from hermes_constants import get_hermes_home, profile_name_for_home

logger = logging.getLogger("agent.fallback_notice")


def _reason_label(reason) -> str:
    """The FailoverReason value (or a caller's stage label): never stringify an arbitrary object,
    which could carry provider error text."""
    for value in (getattr(reason, "value", None), getattr(reason, "name", None), reason):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def emit_fallback_activated(*, old_provider="", old_model="", new_provider="", new_model="", stage: str,
                            reason=None, session_id="", platform="", api_mode="") -> None:
    """Fire ``fallback_activated`` for a switch that took effect; observer-only and fail-open.

    The payload names routes, never errors, keys, base URLs or request bodies: shell hooks receive
    it verbatim. ``fallback_provider``/``fallback_model`` duplicate ``provider``/``model`` for
    consumers written against either name."""
    def clean(value) -> str:
        return str(value or "").strip()
    try:
        from hermes_cli.lifecycle import has_hook, invoke_hook
        if not has_hook("fallback_activated"):
            return
        invoke_hook(
            "fallback_activated",
            session_id=clean(session_id), old_provider=clean(old_provider), old_model=clean(old_model),
            provider=clean(new_provider), model=clean(new_model),
            fallback_provider=clean(new_provider), fallback_model=clean(new_model),
            stage=clean(stage), reason=_reason_label(reason), platform=clean(platform),
            api_mode=clean(api_mode), profile_name=clean(profile_name_for_home(get_hermes_home())) or "default",
        )
    except Exception:  # health: allow BLE001 -- an observer failure must never fail the switch itself
        logger.debug("fallback_activated hook emission failed", exc_info=True)


def emit_init_fallback_activated(agent) -> None:
    """Fire it for the rung the init-time walk picked (``agent._init_fallback_event``). Called once
    construction succeeded, so a fully refused chain emits nothing and the event carries the session id."""
    previous = vars(agent).pop("_init_fallback_event", None)
    if previous is None:
        return
    emit_fallback_activated(old_provider=previous[0], old_model=previous[1], new_provider=agent.provider,
                            new_model=agent.model, stage="agent_init", reason="provider_resolution",
                            session_id=agent.session_id, platform=getattr(agent, "platform", ""),
                            api_mode=agent.api_mode)
