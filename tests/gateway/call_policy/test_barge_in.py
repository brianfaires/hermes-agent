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


def _feed_words(samples, words_at) -> list[tuple[int, BargeInAction]]:
    """Feed with a live transcript: ``words_at(ms)`` is whether it holds a real word by then."""
    detector = BargeInDetector(TH)
    return [(ms, a) for ms, speech in samples if (a := detector.feed(ms / 1000, speech, words_at(ms))) is not None]


@given(st.integers(min_value=31, max_value=400), st.integers(min_value=0, max_value=12))
def test_with_a_live_transcript_wordless_speech_only_ducks_however_long(run_ticks, pause_ticks):
    """Live call 2026-12-21: background talk and a long "mm-hmm" ran past 0.6 s and stopped the bot."""
    samples = _ticks([(run_ticks, pause_ticks), (run_ticks, 60)])
    actions = [a for _, a in _feed_words(samples, lambda ms: False)]
    assert actions == [BargeInAction.DUCK, BargeInAction.BACKCHANNEL]  # one run: ducked, then dropped


def test_a_real_word_in_the_live_transcript_stops_the_ducked_bot():
    samples = _ticks([(50, 0)])
    actions = _feed_words(samples, lambda ms: ms >= 700)  # the transcript shows a word at 0.7 s
    assert actions == [(200, BargeInAction.DUCK), (700, BargeInAction.STOP)]


def test_a_word_the_transcript_shows_after_the_speech_ends_still_stops_it():
    samples = _ticks([(20, 60)])  # 380 ms of speech; its word lands 0.5 s after it ends
    actions = _feed_words(samples, lambda ms: ms >= 880)
    assert actions == [(200, BargeInAction.DUCK), (880, BargeInAction.STOP)]


def test_needs_words_off_keeps_the_duration_rule():
    th = BargeInThresholds.from_config({"voice_barge_in_needs_words": False})
    detector = BargeInDetector(th)
    actions = [a for ms, s in _ticks([(31, 0)]) if (a := detector.feed(ms / 1000, s, False)) is not None]
    assert actions == [BargeInAction.DUCK, BargeInAction.STOP]
