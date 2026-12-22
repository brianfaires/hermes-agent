"""The bot's own voice heard back through open speakers (``gateway/call_policy/echo.py``): a transcript
that is mostly what the bot said lately is its echo; the person's own words are not."""

from __future__ import annotations

import pytest

from gateway.call_policy.echo import WINDOW_SECONDS, SpokenEcho

SAID = "I can hear you just fine. Your words are coming through to me."


@pytest.mark.parametrize("transcript,echo", [
    ("... Are coming through to me.", True),  # live call 2026-12-21, 22:07:48: the reply's tail
    ("I can hear you just fine.", True),
    ("Your words are coming true to me", True),  # one word misheard of six
    ("You can't hear me?", False),  # the person's own question
    ("me.", False),  # one word says too little
    ("Can you check the logs for me?", False),
])
def test_a_transcript_is_an_echo_when_it_is_mostly_what_the_bot_said(transcript, echo):
    spoken = SpokenEcho()
    spoken.note(0.0, SAID)
    spoken.played(4.0)
    assert spoken.heard_back(5.0, transcript) is echo


def test_a_line_is_remembered_for_the_window_after_its_speech_ends():
    spoken = SpokenEcho()
    spoken.note(0.0, SAID)
    assert spoken.heard_back(60.0, "are coming through to me")  # still playing: a long reply
    spoken.played(60.0)
    assert spoken.heard_back(60.0 + WINDOW_SECONDS, "are coming through to me")
    assert not spoken.heard_back(61.0 + WINDOW_SECONDS, "are coming through to me")
