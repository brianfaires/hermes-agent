"""Barge-in: what to do when someone talks while the bot is speaking.

The adapter samples "is anyone's audio arriving?" on a short tick while the bot speaks and feeds
each sample to :class:`BargeInDetector`. A run of speech is audio with no gap longer than
``gap_seconds``. Once a run has lasted ``duck_seconds`` the bot's speech is ducked; once it has
lasted ``stop_seconds`` the bot stops talking and the person's words become a normal turn. A run
that ends before ``stop_seconds`` is a backchannel ("mm-hmm", "yeah"): the bot's speech returns to
full volume and the run's audio is dropped, so it never becomes a turn. Modelled on the CLI's
full-duplex detector (``speech/voice/mode.py``, ``_BargeDetector``): a sustained-speech trigger, so
a cough or a click never stops the bot.

With a live transcript of the run (``words`` given to :meth:`BargeInDetector.feed`) and
``needs_words`` on, duration alone never stops the bot: a ducked run stops it only once its
transcript holds a real word (``endpointing.holds_real_word``: not "mm-hmm", "yeah", "got it").
Background talk, a laugh or a long "mm-hmm" only duck it. The transcript lags the audio, so a run
ends only after ``settle_seconds`` of quiet, and a word that shows up meanwhile still stops it; a
run that ends with no real word is a backchannel.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Any, Optional

# Durations are compared after rounding to the microsecond, so a run measured as 0.6 s on
# 20 ms ticks is 0.6 s, not 0.5999999.
_PRECISION = 6


class BargeInAction(enum.Enum):
    DUCK = "duck"  # lower the bot's speech: someone may be taking the floor
    BACKCHANNEL = "backchannel"  # their speech ended short: full volume again, drop that audio
    STOP = "stop"  # they kept talking: stop the bot's speech


@dataclass(frozen=True)
class BargeInThresholds:
    duck_seconds: float = 0.2
    stop_seconds: float = 0.6
    gap_seconds: float = 0.25  # silence longer than this ends a run of speech
    duck_gain: float = 0.3  # the bot's speech level while ducked (1.0 = full)
    needs_words: bool = True  # with a live transcript, only a real word stops the bot
    settle_seconds: float = 0.8  # quiet that ends a run judged by its words: the transcript's lag

    @classmethod
    def from_config(cls, cfg: Any) -> BargeInThresholds:
        """From the ``discord`` config block (``voice_barge_in_*_ms``, ``voice_barge_in_duck_gain`` and
        ``voice_barge_in_needs_words``); unreadable or out-of-range values keep their defaults, and
        ducking never comes after stopping."""
        cfg = cfg if isinstance(cfg, dict) else {}
        base = cls()

        def seconds(key: str, default: float) -> float:
            value = _number(cfg.get(key))
            return default if value is None or value < 0 else value / 1000.0

        stop = seconds("voice_barge_in_stop_ms", base.stop_seconds) or base.stop_seconds
        duck = min(seconds("voice_barge_in_duck_ms", base.duck_seconds), stop)
        gap = seconds("voice_barge_in_gap_ms", base.gap_seconds)
        gain = _number(cfg.get("voice_barge_in_duck_gain"))
        gain = base.duck_gain if gain is None or not 0.0 <= gain <= 1.0 else gain
        needs_words = str(cfg.get("voice_barge_in_needs_words", True)).strip().lower() not in {"false", "0", "no", "off"}
        return cls(duck_seconds=duck, stop_seconds=stop, gap_seconds=gap, duck_gain=gain, needs_words=needs_words)


def _number(raw: Any) -> Optional[float]:
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


class BargeInDetector:
    """One stretch of bot speech. :meth:`feed` takes a sample per tick and returns the action to
    take now, or None. After :data:`BargeInAction.STOP` it returns None for good. ``words`` is
    whether the run's live transcript holds a real word, None while the run has no live transcript
    (then the duration rule decides)."""

    def __init__(self, thresholds: BargeInThresholds = BargeInThresholds()):
        self.thresholds = thresholds
        self._run_start: Optional[float] = None
        self._last_heard: Optional[float] = None
        self._ducked = False
        self.stopped = False

    @property
    def ducked(self) -> bool:
        return self._ducked

    def feed(self, now: float, speech: bool, words: Optional[bool] = None) -> Optional[BargeInAction]:
        if self.stopped:
            return None
        th = self.thresholds
        by_words = words is not None and th.needs_words
        gap = max(th.gap_seconds, th.settle_seconds) if by_words else th.gap_seconds
        if self._run_start is not None and self._last_heard is not None and \
                round(now - self._last_heard, _PRECISION) > gap:
            return self._end_run(now, speech)
        if by_words and words and self._ducked:
            return self._stop()
        if not speech:
            return None
        if self._run_start is None:
            self._run_start = now
        self._last_heard = now
        length = round(now - self._run_start, _PRECISION)
        if length >= th.stop_seconds and not by_words:
            return self._stop()
        if length >= th.duck_seconds and not self._ducked:
            self._ducked = True
            return BargeInAction.DUCK
        return None

    def _stop(self) -> BargeInAction:
        self.stopped, self._ducked = True, False
        return BargeInAction.STOP

    def _end_run(self, now: float, speech: bool) -> BargeInAction:
        """The run ended without stopping the bot: a backchannel. A sample that is speech again
        starts the next run."""
        self._run_start = self._last_heard = None
        self._ducked = False
        if speech:
            self._run_start = self._last_heard = now
        return BargeInAction.BACKCHANNEL
