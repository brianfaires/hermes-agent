"""Discord reactions, both ways.

Outbound: 👀 while a message is handled, then ✅ or ❌ by its outcome.

Inbound: an authorized human's reaction to one of this bot's messages reaches the conversation as their
turn, ``[Reacted 👍 to message 472]``, as on Telegram (``telegram_reactions``). It passes the gates of a
typed message and is never a slash command, a native exec approval or a prompt answer.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from gateway.platforms.event import MessageEvent, ProcessingOutcome

logger = logging.getLogger(__name__)


class DiscordReactionsMixin:
    name: str
    _client: Any
    _extra_or_env_flag: Any
    _resolve_channel: Any
    _record_discord_processing_start: Any
    _record_discord_processing_complete: Any
    _evaluate_slash_authorization: Any
    _build_slash_event: Any
    handle_message: Any

    async def _add_reaction(self, message: Any, emoji: str) -> bool:
        """Add an emoji reaction to a Discord message."""
        if not message or not hasattr(message, "add_reaction"):
            return False
        try:
            await message.add_reaction(emoji)
            return True
        except Exception as e:
            logger.debug("[%s] add_reaction failed (%s): %s", self.name, emoji, e)
            return False

    async def _remove_reaction(self, message: Any, emoji: str) -> bool:
        """Remove the bot's own emoji reaction from a Discord message."""
        if not message or not hasattr(message, "remove_reaction") or not self._client or not self._client.user:
            return False
        try:
            await message.remove_reaction(emoji, self._client.user)
            return True
        except Exception as e:
            logger.debug("[%s] remove_reaction failed (%s): %s", self.name, emoji, e)
            return False

    def _reactions_enabled(self) -> bool:
        """Reactions enabled via ``extra.reactions`` (YAML, per profile) or ``DISCORD_REACTIONS``."""
        return self._extra_or_env_flag("reactions", "DISCORD_REACTIONS", "true", truthy=False)

    async def _reaction_target(self, event: MessageEvent) -> Any:
        """The message to react to: the live one, or a partial message built from the event's ids when
        it has none (a queued message restored from the session queue), best effort."""
        message = event.raw_message
        if message is not None or not self._client:
            return message
        source = event.source
        # An auto-thread's starter message lives in the parent channel, not in the thread.
        channel_id = source.parent_chat_id if source.auto_thread_created else source.chat_id
        try:
            channel = await self._resolve_channel(channel_id)
            return channel.get_partial_message(int(event.message_id))
        except Exception:
            logger.debug("[%s] No reaction target for message %s", self.name, event.message_id, exc_info=True)
            return None

    async def on_processing_start(self, event: MessageEvent) -> None:
        """Add an in-progress reaction and record durable handling state."""
        acked = False
        if self._reactions_enabled():
            message = await self._reaction_target(event)
            if hasattr(message, "add_reaction"):
                acked = await self._add_reaction(message, "👀")
        await asyncio.to_thread(self._record_discord_processing_start, event, emoji_ack=acked)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        """Swap the in-progress reaction for final reaction and durable state."""
        await asyncio.to_thread(self._record_discord_processing_complete, event, outcome)
        if not self._reactions_enabled():
            return
        message = await self._reaction_target(event)
        if hasattr(message, "add_reaction"):
            await self._remove_reaction(message, "👀")
            if outcome == ProcessingOutcome.SUCCESS:
                await self._add_reaction(message, "✅")
            elif outcome == ProcessingOutcome.FAILURE:
                await self._add_reaction(message, "❌")

    async def on_raw_reaction_add(self, payload: Any) -> None:
        """Deliver a reaction to this bot's own message as the reacting human's turn, or drop it.

        Only the bot whose message is marked takes the turn, so a reaction counts as addressed wherever
        a reply to that message would. Discord sends no reaction time, so unlike Telegram there is no
        age limit: one missed in a short disconnect arrives when the connection resumes.
        """
        bot_id = self._client.user.id
        if payload.message_author_id != bot_id or payload.user_id == bot_id:
            return
        channel = await self._resolve_channel(payload.channel_id)
        # A server event carries the member; a DM names only the user's id.
        user = payload.member if payload.guild_id else (
            self._client.get_user(payload.user_id) or await self._client.fetch_user(payload.user_id))
        if user is None or user.bot:
            return
        # The slash gate and builder read only who and where: same checks, session and prompt inputs
        # as a message typed here.
        actor = SimpleNamespace(
            channel=channel, channel_id=payload.channel_id, user=user, guild=getattr(channel, "guild", None))
        if not self._evaluate_slash_authorization(actor)[0]:
            return
        target = str(payload.message_id)
        try:
            reacted_to = (await channel.fetch_message(payload.message_id)).content or None
        except Exception as e:  # health: allow BLE001 -- the turn still names the message by id
            logger.info("[%s] reaction target %s is unreadable (%s)", self.name, target, type(e).__name__)
            reacted_to = None
        emoji = payload.emoji.name if payload.emoji.is_unicode_emoji() else "a custom emoji"
        event = self._build_slash_event(actor, f"[Reacted {emoji} to message {target}]")
        event.raw_message = None  # not an interaction: nothing to defer or answer
        event.reply_to_message_id = event.reply_anchor_override = target
        event.reply_to_text, event.reply_to_is_own_message = reacted_to, True
        event.allow_gateway_control = False
        await self.handle_message(event)
