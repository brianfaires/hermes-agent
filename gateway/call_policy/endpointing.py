"""When a speaker's utterance in a live voice call has ended.

A call hears no "end of turn" from the platform, only that audio stopped arriving; the adapter ends
an utterance after a stretch of silence. :class:`EndpointWaits` holds the three configured stretches
(``discord.voice_endpoint``, milliseconds), one per :class:`Utterance` class that :func:`classify`
reads off the live transcript: ``finished_ms`` for a finished sentence, a question or a command,
``unfinished_ms`` for one that trails off ("and", "um", "the", a comma, a dash, "...") or whose
last sentence is only a lead-in ("Oh, and one other thing.", "Actually, no.", "Hold on."),
``unclear_ms`` otherwise. Only a backchannel ("Mm-hmm.", "Yeah.", "Got it.", :data:`BACKCHANNELS`)
is whole, never unfinished, though "mm" and "hmm" trail off elsewhere. An utterance that talked over the bot never gets the finished wait:
people who cut in pause to think, so it waits at least ``unclear_ms``.
Without a live transcript the call cannot tell which, so every utterance waits ``unclear_ms``.
The trailing-word rule is the desktop Voice Chat's (``apps/desktop/src/lib/voice-endpointing.ts``);
lead-ins and cut-ins are calls' own.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional


class Utterance(Enum):
    FINISHED = "finished"
    UNCLEAR = "unclear"
    UNFINISHED = "unfinished"


# Quiet this long is a pause: longer than the gap between words, well inside the shortest wait.
_PAUSE_S = 0.3

# A last word that promises more: conjunctions, fillers, articles, prepositions and possessives
# never end a thought.
TRAILING_WORDS = frozenset({
    "a", "about", "actually", "after", "ah", "an", "and", "as", "at", "because", "before", "but",
    "by", "cause", "er", "erm", "for", "from", "hmm", "if", "in", "into", "is", "like", "mm", "my",
    "of", "on", "or", "our", "so", "than", "that", "the", "their", "then", "to", "uh", "um",
    "unless", "until", "was", "what", "when", "where", "which", "while", "with", "your",
})

# First words of a question or a command: such an utterance is usually whole once the speaker
# pauses, even while the live transcript has no punctuation yet.
OPENING_WORDS = frozenset({
    "are", "call", "can", "check", "could", "did", "do", "does", "find", "give", "how", "is", "open",
    "play", "read", "remind", "search", "send", "set", "should", "show", "start", "tell", "turn",
    "was", "what", "when", "where", "which", "who", "why", "will", "would",
})

# A last sentence made only of a lead-in announces what comes next ("Oh, and one other thing."):
# optional connectives from LEAD_IN_PRELUDE, then one of LEAD_INS. Only the whole last sentence
# counts, so "I need one more thing." or "The answer is actually no." stay finished.
LEAD_IN_PRELUDE = frozenset({"ah", "also", "and", "actually", "but", "er", "erm", "hey", "oh", "ok", "okay",
                             "so", "uh", "um", "wait", "well"})
LEAD_INS = frozenset({
    ("actually",), ("actually", "no"), ("also",), ("and",), ("another", "thing"), ("hang", "on"),
    ("hold", "on"), ("one", "more", "thing"), ("one", "other", "thing"), ("quick", "question"), ("so",),
    ("wait",),
})

# What a listener says to show they are following, not to take the floor (spoken over the bot, it
# never stops it: ``barge_in``). An utterance made only of these, in any order and number
# ("Mm-hmm.", "Yeah, okay.", "Oh, got it."), is a backchannel (:func:`only_backchannel`).
BACKCHANNELS = frozenset({
    ("ah",), ("alright",), ("all", "right"), ("cool",), ("exactly",), ("got", "it"), ("i", "see"),
    ("mhm",), ("mm",), ("mm", "hmm"), ("mmhmm",), ("mm", "mm"), ("nice",), ("oh",), ("ok",), ("okay",),
    ("right",), ("sure",), ("totally",), ("true",), ("uh", "huh"), ("uhhuh",), ("yeah",), ("yep",),
    ("yup",),
})
_LONGEST_BACKCHANNEL = max(len(phrase) for phrase in BACKCHANNELS)

_SENTENCE_BREAK = re.compile(r"[.!?\u3002\uff01\uff1f]+(?=\s|$)")
_SENTENCE_END = re.compile(r"[.!?\u3002\uff01\uff1f][\"'\u201d\u2019)\]]*$")
# A comma, dash or ellipsis (one character or typed dots) at the very end: more is coming.
_TRAILING_CONTINUATION = re.compile(r"(?:[,;:\-\u2013\u2014\u2026]|\.\.)$")
_POSSESSIVE = re.compile(r"['\u2019]s\b")
_WORD_SPLIT = re.compile(r"[^\w']+")


def _words(text: str) -> list[str]:
    return [w for w in _WORD_SPLIT.split(_POSSESSIVE.sub("", text.lower())) if w]


def only_backchannel(transcript: str) -> bool:
    """True when *transcript* has words and every one belongs to a :data:`BACKCHANNELS` phrase."""
    spoken, at = _words(transcript), 0
    while at < len(spoken):
        for size in range(min(_LONGEST_BACKCHANNEL, len(spoken) - at), 0, -1):
            if tuple(spoken[at:at + size]) in BACKCHANNELS:
                at += size
                break
        else:
            return False
    return bool(spoken)


def holds_real_word(transcript: str) -> bool:
    """True when *transcript* says something besides a backchannel: a word that takes the floor."""
    return bool(_words(transcript)) and not only_backchannel(transcript)


def _ends_in_lead_in(text: str) -> bool:
    sentences = [words for part in _SENTENCE_BREAK.split(text) if (words := tuple(_words(part)))]
    last = sentences[-1] if sentences else ()
    for start, word in enumerate(last):
        if last[start:] in LEAD_INS:
            return True
        if word not in LEAD_IN_PRELUDE:
            return False
    return False


def classify(transcript: str) -> Utterance:
    """How a live transcript ends. A trailing word, continuation mark or lead-in wins over
    sentence punctuation: "I went to the." still trails off. A question mark is the exception for a
    trailing word: questions end on one ("what's it going to be like?") and the transcriber writes
    the mark from rising intonation."""
    text = transcript.strip()
    spoken = _words(text)
    if not spoken:
        return Utterance.UNCLEAR
    if only_backchannel(text):
        return Utterance.FINISHED
    if _TRAILING_CONTINUATION.search(text) or _ends_in_lead_in(text):
        return Utterance.UNFINISHED
    if spoken[-1] in TRAILING_WORDS and not text.endswith("?"):
        return Utterance.UNFINISHED
    if _SENTENCE_END.search(text) or spoken[0] in OPENING_WORDS:
        return Utterance.FINISHED
    return Utterance.UNCLEAR


@dataclass(frozen=True)
class EndpointWaits:
    finished_ms: int = 700
    unclear_ms: int = 1500
    unfinished_ms: int = 5000

    @classmethod
    def from_config(cls, raw: object) -> EndpointWaits:
        """Parse a ``voice_endpoint`` block; a missing, non-integer or non-positive value keeps
        its default."""
        section = raw if isinstance(raw, Mapping) else {}

        def ms(key: str, default: int) -> int:
            try:
                value = int(section.get(key, default))
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        return cls(ms("finished_ms", cls.finished_ms), ms("unclear_ms", cls.unclear_ms),
                   ms("unfinished_ms", cls.unfinished_ms))

    def wait_ms(self, utterance: Utterance) -> int:
        """The silence (ms) that ends an utterance of this class."""
        return {Utterance.FINISHED: self.finished_ms, Utterance.UNCLEAR: self.unclear_ms,
                Utterance.UNFINISHED: self.unfinished_ms}[utterance]


@dataclass(frozen=True)
class ListenPolicy:
    """How one call listens, read when the call starts. ``open_stream`` opens a live transcription
    session for one utterance (``None`` when it cannot open); without it the call has no live
    transcript and uploads each utterance once it ends."""

    waits: EndpointWaits
    open_stream: Optional[Callable[[], Awaitable[Any]]] = None

    def wait_for(self, transcript: Optional[str], *, cut_in: bool = False) -> tuple[Utterance, float]:
        """The class of an utterance whose live transcript so far is *transcript* (``None``: no
        live transcript) and the silence in seconds that ends it. ``cut_in``: the utterance talked
        over the bot, so it waits at least the unclear wait."""
        kind = Utterance.UNCLEAR if transcript is None else classify(transcript)
        wait_ms = self.waits.wait_ms(kind)
        if cut_in and kind is Utterance.FINISHED:
            wait_ms = max(wait_ms, self.waits.unclear_ms)
        return kind, wait_ms / 1000

    def pause_for(self, transcript: str) -> float:
        """The silence in seconds after which the speaker has probably finished, before the wait that
        ends the utterance is over. Someone trailing off ("and", "um") will probably go on, so they
        get half of their long wait."""
        kind, wait = self.wait_for(transcript)
        return wait / 2 if kind is Utterance.UNFINISHED else _PAUSE_S
