"""When a speaker's utterance in a live voice call has ended.

A call hears no "end of turn" from the platform, only that audio stopped arriving; the adapter ends
an utterance after a stretch of silence. :class:`EndpointWaits` holds the three configured stretches
(``discord.voice_endpoint``, milliseconds): ``finished_ms`` for an utterance that reads as finished,
``unfinished_ms`` for one that trails off mid-thought, ``unclear_ms`` otherwise. Without a live
transcript the call cannot tell which, so every utterance waits ``unclear_ms``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields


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

        return cls(**{f.name: ms(f.name, f.default) for f in fields(cls)})


@dataclass(frozen=True)
class ListenPolicy:
    """How one call listens, read when the call starts."""

    waits: EndpointWaits

    def wait_seconds(self) -> float:
        """Silence that ends an utterance."""
        return self.waits.unclear_ms / 1000
