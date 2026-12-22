"""Anthropic progress updates (fork): the notes a model writes between tool calls reach the user.

Newer Claude families return those notes as ``thinking`` blocks. Under ``thinking.display="summarized"`` a
note is indistinguishable from reasoning; ``"updates"`` keeps reasoning empty and gives each note its
summary text. A turn that shows interim commentary asks for the latter, and the notes travel as
``progress_updates`` on the normalized message and in the row's display metadata.
"""

from __future__ import annotations

from typing import Any, Mapping, MutableMapping

from agent.message_metadata import _set_display_metadata_key
from agent.redact import redact_sensitive_text

# A missing family keeps the old behaviour (its notes read as reasoning).
PROGRESS_UPDATE_MODELS = (
    "claude-fable", "claude-mythos-5-1", "claude-mythos-5.1", "claude-mythos-5-2", "claude-mythos-5.2",
    "claude-opus-5-5", "claude-opus-5.5", "claude-sonnet-5-5", "claude-sonnet-5.5",
    "claude-opus-5-6", "claude-opus-5.6", "claude-sonnet-5-6", "claude-sonnet-5.6",
)
# Enables ``thinking.display: "updates"`` (without it the value 400s like an unknown one).
THINKING_UPDATES_BETA = "thinking-display-updates-2026-08-18"
PROGRESS_UPDATES = "progress_updates"  # normalized-message and display-metadata key


def wants_progress_updates(agent: Any) -> bool:
    """Whether this turn shows the notes as interim messages rather than reasoning: interim commentary is
    wired, ``display.show_commentary`` is on, and nothing streams reasoning (a viewer reading the
    reasoning pane keeps the summarized display, where the notes still appear). Never in a live voice
    call (``voice_call_turn``): each note would ding in the chat and be spoken over the wait."""
    return (getattr(agent, "interim_assistant_callback", None) is not None
            and not getattr(agent, "voice_call_turn", False)
            and getattr(agent, "reasoning_callback", None) is None
            and bool(getattr(agent, "show_commentary", True)))


def request_progress_updates(kwargs: dict[str, Any], *, model: str, base_url: str | None, is_oauth: bool,
                             drop_context_1m_beta: bool) -> None:
    """Turn a built Messages request's summarized thinking into updates (native Anthropic only)."""
    from agent import anthropic_adapter as adapter
    thinking = kwargs.get("thinking") or {}
    if (thinking.get("display") != "summarized" or adapter._is_third_party_anthropic_endpoint(base_url)
            or not adapter._model_matches(model, PROGRESS_UPDATE_MODELS)):
        return
    kwargs["thinking"] = {**thinking, "display": "updates"}
    # A per-request header replaces the client's anthropic-beta, so the client's full set rides along.
    header = (kwargs.get("extra_headers") or {}).get("anthropic-beta")
    betas = header.split(",") if header else (
        adapter._common_betas_for_base_url(base_url, drop_context_1m_beta=drop_context_1m_beta)
        + (adapter._OAUTH_ONLY_BETAS if is_oauth else []))
    kwargs["extra_headers"] = {**(kwargs.get("extra_headers") or {}),
                               **adapter._beta_header([*betas, THINKING_UPDATES_BETA])}


def request_agent_progress_updates(agent: Any, kwargs: dict[str, Any]) -> None:
    """Apply it for *agent*'s turn and record what the request asked for, which decides how the response reads."""
    if wants_progress_updates(agent):
        request_progress_updates(
            kwargs, model=agent.model, base_url=getattr(agent, "_anthropic_base_url", None),
            is_oauth=agent._is_anthropic_oauth,
            drop_context_1m_beta=bool(getattr(agent, "_oauth_1m_beta_disabled", False)))
    agent._wire_thinking_display = (kwargs.get("thinking") or {}).get("display")


def split_progress_updates(agent: Any, normalized: Any) -> Any:
    """Under ``display="updates"`` any thinking text is a note for the user: move it out of ``reasoning``.
    The signed blocks in ``reasoning_details`` stay as they are, for replay."""
    if getattr(agent, "_wire_thinking_display", None) != "updates":
        return normalized
    updates = [d["thinking"] for d in normalized.reasoning_details or ()
               if d.get("type") == "thinking" and d.get("thinking")]
    normalized.reasoning = None
    if updates:
        normalized.provider_data[PROGRESS_UPDATES] = updates
    return normalized


def stamp_progress_updates(message: MutableMapping[str, Any], updates: Any) -> None:
    """Record the non-empty strings in *updates*, secret-redacted (the storage boundary, as for content
    and reasoning), as *message*'s progress updates; no-op when there are none."""
    if not isinstance(updates, list):
        return
    if texts := [redact_sensitive_text(text) for text in updates if isinstance(text, str) and text.strip()]:
        _set_display_metadata_key(message, PROGRESS_UPDATES, texts)


def progress_update_texts(message: Any) -> list[str]:
    """The progress updates stamped on *message*, else ``[]``."""
    metadata = message.get("display_metadata") if isinstance(message, Mapping) else None
    texts = metadata.get(PROGRESS_UPDATES) if isinstance(metadata, Mapping) else None
    return [text for text in texts if isinstance(text, str)] if isinstance(texts, list) else []
