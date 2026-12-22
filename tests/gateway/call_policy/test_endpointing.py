"""How a live transcript ends decides how long a call waits before taking the utterance."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gateway.call_policy.endpointing import TRAILING_WORDS, EndpointWaits, Utterance, classify

FINISHED, UNCLEAR, UNFINISHED = Utterance.FINISHED, Utterance.UNCLEAR, Utterance.UNFINISHED


@pytest.mark.parametrize("transcript,expected", [
    ("What's the weather in Paris?", FINISHED),
    ("Book me a table for two.", FINISHED),
    ("That's great!", FINISHED),
    ('He said "stop."', FINISHED),             # punctuation inside closing quotes still ends it
    ("check the build logs", FINISHED),        # a command, no punctuation yet
    ("how long does the drive take", FINISHED),  # a question, no punctuation yet
    ("I want to go to the store and", UNFINISHED),
    ("so the thing is, um", UNFINISHED),
    ("I went to the.", UNFINISHED),            # a trailing word beats sentence punctuation
    ("first the logs,", UNFINISHED),
    ("we could try the other one —", UNFINISHED),
    ("Then there's...", UNFINISHED),           # typed dots trail off like the ellipsis character
    ("the server in the basement", UNCLEAR),
    ("", UNCLEAR),                             # no transcript yet
    ("   ", UNCLEAR),
])
def test_classify(transcript, expected):
    assert classify(transcript) is expected


@given(prefix=st.text(), word=st.sampled_from(sorted(TRAILING_WORDS)),
       end=st.sampled_from(["", ".", "?", "!", ",", " "]), upper=st.booleans())
def test_any_text_ending_in_a_trailing_word_is_unfinished(prefix, word, end, upper):
    word = word.upper() if upper else word
    assert classify(f"{prefix} {word}{end}") is UNFINISHED


def test_each_class_waits_its_configured_time():
    waits = EndpointWaits.from_config({"finished_ms": 600, "unclear_ms": 2000, "unfinished_ms": 4000})
    assert [waits.wait_ms(classify(text)) for text in ("Is it done?", "the server", "and then")] \
        == [600, 2000, 4000]
    assert EndpointWaits.from_config({"finished_ms": "soon", "unclear_ms": -1}) == EndpointWaits()
