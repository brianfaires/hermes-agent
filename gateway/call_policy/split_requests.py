"""One request said in two breaths: a speaker pauses long enough for the call to end the utterance,
then goes on. Answering the first fragment alone answers half a question, and the second fragment
then arrives as a reply to nothing.

:class:`SplitRequests` remembers, per conversation and speaker, the text of the request that has not
been answered aloud yet. A new utterance that arrives while that one is still unanswered (its turn
still running and its reply not yet heard) runs on both texts joined; the caller restarts the turn on
it. Once the reply starts playing the request is answered and the next utterance stands alone. A
slash command (a spoken command) is never joined and closes the open request.
"""

from __future__ import annotations

from collections.abc import Hashable


class SplitRequests:
    def __init__(self) -> None:
        self._open: dict[Hashable, str] = {}

    def text_for(self, key: Hashable, text: str, *, unanswered: bool) -> str:
        """The text a new utterance runs on: the open request's text and *text* joined when
        ``unanswered`` (the open request's turn is still running), else *text* alone. Either way
        the result becomes the open request."""
        if text.lstrip().startswith("/"):
            self._open.pop(key, None)
            return text
        previous = self._open.get(key) if unanswered else None
        joined = f"{previous} {text}" if previous else text
        self._open[key] = joined
        return joined

    def answered(self, key: Hashable) -> None:
        """The reply to the open request has started playing."""
        self._open.pop(key, None)
