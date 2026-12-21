"""Outbound repair of a plain-text ``@Alias`` into a real Discord user mention (``discord.mention_repair``).

A model sometimes types "@Sunny" where it meant the ``<@id>`` token. Discord delivers that as plain
text, so a bot that only wakes on a real mention never sees the message. Each configured rule turns
those plain tags into the token just before the adapter posts, but only in threads whose parent
channel and starter-message author the rule names. Everything else goes out byte-for-byte.

Rules (all must hold, else the text is unchanged):

- the text has no ``<@id>`` / ``<@!id>`` for the rule's user yet;
- ``(?<![\\w@/\\\\<])@alias(?![\\w-])`` (any case) matches outside fenced/inline code, ``>`` quote
  lines, everything after a ``>>>`` line, and escaped ``\\@alias``;
- the destination is a thread whose parent is in ``parent_channels`` and whose starter message was
  posted by one of ``thread_starters``. That origin is looked up once per thread and cached; a failed
  lookup leaves the text unchanged (fail closed) and is retried on the next send.

A bug in the repair itself sends the original text (fail open). Log lines carry ids, counts and
lengths, never the message body. The live adapter repairs a whole reply before chunking; the REST
sender (``send_message``, cron, ``hermes send``) receives text already split by
``gateway/outbound`` and repairs each chunk, refusing a repair that would overflow it.

``DiscordAdapter.send()`` reads ``discord.mention_repair`` live from the owning profile's config
(``_live_extra``); the REST sender reads it from the platform config it was given.
"""
from __future__ import annotations

import json
import logging
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from plugins.platforms.discord.standalone_rest import read_bytes_limited

logger = logging.getLogger(__name__)

# Discord channel types for threads: announcement, public, private.
_THREAD_TYPES = frozenset({10, 11, 12})
_BODY_LIMIT_BYTES = 256 * 1024  # a channel or message object is a few KB
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_INLINE_CODE = re.compile(r"``.+?``|`[^`]+`", re.DOTALL)
_ORIGIN_CACHE_MAX = 512


@dataclass(frozen=True)
class MentionRepairRule:
    alias: str
    user_id: str
    parent_channels: frozenset[str]
    thread_starters: frozenset[str]
    pattern: re.Pattern = field(compare=False, repr=False)


@dataclass(frozen=True)
class ThreadOrigin:
    """Where a destination sits: ``parent_id`` None = not a thread; ``starter_author_id`` None =
    no starter message (a thread not opened from a message, or the starter was deleted)."""
    parent_id: Optional[str]
    starter_author_id: Optional[str]


# destination id -> its origin, or None when the lookup failed (not cached; retried next send)
ThreadOriginLookup = Callable[[str], Awaitable[Optional[ThreadOrigin]]]

_origin_cache: OrderedDict[str, ThreadOrigin] = OrderedDict()
_reported_invalid: set[str] = set()


def _id_set(raw: Any) -> frozenset[str]:
    items = raw if isinstance(raw, (list, tuple, set, frozenset)) else [raw]
    return frozenset(str(item).strip() for item in items if str(item).strip().isdigit())


def _parse_rule(raw: Any) -> Optional[MentionRepairRule]:
    if not isinstance(raw, dict):
        return None
    alias = str(raw.get("alias") or "").strip().lstrip("@")
    user_id = str(raw.get("user_id") or "").strip()
    parents, starters = _id_set(raw.get("parent_channels")), _id_set(raw.get("thread_starters"))
    if not alias or not user_id.isdigit() or not parents or not starters:
        return None
    pattern = re.compile(rf"(?<![\w@/\\<])@{re.escape(alias)}(?![\w-])", re.IGNORECASE)
    return MentionRepairRule(alias, user_id, parents, starters, pattern)


