"""The bot's own voice heard back: open speakers feed what the bot says into the call's microphone.

In speaker mode the call closes the mic while the bot talks, but the tail of its speech still
plays (network and the client's playback buffer) after the mic reopens, and comes back as a new
utterance. :class:`SpokenEcho` remembers what the bot said recently and tells whether a transcript
is mostly that: at least :data:`MIN_WORDS` words, and :data:`MATCH_SHARE` of them found, in order,
in runs of two or more, in what the bot said. A line stays remembered for :data:`WINDOW_SECONDS`
after the speech that played it ended (:meth:`SpokenEcho.played`), so a long reply's first lines
are still known when its tail echoes; a line that never plays is forgotten after
:data:`UNPLAYED_SECONDS`.

:func:`note_spoken` is the gateway's hand-off: every place that synthesizes speech for a call
tells the adapter what it will say (an adapter without calls ignores it).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

WINDOW_SECONDS = 20.0
MIN_WORDS = 2
MATCH_SHARE = 0.8
UNPLAYED_SECONDS = 300.0

_WORD = re.compile(r"[\w']+")


def _words(text: str) -> list[str]:
    return [w.strip("'") for w in _WORD.findall(text.lower()) if w.strip("'")]


@dataclass
class _Line:
    words: list[str]
    expires: float
    played: bool = False


class SpokenEcho:
    """What one call's bot said lately. Times are ``time.monotonic()`` seconds."""

    def __init__(self, window: float = WINDOW_SECONDS) -> None:
        self._window = window
        self._lines: list[_Line] = []

    def note(self, now: float, text: str) -> None:
        """The bot is about to say ``text``."""
        self._prune(now)
        if words := _words(text):
            self._lines.append(_Line(words, now + UNPLAYED_SECONDS))

    def played(self, now: float) -> None:
        """Bot speech just ended: what was noted for it is remembered for the window from now."""
        for line in self._lines:
            if not line.played:
                line.played, line.expires = True, now + self._window

    def heard_back(self, now: float, transcript: str) -> bool:
        """True when ``transcript`` is mostly what the bot said within the window."""
        self._prune(now)
        heard = _words(transcript)
        if len(heard) < MIN_WORDS or not self._lines:
            return False
        said = [word for line in self._lines for word in line.words]
        blocks = SequenceMatcher(None, said, heard, autojunk=False).get_matching_blocks()
        matched = sum(block.size for block in blocks if block.size >= 2)
        return matched >= math.ceil(MATCH_SHARE * len(heard))

    def _prune(self, now: float) -> None:
        self._lines = [line for line in self._lines if line.expires >= now]


def note_spoken(adapter: Any, chat_id: Any, text: str) -> None:
    """``text`` is about to be spoken in ``chat_id``'s call (no-op on an adapter without calls)."""
    note = getattr(adapter, "note_voice_spoken", None)
    if callable(note) and text:
        note(chat_id, text)
