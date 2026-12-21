"""A fresh reaction from an authorized human in a DM or group chat reaches the conversation as their turn.

``[Reacted 👍 to message 472]`` arrives as an ordinary external message from the reacting human, so
the gateway's normal sender admission and authorization run on it as on a typed message. It is never
a slash command, a native exec approval or a prompt answer. Upstream's ``gateway_platform_event``
``reaction`` envelope for plugin observers is unchanged; this is the conversational path beside it.
"""

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

from gateway import rich_sent_store
from gateway.platforms.event import MessageEvent
from gateway.platforms.helpers import authorization_ready
from plugins.platforms.telegram.telegram_live_gates import refresh_telegram_gates

logger = logging.getLogger(__name__)

# Telegram re-delivers queued updates after a reconnect; an old reaction is not a fresh answer.
_MAX_AGE_SECONDS = 120


def _labels(reactions):
    return {getattr(r, "emoji", None) or "a custom emoji" for r in reactions or ()
            if getattr(r, "type", None) in ("emoji", "custom_emoji")}


def _reactor_admitted(adapter, user, chat) -> bool:
    """The adapter's own intake gates for a typed message from *user* in *chat*. A DM needs a positive
    authorization (strangers never get a turn, not even the pairing pass-through) and no configured
    topic lanes (a reaction carries no topic to route to); a group must pass the allowed-chat and
    topic gates and the intake allowlist."""
    chat_id = str(chat.id)
    if chat.type == "private":
        refresh_telegram_gates(adapter)
        return (chat_id not in adapter._dm_topic_chat_ids
                and adapter._is_sender_authorized(str(user.id), "dm", chat_id) is True)
    allowed = adapter._telegram_allowed_chats()
    if (allowed and chat_id not in allowed) or adapter._topic_gates_pass(None, warn_non_numeric=False) is False:
        return False
    return adapter._is_user_authorized_from_message(SimpleNamespace(from_user=user, chat=chat))


def _group_triggered(adapter, chat_id: str, reacted_to) -> bool:
    """The group trigger rules a typed message meets, for a reaction: a free-response chat,
    ``require_mention`` off, or a reaction to this bot's own message (as a reply to the bot would
    be). A reaction names no bot, so with ``require_mention`` on, several Hermes bots in one group
    see it and only the one whose message it marks takes the turn. Unaddressed reactions are dropped,
    never observed as context."""
    return (chat_id in adapter._telegram_free_response_chats() or not adapter._telegram_require_mention()
            or reacted_to is not None)


async def handle_reaction(adapter, update) -> None:
    """Deliver *update*'s ``message_reaction`` as the reacting human's turn, or drop it."""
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
    if not added:  # a removal or unchanged state
        return
    if not (await authorization_ready(adapter) and _reactor_admitted(adapter, user, chat)):
        return
    chat_id = str(chat.id)
    event_id = f"reaction:{update.update_id}"
    target = str(reaction.message_id)
    # The update carries only the message id. The sent index holds the text of what the bot said, so
    # the turn reads like a reply to that message; a human's message or a voice note is not in it.
    reacted_to = await asyncio.to_thread(rich_sent_store.lookup, chat_id, target)
    if chat.type != "private" and not _group_triggered(adapter, chat_id, reacted_to):
        return
    if reacted_to is None:
        logger.info("[Telegram] reaction target %s has no indexed text; the turn carries only its id", target)
    source = adapter.build_source(
        chat_id=chat_id, chat_type="dm" if chat.type == "private" else "group", user_id=str(user.id),
        message_id=event_id, thread_id=None, is_bot=False)
    await adapter.handle_message(MessageEvent(
        text=f"[Reacted {' '.join(added)} to message {target}]",
        source=source, user_id=source.user_id, message_id=event_id,
        reply_to_message_id=target, reply_to_text=reacted_to, reply_to_is_own_message=reacted_to is not None,
        reply_anchor_override=target,
        platform_update_id=update.update_id, timestamp=reaction.date,
        internal=False, allow_gateway_control=False, prompt_response=None))
