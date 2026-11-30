"""A fresh reaction from an authorized human in a DM or group chat reaches the conversation as their turn."""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

from gateway import rich_sent_store
from gateway.platforms.event import MessageEvent
from plugins.platforms.telegram.telegram_live_gates import refresh_telegram_gates

logger = logging.getLogger(__name__)

# Telegram re-delivers queued updates after a reconnect; an old reaction is not a fresh answer.
_MAX_AGE_SECONDS = 120


def _labels(reactions):
    return {getattr(r, "emoji", None) or "a custom emoji" for r in reactions or ()
            if getattr(r, "type", None) in ("emoji", "custom_emoji")}


async def handle_reaction(adapter, update):
    reaction = getattr(update, "message_reaction", None)
    user = getattr(reaction, "user", None)
    chat = getattr(reaction, "chat", None)
    # DMs and plain groups. Anonymous admins/channels react as actor_chat; forum reactions carry
    # no topic to route to.
    if (user is None or chat is None or chat.type not in ("private", "group", "supergroup") or chat.is_forum
            or user.is_bot or reaction.actor_chat is not None):
        return
    if (datetime.now(UTC) - reaction.date).total_seconds() > _MAX_AGE_SECONDS:
        return
    added = sorted(_labels(reaction.new_reaction) - _labels(reaction.old_reaction))
    if not added:  # a removal or an unchanged state
        return
    chat_id = str(chat.id)
    dm = chat.type == "private"
    if dm:
        # A reaction carries no topic, so a DM with configured topic lanes has nowhere to route it;
        # in a native private-chat topic it lands in the root DM session. Strangers never get a
        # turn: only a positive authorization counts (not the pairing pass-through).
        refresh_telegram_gates(adapter)
        if (chat_id in adapter._dm_topic_chat_ids
                or adapter._is_sender_authorized(str(user.id), "dm", chat_id) is not True):
            return
    else:
        allowed = adapter._telegram_allowed_chats()
        if (allowed and chat_id not in allowed) or adapter._topic_gates_pass(None, warn_non_numeric=False) is False:
            return
        if not adapter._is_user_authorized_from_message(SimpleNamespace(from_user=user, chat=chat)):
            return
    event_id = f"reaction:{update.update_id}"
    target = str(reaction.message_id)
    # The update carries only the message id; the sent index holds the text of what the bot said,
    # so the turn reads like a reply to that message rather than a bare id.
    try:  # an index failure must never cost the reaction its turn
        reacted_to = await asyncio.to_thread(rich_sent_store.lookup, chat_id, target)
    except Exception:
        logger.debug("[Telegram] sent-index lookup failed for reaction target %s", target, exc_info=True)
        reacted_to = None
    if reacted_to is None:
        logger.info("[Telegram] reaction target %s has no indexed text; the turn carries only its id", target)
    source = adapter.build_source(
        chat_id=chat_id, chat_type="dm" if dm else "group", user_id=str(user.id),
        message_id=event_id, thread_id=None, is_bot=False)
    await adapter.handle_message(MessageEvent(
        text=f"[Reacted {' '.join(added)} to message {target}]",
        source=source, user_id=source.user_id, message_id=event_id,
        reply_to_message_id=target, reply_to_text=reacted_to, reply_to_is_own_message=reacted_to is not None,
        reply_anchor_override=target,
        platform_update_id=update.update_id, timestamp=reaction.date,
        internal=False, allow_gateway_control=False, prompt_response=None))
