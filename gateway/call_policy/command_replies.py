"""What a call hears for a command's reply. A command answers a spoken slash command (``/new`` said as
"new session") with a notice written for the chat: the reset banner names the model, provider,
context size and a tip, a quarter-minute of speech read aloud. The call hears one short line
instead; the full text still posts.

:class:`SpokenReply` is a reply that names its own spoken form (``/voice repeat`` speaks the whole
reply it repeats). :func:`spoken_line` is the default: the reply's first line, cleaned for speech,
cut to its first sentence when that line is long.
"""

from __future__ import annotations

import re

from speech.synthesis.text_normalize import prepare_spoken_text

# A line longer than this is cut to its first sentence.
SHORT_LINE_CHARS = 100
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class SpokenReply(str):
    """A command reply whose spoken form is ``spoken``; the text itself is what posts."""

    spoken: str

    def __new__(cls, text: str, spoken: str):
        instance = super().__new__(cls, text)
        instance.spoken = spoken
        return instance


def spoken_line(text: str) -> str:
    """The one short line a command reply is spoken as: its first line with words in it, without
    Markdown or symbols, cut to its first sentence when longer than :data:`SHORT_LINE_CHARS`; empty
    when no line has words."""
    for line in str(text or "").splitlines():
        if spoken := prepare_spoken_text(line, max_chars=None).strip():
            break
    else:
        return ""
    if len(spoken) > SHORT_LINE_CHARS:
        spoken = _SENTENCE_END.split(spoken, maxsplit=1)[0]
    return spoken
