"""A protected-file approval request as one Telegram message: the diff picture with its buttons (fork).

``gateway.edit_approval_card`` draws the change and hands it over as a card. It goes out as a photo, or
as a document when it is too tall for one or is the text diff, with the caption naming the file and
the same ``ea:`` buttons as every other approval request. A longer change's page follows as its own
document (Telegram puts no buttons on a message with two files).
"""

from __future__ import annotations

import html
import logging
from typing import Any, Optional

from gateway.platforms.base import SendResult
from plugins.platforms.telegram.telegram_send_errors import may_have_delivered

logger = logging.getLogger(__name__)


def _caption(card: Any, ending: str) -> str:
    if card.warning:
        ending = f"\n\n⚠️ <b>Not fully shown:</b> {html.escape(card.warning, quote=False)}.{ending}"
    return (f"📝 <b>Protected file edit</b> · {html.escape(card.names, quote=False)}\n"
            f"<code>{html.escape(card.paths, quote=False)}</code>{ending}")


async def send_edit_approval(adapter: Any, chat_id: str, card: Any, *, session_key: str, request_id: str,
                             metadata: Optional[dict[str, Any]] = None) -> SendResult:
    """Send *card* with Approve once / Deny. A send whose answer was lost is reported ambiguous."""
    from plugins.platforms.telegram.adapter import _redact_telegram_error_text
    if not adapter._bot:
        return SendResult(success=False, error="Not connected")
    metadata = {**(metadata or {}), "is_approval_prompt": True}
    actions = adapter._exec_approval_actions(allow_permanent=False, allow_session=False, smart_denied=False)
    approval_id, keyboard = adapter._approval_keyboard(actions)
    # Before the send: buttons on a card whose receipt is lost must still answer.
    adapter._approval_state[approval_id] = session_key
    adapter._approval_request_ids[approval_id] = request_id
    caption = _caption(card, f"\n\nApprove writes exactly this change, once.{adapter._ea_deadline_line()}")
    send, media = (adapter._bot.send_document, {"document": card.media, "filename": card.media_name}) \
        if card.as_document else (adapter._bot.send_photo, {"photo": card.media})
    try:
        message = await adapter._send_media(send, chat_id, None, metadata, "edit approval", caption=caption,
                                            parse_mode="HTML", reply_markup=keyboard, **media)
    except Exception as exc:  # health: allow BLE001 -- upload boundary: logged redacted, a traceback can carry the bot token's URL
        error = _redact_telegram_error_text(exc)
        logger.warning("[%s] edit approval card was not confirmed: %s", adapter.name, error)
        if may_have_delivered(exc):
            return SendResult(success=False, error=error, raw_response={"ambiguous": True})
        adapter._approval_state.pop(approval_id, None)
        adapter._approval_request_ids.pop(approval_id, None)
        return SendResult(success=False, error=error)
    adapter._dm_prompt_index.remember(keyboard, message)
    if card.page is not None:  # best effort: the request stands alone
        try:
            await adapter._send_media(adapter._bot.send_document, chat_id, None, metadata, "edit approval page",
                                      document=card.page, filename=card.page_name)
        except Exception as exc:  # health: allow BLE001 -- upload boundary: logged redacted, a traceback can carry the bot token's URL
            logger.warning("[%s] the page of an edit approval was not sent: %s", adapter.name,
                           _redact_telegram_error_text(exc))
    return SendResult(success=True, message_id=str(message.message_id))


async def close_edit_approval(adapter: Any, chat_id: str, message_id: str, card: Any, notice: str) -> bool:
    """Replace the card's question with *notice* and drop its buttons; the picture stays."""
    from plugins.platforms.telegram.adapter import _redact_telegram_error_text, normalize_telegram_chat_id
    try:
        await adapter._bot.edit_message_caption(
            chat_id=normalize_telegram_chat_id(chat_id), message_id=int(message_id), parse_mode="HTML",
            caption=_caption(card, f"\n\n{html.escape(notice, quote=False)}"), reply_markup=None)
    except Exception as exc:  # health: allow BLE001 -- upload boundary: logged redacted, a traceback can carry the bot token's URL
        logger.warning("[%s] an edit approval card was not closed: %s", adapter.name, _redact_telegram_error_text(exc))
        return False
    return True
