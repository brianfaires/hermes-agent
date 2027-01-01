"""A cron delivery in a chat's transcript is not the user being there; his own message still is.

Activity checks outside this repo (the release idle gate, the chat tidy) read "when did he last act"
from role=user rows that are not ``internal_notification``. A mirrored delivery is a role=user row
nobody typed, so it carries that kind; a real message, also one that answers the delivery, does not.
"""

from unittest.mock import MagicMock, patch

import pytest

from cron.scheduler_delivery import (
    _maybe_mirror_cron_delivery, _seed_cron_channel_session, _seed_cron_thread_session,
)
from hermes_state import SessionDB
from run_agent import AIAgent
from tests.agent.test_run_agent import _mock_response

SESSION = "telegram-dm"
CHAT = "4242"
JOB = {"id": "j1", "name": "morning-brief"}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    store = SessionDB(home / "state.db")
    store.create_session(SESSION, "telegram", user_id=CHAT, chat_id=CHAT, chat_type="dm",
                         session_key="agent:main:telegram:dm")
    yield store
    store.close()


def _adapter():
    adapter = MagicMock()
    adapter._session_store.get_or_create_session.return_value.session_id = SESSION
    return adapter


def _mirror():
    _maybe_mirror_cron_delivery(JOB, "telegram", CHAT, "the brief", user_id=CHAT, enabled=True)


def _seed_channel():
    assert _seed_cron_channel_session(JOB, _adapter(), "telegram", CHAT, "the brief", is_dm=True, user_id=CHAT)


def _seed_thread():
    _seed_cron_thread_session(JOB, _adapter(), "telegram", CHAT, "77", "the brief", is_dm=True)


def _user_rows(db):
    return [m for m in db.get_messages(SESSION) if m["role"] == "user"]


def _typed_by_user(db):
    return [m for m in _user_rows(db) if m.get("display_kind") != "internal_notification"]


@pytest.mark.parametrize("deliver", [_mirror, _seed_channel, _seed_thread])
def test_delivery_row_is_not_user_activity(db, deliver):
    deliver()
    rows = _user_rows(db)
    assert [r["content"] for r in rows] == ["[Cron delivery: morning-brief]\nthe brief"]
    assert _typed_by_user(db) == []


def test_reply_to_a_delivery_is_user_activity(db):
    """The alternation repair folds the reply into the unanswered delivery for the request. The stored
    reply must still be a row of its own kind and time, and the model must still see the delivery."""
    _mirror()
    delivered_at = _user_rows(db)[0]["timestamp"]
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
            quiet_mode=True, skip_context_files=True, skip_memory=True, session_db=db, session_id=SESSION)
    agent.client = MagicMock()
    agent._disable_streaming = True
    agent._cached_system_prompt = "You are helpful."
    requests = []

    def call(api_kwargs):
        requests.append([dict(m) for m in api_kwargs["messages"]])
        return _mock_response(content="sure")

    agent._interruptible_api_call = call
    result = agent.run_conversation(
        "thanks, move the 9am", conversation_history=db.get_messages_as_conversation(SESSION))

    assert result["completed"] is True
    sent = "\n".join(str(m["content"]) for m in requests[0] if m["role"] == "user")
    assert "the brief" in sent and "thanks, move the 9am" in sent
    typed = _typed_by_user(db)
    assert any("thanks, move the 9am" in r["content"] and r["timestamp"] > delivered_at for r in typed)
