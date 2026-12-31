"""``display.platforms.<platform>.tool_progress_hidden`` keeps chosen tools' progress lines out of chat."""

import threading

import pytest

from gateway.config import Platform
from gateway.display_config import resolve_display_setting
from tests.gateway.test_run_progress_topics import FakeAgent, ProgressCaptureAdapter, _run_with_agent

LAST = "last-visible-call"


class SignallingAdapter(ProgressCaptureAdapter):
    """Lets the fake agent hold the turn open until the last visible line has been delivered."""

    delivered = threading.Event()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        result = await super().send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if LAST in content:
            self.delivered.set()
        return result

    async def edit_message(self, chat_id, message_id, content):
        result = await super().edit_message(chat_id, message_id, content)
        if LAST in content:
            self.delivered.set()
        return result


class SkillsAroundHiddenCallsAgent(FakeAgent):
    def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
        cb = self.tool_progress_callback
        cb("tool.started", "skill_view", "alpha-skill", {"name": "alpha-skill"})
        cb("tool.started", "terminal", "secret-command", {"command": "secret-command"})
        cb("tool.started", "skill_view", "beta-skill", {"name": "beta-skill"})
        cb("tool.started", "execute_code", "secret-script", {"code": "secret-script"})
        cb("tool.started", "read_file", LAST, {"path": LAST})
        assert SignallingAdapter.delivered.wait(timeout=10), "progress lines were never delivered"
        return {"final_response": "done", "messages": [], "api_calls": 1}


async def _progress_text(monkeypatch, tmp_path, platform, telegram_display):
    SignallingAdapter.delivered.clear()
    adapter, _ = await _run_with_agent(
        monkeypatch, tmp_path, SkillsAroundHiddenCallsAgent, session_id="s-hidden", platform=platform,
        config_data={"display": {"platforms": {
            "telegram": {"tool_progress": "new", **telegram_display}, "discord": {"tool_progress": "new"}}}},
        adapter_cls=SignallingAdapter,
    )
    return "\n".join(call["content"] for call in [*adapter.sent, *adapter.edits])


@pytest.mark.asyncio
async def test_hidden_tools_leave_no_line_and_the_next_skill_load_still_shows(monkeypatch, tmp_path):
    text = await _progress_text(
        monkeypatch, tmp_path, Platform.TELEGRAM, {"tool_progress_hidden": ["terminal", "execute_code"]})

    assert "secret-command" not in text and "secret-script" not in text
    # Mode "new" drops a repeat of the previous tool; the hidden call in between still counts as a change.
    assert "alpha-skill" in text and "beta-skill" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "telegram_display"), [
    (Platform.TELEGRAM, {}),
    (Platform.DISCORD, {"tool_progress_hidden": ["terminal", "execute_code"]}),
])
async def test_every_line_shows_when_the_platform_hides_nothing(monkeypatch, tmp_path, platform, telegram_display):
    text = await _progress_text(monkeypatch, tmp_path, platform, telegram_display)

    for shown in ("alpha-skill", "secret-command", "beta-skill", "secret-script"):
        assert shown in text


@pytest.mark.parametrize(("value", "expected"), [
    (["terminal", " execute_code "], {"terminal", "execute_code"}),
    ("terminal, execute_code", {"terminal", "execute_code"}),
    ([], set()),  # an empty platform list overrides the global one
    (None, {"memory"}),
    (True, {"memory"}),  # not a list of names: reported once, then inherited
])
def test_platform_value_resolves_over_the_global_one(value, expected):
    config = {"display": {"tool_progress_hidden": ["memory"], "platforms": {"telegram": {"tool_progress_hidden": value}}}}

    assert resolve_display_setting(config, "telegram", "tool_progress_hidden") == expected
