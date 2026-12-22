"""Barge-in rule (``gateway/call_policy/barge_in.py``): someone talking over the bot ducks it after
0.2 s, stops it after 0.6 s of continuous speech, and a shorter run is a backchannel that never
stops it."""

from __future__ import annotations

from hypothesis import example, given
from hypothesis import strategies as st

from gateway.call_policy.barge_in import BargeInAction, BargeInDetector, BargeInThresholds

TICK_MS = 20
TH = BargeInThresholds()  # 200 ms duck, 600 ms stop, 250 ms gap
GAP_TICKS = int(TH.gap_seconds * 1000) // TICK_MS  # 12: a silence this long keeps a run going


def _ticks(segments: list[tuple[int, int]]) -> list[tuple[int, bool]]:
    """``(speech_ticks, silence_ticks)`` segments -> ``(ms, speech)`` samples every 20 ms."""
    out, ms = [], 0
    for speech, silence in segments:
        for flag, count in ((True, speech), (False, silence)):
            for _ in range(count):
                out.append((ms, flag))
                ms += TICK_MS
    return out


def _run_spans(samples: list[tuple[int, bool]]) -> list[int]:
    """Reference model: spans (ms) of speech runs, speech samples joined across gaps <= 250 ms."""
    spans, start, last = [], None, None
    for ms, speech in samples:
        if not speech:
            continue
        if last is not None and ms - last > TH.gap_seconds * 1000:
            spans.append(last - start)
            start = None
        start = ms if start is None else start
        last = ms
    if start is not None:
        spans.append(last - start)
    return spans


def _feed(samples) -> list[BargeInAction]:
    detector = BargeInDetector(TH)
    return [a for ms, speech in samples if (a := detector.feed(ms / 1000, speech)) is not None]


# A run of n speech ticks spans (n - 1) * 20 ms: 31 ticks is exactly 0.6 s.
_short_run = st.integers(min_value=1, max_value=30)
_separating_gap = st.integers(min_value=GAP_TICKS + 1, max_value=40)


@given(st.lists(st.tuples(_short_run, _separating_gap), max_size=12))
@example([(30, GAP_TICKS + 1)])  # 580 ms of speech: ducks, never stops
def test_never_stops_on_speech_shorter_than_the_stop_threshold(segments):
    samples = _ticks(segments)
    assert all(span < 600 for span in _run_spans(samples))
    assert BargeInAction.STOP not in _feed(samples)


@given(st.lists(st.tuples(st.integers(1, 60), st.integers(0, 30)), min_size=1, max_size=12))
@example([(31, 0)])  # exactly 600 ms
@example([(20, GAP_TICKS), (11, 0)])  # a pause shorter than the gap does not reset the run
def test_stops_exactly_when_some_run_reaches_the_stop_threshold(segments):
    samples = _ticks(segments)
    actions = _feed(samples)
    reaches = any(span >= 600 for span in _run_spans(samples))
    assert (BargeInAction.STOP in actions) == reaches
    if reaches:
        assert actions[-1] is BargeInAction.STOP  # nothing after the stop
        assert BargeInAction.DUCK in actions  # ducked on the way


def test_a_backchannel_ducks_then_returns_to_full_volume():
    detector = BargeInDetector(TH)
    samples = _ticks([(15, 20)])  # "mm-hmm": 280 ms of speech, then quiet
    actions = [(ms, a) for ms, s in samples if (a := detector.feed(ms / 1000, s)) is not None]
    assert [a for _, a in actions] == [BargeInAction.DUCK, BargeInAction.BACKCHANNEL]
    assert actions[0][0] == 200  # ducked at 0.2 s
    assert not detector.ducked and not detector.stopped


def test_thresholds_come_from_config_and_bad_values_keep_defaults():
    th = BargeInThresholds.from_config({"voice_barge_in_duck_ms": 100, "voice_barge_in_stop_ms": 900,
                                        "voice_barge_in_gap_ms": "x", "voice_barge_in_duck_gain": 2})
    assert (th.duck_seconds, th.stop_seconds, th.gap_seconds, th.duck_gain) == (0.1, 0.9, 0.25, 0.3)
    assert BargeInThresholds.from_config(None) == BargeInThresholds()
    # Ducking never comes after stopping.
    assert BargeInThresholds.from_config({"voice_barge_in_duck_ms": 800}).duck_seconds == 0.6
