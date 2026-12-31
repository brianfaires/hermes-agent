"""How smoothly a call's speech played: one ``Voice playback:`` log line per stretch of speech.

Two things make speech choppy on this side of Discord, and each is counted on its own:

- **Gaps:** the audio ran out and the call heard silence until more arrived (the voice provider or the
  model was slower than playback). ``gaps_at_s`` says where, in seconds from the first sound.
- **Late frames:** Discord takes a 20 ms frame every 20 ms; one asked for more than
  ``LATE_FRAME_SECONDS`` after the one before means this machine could not keep the pace.

A stretch with neither that still sounded choppy was broken up after it left here (the network, the
phone). The mixer calls :meth:`PlaybackMeter.frame` and :meth:`PlaybackMeter.end` under its lock, mostly
on discord.py's sender thread, so nothing here blocks: the line is logged on the event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

FRAME_SECONDS = 0.02
LATE_FRAME_SECONDS = 0.04


@dataclass
class Playback:
    """One stretch of speech, from its first sound to its end."""

    kind: str
    frames: int = 0
    gaps: list[tuple[float, float]] = field(default_factory=list)  # (starts at, lasts), in seconds
    late_frames: int = 0
    longest_frame: float = 0.0

    def describe(self) -> str:
        lengths = [length for _at, length in self.gaps]
        where = ",".join(f"{at:.1f}" for at, _length in self.gaps) or "-"
        return (f"kind={self.kind} played_s={self.frames * FRAME_SECONDS:.1f} gaps={len(lengths)} "
                f"gap_ms={sum(lengths) * 1000:.0f} longest_gap_ms={max(lengths, default=0.0) * 1000:.0f} "
                f"gaps_at_s={where} late_frames={self.late_frames} longest_frame_ms={self.longest_frame * 1000:.0f}")


class PlaybackMeter:
    def __init__(self, report: Callable[[Playback], None], clock: Callable[[], float] = time.monotonic):
        self._report, self._clock = report, clock
        self._now: Optional[Playback] = None
        self._waiting = 0  # frames of silence since the audio ran out: a gap only if more follows
        self._last = 0.0

    def frame(self, kind: str, samples: Any, starving: bool) -> None:
        """The mixer sent one frame of speech; ``starving`` when it was silence for want of audio."""
        at = self._clock()
        if self._now is None:
            if starving or not samples.any():
                return  # silence put ahead of the speech
            self._now = Playback(kind)
        else:
            took = at - self._last
            self._now.longest_frame = max(self._now.longest_frame, took)
            self._now.late_frames += took > LATE_FRAME_SECONDS
        self._last = at
        if starving:
            self._waiting += 1
            return
        if self._waiting:
            self._now.gaps.append((self._now.frames * FRAME_SECONDS, self._waiting * FRAME_SECONDS))
            self._now.frames += self._waiting
            self._waiting = 0
        self._now.frames += 1

    def end(self) -> None:
        """The speech ended (idempotent). Silence it ended on was heard as the end, not as a gap."""
        played, self._now, self._waiting = self._now, None, 0
        if played is not None:
            self._report(played)


def measure(mixer: Any, guild_id: int) -> None:
    """Log every stretch of speech ``mixer`` plays from now on. Called on the event loop."""
    loop = asyncio.get_running_loop()

    def report(played: Playback) -> None:
        with contextlib.suppress(RuntimeError):  # the loop closed: the gateway is going down
            loop.call_soon_threadsafe(logger.info, "Voice playback: guild=%d %s", guild_id, played.describe())

    mixer.meter = PlaybackMeter(report)