def parse_rules(raw: Any) -> tuple[MentionRepairRule, ...]:
    """``discord.mention_repair`` (a list of rule mappings) as rules. An incomplete rule is dropped
    with one WARNING per distinct entry; a missing key means no rules (the feature is off)."""
    if not raw:
        return ()
    entries = raw if isinstance(raw, list) else [raw]
    rules = []
    for entry in entries:
        rule = _parse_rule(entry)
        if rule is not None:
            rules.append(rule)
        elif repr(entry) not in _reported_invalid:
            _reported_invalid.add(repr(entry))
            logger.warning("discord.mention_repair: ignoring a rule without alias, numeric user_id, "
                           "parent_channels and thread_starters")
    return tuple(rules)


def _blank(match: re.Match) -> str:
    return re.sub(r"[^\n]", " ", match.group())


def masked_spans(text: str) -> list[tuple[int, int]]:
    """``[start, end)`` spans where a plain tag is left alone: code, quotes."""
    spans = [m.span() for m in _FENCE.finditer(text)]
    unfenced = _FENCE.sub(_blank, text)  # same length and line structure, fences blanked
    spans += [m.span() for m in _INLINE_CODE.finditer(unfenced)]
    pos = 0
    for line in unfenced.splitlines(keepends=True):
        stripped = line.lstrip(" \t")
        if stripped.startswith(">>>"):  # Discord quotes the rest of the message
            spans.append((pos, len(text)))
            break
        if stripped.startswith(">"):
            spans.append((pos, pos + len(line)))
        pos += len(line)
    return spans


def rewrite(text: str, rule: MentionRepairRule) -> tuple[str, int]:
    """``(text, count)`` with every unmasked plain tag replaced by the rule's token; count 0 (text
    unchanged) when the token is already present or nothing qualifies."""
    if f"<@{rule.user_id}>" in text or f"<@!{rule.user_id}>" in text:
        return text, 0
    matches = list(rule.pattern.finditer(text))
    if not matches:
        return text, 0
    spans = masked_spans(text)
    keep = [m for m in matches if not any(start <= m.start() < end for start, end in spans)]
    if not keep:
        return text, 0
    out, last = [], 0
    for m in keep:
        out += [text[last:m.start()], f"<@{rule.user_id}>"]
        last = m.end()
    out.append(text[last:])
    return "".join(out), len(keep)


async def _origin(destination_id: str, lookup: ThreadOriginLookup) -> Optional[ThreadOrigin]:
    cached = _origin_cache.get(destination_id)
    if cached is not None:
        return cached
    origin = await lookup(destination_id)
    if origin is not None:
        _origin_cache[destination_id] = origin
        while len(_origin_cache) > _ORIGIN_CACHE_MAX:
            _origin_cache.popitem(last=False)
    return origin


def _skip_reason(rule: MentionRepairRule, origin: Optional[ThreadOrigin]) -> Optional[str]:
    if origin is None:
        return "thread origin lookup failed"
    if origin.parent_id is None:
        return "destination is not a thread"
    if origin.parent_id not in rule.parent_channels:
        return "thread parent is not a configured channel"
    if origin.starter_author_id not in rule.thread_starters:
        return "thread starter is not a configured author"
    return None


async def _repair(text: str, rules: tuple[MentionRepairRule, ...], destination_id: str,
                  lookup: ThreadOriginLookup, label: str, max_len: Optional[int]) -> str:
    for rule in rules:
        repaired, count = rewrite(text, rule)
        if not count:
            continue
        reason = _skip_reason(rule, await _origin(destination_id, lookup))
        if reason is None and max_len and len(repaired) > max_len:
            reason = f"repaired text would exceed {max_len} chars"
        if reason is not None:
            logger.info("[%s] mention_repair: left %d plain @%s tag(s) in %s unchanged: %s",
                        label, count, rule.alias, destination_id, reason)
            continue
        logger.info("[%s] mention_repair: rewrote %d plain @%s tag(s) to user %s in thread %s (len=%d)",
                    label, count, rule.alias, rule.user_id, destination_id, len(repaired))
        text = repaired
    return text


