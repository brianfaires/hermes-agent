"""Timing and spend of one voice call, as log lines (pure: no platform imports, no I/O).

Every spoken turn gets one line of ordered marks, in milliseconds since the person stopped speaking:

- ``speech_end``: the last audio packet of the utterance (the receiver's clock, not when silence was
  noticed);
- ``stt_done``: the transcript reached the gateway;
- ``admitted``: the gateway accepted it as a turn (authorized, not a duplicate);
- ``turn_start``: the agent was wired for the turn and is about to call the model;
- ``first_token``: the model's first visible output (text, a tool call, reasoning);
- ``first_audio``: the first speech the call heard after admission: an acknowledgement or progress
  line on a tool turn, otherwise the reply;
- ``reply_end``: the spoken reply finished playing (or was cut).

A turn whose utterance was never admitted (noise, a duplicate) logs nothing; an admitted one that a
newer utterance overtakes logs what it reached. When the call ends, one line totals it: model cost
(session cost at leave minus cost at join), TTS characters, seconds of audio sent to STT and the
worst event-loop lag seen. Neither line carries transcript text.

Marks arrive from the event loop, the audio sender thread and the agent's worker thread, so every
method takes the trace's lock; none blocks or logs under it.
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

TURN_MARKS = ("speech_end", "stt_done", "admitted", "turn_start", "first_token", "first_audio", "reply_end")
# Marks that only mean something for a turn the gateway already took.
_AFTER_ADMISSION = frozenset({"turn_start", "first_token", "first_audio", "reply_end"})


class _Turn:
    __slots__ = ("first_token", "marks", "reply_heard", "speech_seconds")

    def __init__(self, ended_at: float, speech_seconds: float) -> None:
        self.marks: dict[str, float] = {"speech_end": ended_at}
        self.speech_seconds = speech_seconds
        self.first_token: Optional[Callable[[], Optional[float]]] = None
        self.reply_heard: Optional[float] = None

    def line(self, label: str) -> str:
        if self.first_token is not None and "first_token" not in self.marks:
            if (at := self.first_token()) is not None:
                self.marks["first_token"] = at
        t0 = self.marks["speech_end"]
        marks = " ".join(f"{name}={round((self.marks[name] - t0) * 1000) if name in self.marks else '-'}"
                         for name in TURN_MARKS)
        heard = "-" if self.reply_heard is None else f"{self.reply_heard:.1f}"
        return f"Voice call turn: {label} {marks} (ms since speech end) speech_s={self.speech_seconds:.1f} " \
               f"reply_heard_s={heard}"


class CallTrace:
    """One voice call's trace. ``emit`` receives each finished line (the caller logs it at INFO);
    ``on_end`` runs once when the call ends (:meth:`end`), so the owner can read the session's cost
    and call :meth:`finish`."""

    def __init__(self, label: str, *, emit: Callable[[str], None],
                 on_end: Optional[Callable[[CallTrace], None]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.label = label
        self._emit, self._on_end, self._clock = emit, on_end, clock
        self._lock = threading.Lock()
        self._started_at = clock()
        self._turn: Optional[_Turn] = None
        self._turns = 0
        self._tts_chars = 0
        self._stt_seconds = 0.0
        self._worst_lag = 0.0
        self._ended = self._finished = False

    # -- the turn -----------------------------------------------------------------------------

    def speech_ended(self, at: float, seconds: float) -> None:
        """An utterance ended at ``at`` (monotonic) after ``seconds`` of speech, all of it bound for
        STT: it opens the next turn. An admitted turn still open is logged as it stands."""
        with self._lock:
            if self._finished:
                return
            self._stt_seconds += max(0.0, float(seconds))
            overtaken, self._turn = self._take_admitted_locked(), _Turn(at, float(seconds))
        if overtaken is not None:
            self._emit(overtaken)

    def mark(self, name: str, at: Optional[float] = None) -> None:
        """Stamp ``name`` (one of :data:`TURN_MARKS`) on the open turn, first stamp wins. Marks that
        follow admission are ignored before it; ``reply_end`` logs the turn and closes it."""
        when = self._clock() if at is None else at
        with self._lock:
            turn = self._turn
            if turn is None or name not in TURN_MARKS or name in turn.marks:
                return
            if name in _AFTER_ADMISSION and "admitted" not in turn.marks:
                return
            turn.marks[name] = when
            line = None
            if name == "reply_end":
                line = self._take_admitted_locked()
        if line is not None:
            self._emit(line)

    def turn_started(self, first_token: Callable[[], Optional[float]], at: Optional[float] = None) -> None:
        """The agent is about to run the open turn; ``first_token()`` returns when the model's first
        output came (monotonic), or None yet. It is read when the turn's line is written."""
        with self._lock:
            if self._turn is not None and "admitted" in self._turn.marks and self._turn.first_token is None:
                self._turn.first_token = first_token
        self.mark("turn_start", at)

    def reply_heard(self, seconds: float) -> None:
        """How much of the reply the call heard, noted on the open turn before ``reply_end``."""
        with self._lock:
            if self._turn is not None:
                self._turn.reply_heard = max(0.0, float(seconds))

    def _take_admitted_locked(self) -> Optional[str]:
        turn, self._turn = self._turn, None
        if turn is None or "admitted" not in turn.marks:
            return None
        self._turns += 1
        return turn.line(self.label)

    # -- the call -----------------------------------------------------------------------------

    def add_tts_chars(self, count: int) -> None:
        with self._lock:
            self._tts_chars += max(0, int(count))

    def note_loop_lag(self, seconds: float) -> None:
        with self._lock:
            self._worst_lag = max(self._worst_lag, float(seconds))

    @property
    def ended(self) -> bool:
        with self._lock:
            return self._ended

    def end(self) -> None:
        """The call ended: hand the trace to ``on_end`` once (without one, finish with no cost)."""
        with self._lock:
            if self._ended:
                return
            self._ended = True
        if self._on_end is not None:
            self._on_end(self)
        else:
            self.finish(None)

    def finish(self, cost_usd: Optional[float]) -> None:
        """Log any admitted turn still open, then the call line. ``cost_usd`` is the model spend
        during the call (None: unknown). Idempotent."""
        with self._lock:
            if self._finished:
                return
            self._finished = self._ended = True
            pending = self._take_admitted_locked()
            minutes = max(0.0, self._clock() - self._started_at) / 60.0
            totals = (self._turns, minutes, self._tts_chars, self._stt_seconds, self._worst_lag)
        if pending is not None:
            self._emit(pending)
        self._emit(call_line(self.label, cost_usd, *totals))


def call_line(label: str, cost_usd: Optional[float], turns: int, minutes: float, tts_chars: int,
              stt_seconds: float, worst_lag: float) -> str:
    cost = "-" if cost_usd is None else f"{cost_usd:.4f}"
    hourly = "-" if cost_usd is None or minutes <= 0 else f"{cost_usd * 60.0 / minutes:.2f}"
    return (f"Voice call ended: {label} turns={turns} minutes={minutes:.1f} model_cost_usd={cost} "
            f"cost_per_hour_usd={hourly} tts_chars={tts_chars} stt_s={stt_seconds:.1f} "
            f"worst_loop_lag_ms={round(worst_lag * 1000)}")
