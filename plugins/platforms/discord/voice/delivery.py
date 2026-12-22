"""What the person in a Discord call actually heard: a per-call ledger of voice delivery outcomes.

Spoken output in a mixed call (progress lines, acknowledgements, the reply) can be heard in full,
cut off (``/stop``, a reply taking over, the turn interrupted), dropped before it started, or never
voiced at all (text only). The chat shows the same text either way, so without this the model
cannot tell what reached the person's ears. The adapter records each outcome here as it settles;
the next model call bound to that call reads the pending outcomes once, as a labeled notice kept
apart from the conversation text:

- mid-turn, appended to the newest tool result before the next request (the same cache-safe slot
  as the iteration-budget notice);
- otherwise at the start of the next turn, on that turn's user-message sidecar notes (never the
  chat display).

Bounded (``MAX_PENDING`` newest entries per call, text clipped), deduped, scoped to the call's bound
text channel and the person the item answered (``speaker``: in a channel with per-user sessions two
people in one call never read each other's entries), and cleared when the call ends. No model call.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from plugins.platforms.discord.voice import call_trace

SPOKEN, CUT, DROPPED, TEXT_ONLY = "spoken", "cut", "dropped", "text_only"
STATUSES = frozenset({SPOKEN, CUT, DROPPED, TEXT_ONLY})
PROGRESS, ACK, REPLY = "progress line", "acknowledgement", "reply"

# Pending entries kept per call; older ones fall off first.
MAX_PENDING = 8
MAX_TEXT_CHARS = 240
# A cut item with less audible speech than this was not heard at all: reported as dropped.
AUDIBLE_SECONDS = 0.1

NOTICE_HEADER = (
    "[VOICE DELIVERY — what the person in the voice call actually heard since your last "
    "request. Chat text is not proof it was heard: only items marked HEARD reached them. "
    "Relay anything unheard that still matters (briefly, in a later line or your reply); do not "
    "repeat what was heard.]"
)


# The person a reply being played answers: set around reply playback by the caller that knows the
# turn's source (``DiscordAdapter.voice_reply_speaker``), read by the adapter's play paths.
_REPLY_SPEAKER: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("voice_reply_speaker", default=None)


@contextlib.contextmanager
def reply_speaker(user_id) -> Iterator[None]:
    token = _REPLY_SPEAKER.set(None if user_id is None else str(user_id))
    try:
        yield
    finally:
        _REPLY_SPEAKER.reset(token)


def current_reply_speaker() -> Optional[str]:
    return _REPLY_SPEAKER.get()


@dataclass(frozen=True)
class Delivery:
    chat_id: str
    speaker: Optional[str]
    kind: str
    status: str
    text: str = ""
    heard_seconds: Optional[float] = None
    total_seconds: Optional[float] = None
    reason: str = ""

    def render(self) -> str:
        what = self.kind
        if self.kind == REPLY and not self.text:
            what = "your previous spoken reply"
        quoted = f': "{self.text}"' if self.text else ""
        why = f" ({self.reason})" if self.reason else ""
        if self.status == SPOKEN:
            return f"- HEARD in full — {what}{quoted}"
        if self.status == CUT:
            got = ""
            if self.heard_seconds is not None and self.total_seconds:
                got = f" after about {self.heard_seconds:.0f}s of {self.total_seconds:.0f}s"
            return f"- CUT OFF{got}{why}; the rest was not heard — {what}{quoted}"
        if self.status == DROPPED:
            return f"- NOT HEARD, dropped before it was spoken{why} — {what}{quoted}"
        return f"- NOT HEARD, text only{why} — {what}{quoted}"


def _clip(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= MAX_TEXT_CHARS else text[:MAX_TEXT_CHARS - 1].rstrip() + "…"


class VoiceDeliveryLedger:
    """Per-adapter ledger keyed by guild. Written on the gateway loop, read from the agent thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[int, list[Delivery]] = {}

    def record(self, guild_id: int, chat_id, kind: str, status: str, text: str = "", *,
               speaker=None, heard_seconds: Optional[float] = None, total_seconds: Optional[float] = None,
               reason: str = "") -> None:
        if status not in STATUSES or chat_id is None:
            return
        entry = Delivery(str(chat_id), None if speaker is None else str(speaker), kind, status, _clip(text),
                         None if heard_seconds is None else max(0.0, float(heard_seconds)),
                         None if total_seconds is None else max(0.0, float(total_seconds)), reason)
        same = (entry.chat_id, entry.speaker, entry.kind, entry.status, entry.text)
        with self._lock:
            pending = [e for e in self._pending.get(guild_id, ())
                       if (e.chat_id, e.speaker, e.kind, e.status, e.text) != same]
            pending.append(entry)
            self._pending[guild_id] = pending[-MAX_PENDING:]

    def take(self, guild_id: Optional[int], chat_id, speaker=None) -> Optional[str]:
        """The notice for the entries this chat and speaker have pending on this call, once; None
        when there are none. Everyone else's entries stay where they are."""
        if guild_id is None or chat_id is None:
            return None
        key = (str(chat_id), None if speaker is None else str(speaker))
        with self._lock:
            pending = self._pending.get(guild_id, [])
            mine = [e for e in pending if (e.chat_id, e.speaker) == key]
            if not mine:
                return None
            self._pending[guild_id] = [e for e in pending if (e.chat_id, e.speaker) != key]
        return "\n".join([NOTICE_HEADER, *(e.render() for e in mine)])

    def clear(self, guild_id: int) -> None:
        with self._lock:
            self._pending.pop(guild_id, None)

    def has_pending(self, guild_id: Optional[int]) -> bool:
        if guild_id is None:
            return False
        with self._lock:
            return bool(self._pending.get(guild_id))


def ledger_for(adapter: Any) -> VoiceDeliveryLedger:
    """The adapter's ledger, created on first use. ``dict.setdefault`` keeps one when the gateway
    loop and an agent thread race to create it."""
    ledger = adapter.__dict__.get("_voice_delivery")
    return ledger if ledger is not None else adapter.__dict__.setdefault("_voice_delivery", VoiceDeliveryLedger())


def record(adapter: Any, guild_id: int, kind: str, status: str, text: str = "", *, speaker=None, **detail) -> None:
    """Note one spoken item's outcome for the call's bound text channel at this moment and the
    person it answered. An item that answers nobody (an event ack, audio played outside a turn's
    reply) is not kept: no turn would ever read it."""
    if speaker is None:
        return
    chat_id = adapter._voice_text_channels.get(guild_id)
    ledger_for(adapter).record(guild_id, chat_id, kind, status, text, speaker=speaker, **detail)


def record_spoken(adapter: Any, guild_id: int, kind: str, text: str, cut: bool, heard: Optional[float],
                  total: Optional[float], *, reason: str, speaker=None) -> None:
    """Heard in full, cut off partway, or (stopped before anything audible) dropped."""
    if kind == REPLY:
        call_trace.reply_ended(adapter, guild_id, heard)
        if (announcer := getattr(adapter, "voice_announcer", None)) is not None:
            announcer.answered(guild_id, heard)  # results waiting on this answer may play now
    if not cut:
        record(adapter, guild_id, kind, SPOKEN, text, speaker=speaker)
    elif heard is not None and heard < AUDIBLE_SECONDS:
        record(adapter, guild_id, kind, DROPPED, text, speaker=speaker, reason=reason)
    else:
        record(adapter, guild_id, kind, CUT, text, speaker=speaker, heard_seconds=heard, total_seconds=total,
               reason=reason)