async def repair_mentions(text: str, read_rules: Callable[[], Any], destination_id: Any, lookup: ThreadOriginLookup,
                          *, label: str = "Discord", max_len: Optional[int] = None) -> str:
    """``text`` with configured plain tags repaired for ``destination_id`` (see the module doc).
    ``read_rules`` returns the raw ``mention_repair`` config; it runs inside the fail-open guard, so
    a config reload that raises sends the text unchanged. ``max_len`` refuses a repair that would
    push an already-split chunk past Discord's limit."""
    if not text or not destination_id:
        return text
    try:
        rules = parse_rules(read_rules())
        return await _repair(text, rules, str(destination_id), lookup, label, max_len) if rules else text
    except Exception:
        logger.warning("[%s] mention_repair failed; sending the text unchanged", label, exc_info=True)
        return text


def channel_origin_lookup(channel: Any, client: Any) -> ThreadOriginLookup:
    """Origin of a live discord.py channel: a Thread carries ``parent_id``; its starter message is the
    message in the parent channel with the thread's id (a thread opened from a message)."""
    async def lookup(destination_id: str) -> Optional[ThreadOrigin]:
        parent_id = getattr(channel, "parent_id", None)
        if not parent_id:
            return ThreadOrigin(None, None)
        starter = getattr(channel, "starter_message", None)
        if starter is None:
            try:
                parent = getattr(channel, "parent", None) or await client.fetch_channel(int(parent_id))
                starter = await parent.fetch_message(int(destination_id))
            except Exception as exc:
                if getattr(exc, "status", None) == 404:
                    return ThreadOrigin(str(parent_id), None)
                logger.info("mention_repair: starter fetch for thread %s failed", destination_id, exc_info=True)
                return None
        return ThreadOrigin(str(parent_id), str(starter.author.id))
    return lookup


def rest_origin_lookup(aiohttp: Any, headers: dict, session_kwargs: dict, request_kwargs: dict,
                       api_url: Callable[[str], str]) -> ThreadOriginLookup:
    """Origin over Discord REST for the out-of-process sender: ``GET /channels/{id}`` for the
    parent, then ``GET /channels/{parent}/messages/{id}`` for the starter's author."""
    async def get(session: Any, path: str) -> tuple[int, dict]:
        async with session.get(api_url(path), headers=headers, **request_kwargs) as resp:
            if resp.status != 200:
                return resp.status, {}
            body, truncated = await read_bytes_limited(resp, _BODY_LIMIT_BYTES)
            if body is None:  # no streaming body (a proxy or test double): the native reader
                return 200, await resp.json(content_type=None)
            data = None if truncated else json.loads(body or b"{}")
            return (200, data) if isinstance(data, dict) else (-1, {})

    async def lookup(destination_id: str) -> Optional[ThreadOrigin]:
        try:
            return await _lookup(destination_id)
        except (aiohttp.ClientError, TimeoutError, ValueError):
            logger.info("mention_repair: thread origin lookup for %s failed", destination_id, exc_info=True)
            return None

    async def _lookup(destination_id: str) -> Optional[ThreadOrigin]:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), **session_kwargs) as session:
            status, channel = await get(session, f"channels/{destination_id}")
            if status != 200:
                logger.info("mention_repair: channel lookup for %s answered HTTP %s", destination_id, status)
                return None
            if channel.get("type") not in _THREAD_TYPES or not channel.get("parent_id"):
                return ThreadOrigin(None, None)
            parent_id = str(channel["parent_id"])
            status, starter = await get(session, f"channels/{parent_id}/messages/{destination_id}")
            if status == 404:
                return ThreadOrigin(parent_id, None)
            if status != 200:
                logger.info("mention_repair: starter lookup for thread %s answered HTTP %s", destination_id, status)
                return None
            author_id = (starter.get("author") or {}).get("id")
            return ThreadOrigin(parent_id, str(author_id) if author_id else None)
    return lookup
