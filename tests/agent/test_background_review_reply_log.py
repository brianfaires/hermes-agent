"""The review fork's closing reply is logged: it names each skill the review changed and why that
skill owns the lesson, so a skill commit can be traced to its routing decision.

The routing decision itself is a model behaviour; its live check is
``evals/review_skill_routing/run.py``.
"""

from __future__ import annotations

import logging

from agent import background_review


def _replies(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Background review reply:")]


def test_logs_the_forks_closing_reply_not_the_parents(caplog):
    messages = [
        {"role": "user", "content": "status?"},
        {"role": "assistant", "content": "Parent answer: 3 running."},
        {"role": "user", "content": "Review the conversation above."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "{}"},
        {"role": "assistant", "content": "disk-cleanup: quote the df delta\n(owns it because it sizes cleanups)"},
    ]
    with caplog.at_level(logging.INFO, logger=background_review.logger.name):
        background_review._log_review_reply(messages)

    assert _replies(caplog) == [
        "Background review reply: disk-cleanup: quote the df delta | (owns it because it sizes cleanups)"]


def test_a_fork_that_never_replied_logs_nothing(caplog):
    messages = [
        {"role": "assistant", "content": "Parent answer."},
        {"role": "user", "content": "Review the conversation above."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    with caplog.at_level(logging.INFO, logger=background_review.logger.name):
        background_review._log_review_reply(messages)

    assert _replies(caplog) == []
