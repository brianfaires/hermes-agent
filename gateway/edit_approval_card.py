"""A protected-file approval request as a picture of its diff, where the chat can show one (fork).

The request reaches every surface as text (``<write to PATH>`` and a text diff). An adapter that
defines ``send_edit_approval`` (Telegram) gets the locked-skill request's look instead: one message
with the picture, or the whole diff as a text file when it cannot be drawn, and the answer buttons,
then the page for a longer change. When that message cannot be sent the text request goes out.
"""

from __future__ import annotations

import logging
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.diff_media import write_media
from agent.redact_approval_display import reveal_hidden
from approval.file_changes import FileChange, not_fully_shown, shown
from approval.gate import restrict_gateway_approval_card_to_deny
from gateway.run_turn_runner_approval_settle import register_timeout_notice

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_S = 60
_FILES_MAX_CHARS = 400  # file names and paths each, so the caption stays inside Telegram's 1024


@dataclass(frozen=True)
class EditCard:
    """What the adapter sends. ``page`` is the HTML page of a longer change."""

    names: str
    paths: str
    warning: str  # what the picture leaves out, else empty
    media: bytes
    media_name: str
    as_document: bool
    page: bytes | None
    page_name: str


def _clip(parts: Sequence[str], separator: str) -> str:
    text = reveal_hidden(separator.join(dict.fromkeys(parts)))
    return text if len(text) <= _FILES_MAX_CHARS else text[:_FILES_MAX_CHARS - 1] + "…"


def draw(changes: Sequence[FileChange], request_id: str) -> EditCard:
    sections = shown(changes)
    names = _clip([Path(change.path).name for change in changes], ", ")
    with tempfile.TemporaryDirectory(prefix="edit-approval-") as tmp:
        media, as_document, page = write_media(
            sections, title=sections[0][0] if len(sections) == 1 else names, page_title=names,
            stem=f"edit-{request_id[:8]}", folder=Path(tmp))
        return EditCard(names=names, paths=_clip([change.path for change in changes], "\n"),
                        warning=not_fully_shown(changes),
                        media=media.read_bytes(), media_name=media.name, as_document=as_document,
                        page=page.read_bytes() if page else None, page_name=page.name if page else "")


def send_edit_card(turn: Any, adapter: Any, approval_data: dict, changes: Sequence[FileChange], command: str) -> bool:
    """Agent thread: show the request as a card with the diff. False when the chat has no such card or
    it was not sent, so the text request must go out."""
    from gateway.run import _approval_send_outcome  # health: allow PLC0415 -- it imports the turn runner
    if getattr(type(adapter), "send_edit_approval", None) is None:
        return False
    ctx, request_id = turn._ctx, str(approval_data.get("request_id") or "")
    session_key = ctx.session_key or ""
    try:
        card = draw(changes, request_id)
    except Exception:
        logger.warning("protected-file approval %s: no diff picture or file; asking in text", request_id, exc_info=True)
        return False
    # Approve is live before the buttons can be tapped: they come with the whole change.
    restrict_gateway_approval_card_to_deny(session_key, request_id, restricted=False)
    sending = turn._schedule(
        adapter.send_edit_approval(ctx._status_chat_id, card, session_key=session_key, request_id=request_id,
                                   metadata=ctx._status_thread_metadata),
        "Edit approval scheduling error")
    outcome = _approval_send_outcome(sending, timeout=_SEND_TIMEOUT_S)
    if outcome == "ambiguous":
        logger.warning("protected-file approval %s: the card may have been sent; not sending it again", request_id)
        return True
    if outcome != "sent":
        restrict_gateway_approval_card_to_deny(session_key, request_id)
        return False
    message_id = getattr(sending.result(timeout=0), "message_id", None)
    logger.info("Edit approval card delivered (message_id=%s, request_id=%s, session=%s, document=%s, page=%s)",
                message_id, request_id, session_key, card.as_document, card.page is not None)
    register_timeout_notice(
        turn, approval_data, command=command, card_message_id=None,
        close_card=lambda notice: adapter.close_edit_approval(ctx._status_chat_id, message_id, card, notice))
    return True
