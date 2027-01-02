"""A delete approval names what goes above the command, in each chat's markup (fork).

Through the real terminal tool, gate, turn runner and adapters; only the chat clients are replaced, and
every request is denied, so nothing is deleted.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from approval import gate
from approval.context import set_current_session_key
from approval.delete_targets import DeleteSummary, Target
from gateway.config import PlatformConfig
from gateway.platforms.base_exec_approval import render_exec_approval
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_approval_text import approval_text_prompt
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.gateway.test_discord_exec_approval_content import _capture_channel

KEY = "agent:main:telegram:dm:1"


def _telegram(sent: list[str]):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra={}))
    adapter._app, adapter._bot = MagicMock(), AsyncMock()

    async def send_message(**kwargs):
        sent.append(kwargs["text"])
        return SimpleNamespace(message_id=len(sent), chat_id=12345)
    adapter._bot.send_message.side_effect = send_message
    return adapter


def _discord(sent: list[str]):
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="test-token"))
    captured = _capture_channel(adapter)
    original = adapter._send_exec_approval_prompt

    async def send(prompt):
        result = await original(prompt)
        sent.append(captured["content"])
        return result
    adapter._send_exec_approval_prompt = send
    return adapter


class _Plain:
    """No buttons: the typed ``/approve`` prompt."""

    def __init__(self, sent: list[str]) -> None:
        self.sent = sent

    def pause_typing_for_chat(self, _chat): ...

    async def send(self, _chat, text, **_kw):
        self.sent.append(text)
        return SimpleNamespace(success=True, message_id="1")


@pytest.fixture
def ask(tmp_path, monkeypatch):
    """Run a terminal command, show its request in a chat, deny it, and return the card."""
    home = tmp_path / ".hermes"
    home.mkdir()
    for name, value in {"HERMES_HOME": home, "TERMINAL_ENV": "local", "TERMINAL_CWD": tmp_path, "HERMES_EXEC_ASK": "1"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr("approval.context._get_approval_mode", lambda: "manual")
    set_current_session_key(KEY)

    def run(chat, command: str) -> str:
        from tools.terminal_tool import terminal_tool
        sent: list[str] = []
        turn = object.__new__(TurnRunner)
        turn._approval_owner = None
        turn._ctx = SimpleNamespace(_status_adapter=chat(sent), _status_chat_id="12345", _status_thread_metadata=None,
                                    session_key=KEY, source=SimpleNamespace(chat_id="12345", platform="telegram"))

        def schedule(coro, _label):
            result = asyncio.run(coro)
            return SimpleNamespace(result=lambda timeout=None: result)
        turn._schedule, turn._close_native_stream_boundary = schedule, lambda _why: None

        def notify(data):
            turn._approval_notify_sync(data)
            gate.resolve_gateway_approval(KEY, "deny", request_id=data["request_id"])
        gate.register_gateway_notify(KEY, notify)
        result = json.loads(terminal_tool(command, task_id="delete-callout", workdir=str(tmp_path)))
        assert result["status"] == "blocked"
        return sent[-1]
    yield run
    gate.unregister_gateway_notify(KEY)
    set_current_session_key("")


LONG = "\n".join([
    "set -u", *(f"echo 'step {i}: nothing to see here, only a long script'" for i in range(12)),
    "cd work", "rm -rf build \\", "  /srv/fake/cache", "find logs -name '*.tmp' -delete",
    "for d in a b; do rm -rf \"$d\"; done", "rm -rf \"$SCRATCH/x\"", "echo done"])


@pytest.mark.parametrize(("chat", "bold", "code"), [
    (_telegram, "<b>Deletes:</b>", "<code>{}</code>"),
    (_discord, "**Deletes:**", "`{}`"),
    (_Plain, "**Deletes:**", "`{}`"),
], ids=["telegram", "discord", "text"])
def test_every_path_is_named_above_a_long_command(ask, tmp_path, chat, bold, code):
    (tmp_path / "work").mkdir()
    card = ask(chat, LONG)
    work = tmp_path.resolve() / "work"
    callout, _, rest = card.partition("set -u")
    assert rest and bold in callout
    for path in (work / "build", "/srv/fake/cache", work / "logs", work / "a", work / "b"):
        assert f"• {code.format(path)}" in callout
    assert f"• {code.format('$SCRATCH/x')} — unresolved" in callout
    assert callout.count("unresolved") == 1 and "only what find matches" in callout


def test_a_variable_an_earlier_command_exported_is_filled_in(ask, tmp_path):
    from tools.terminal_tool import terminal_tool
    terminal_tool("export STAGE=/srv/fake/stage", task_id="delete-callout", workdir=str(tmp_path))
    assert "• <code>/srv/fake/stage/x</code>\n" in ask(_telegram, "rm -rf \"$STAGE/x\"")


def test_a_search_for_the_text_says_no_delete(ask):
    card = ask(_telegram, "grep -rn 'rm -rf' docs | head")
    assert "<b>No delete found.</b> The flagged text is only in <code>grep</code>." in card.partition("<pre>")[0]


def test_another_flagged_command_has_no_callout(ask):
    card = ask(_telegram, "chmod -R 777 work")
    assert "🗑️" not in card and "chmod -R 777 work" in card


def test_markup_in_a_path_is_text(ask):
    card = ask(_telegram, "rm -rf '/srv/<b>&x'")
    assert "• <code>/srv/&lt;b&gt;&amp;x</code>" in card


@pytest.mark.parametrize("make", [_telegram, _discord], ids=["telegram", "discord"])
def test_more_deletes_than_fit_are_counted_and_the_card_keeps_to_its_cap(make):
    adapter = make([])
    summary = DeleteSummary(tuple(Target(f"/srv/{'deep/' * 12}{i}", True) for i in range(200)))
    text, truncated = render_exec_approval(adapter, "rm -rf x\n" * 900, "recursive delete", False, True, summary)
    assert adapter.message_len_fn(text) <= adapter._EA_CARD_CAP and truncated
    shown = text.count("• ") - 1
    assert shown > 5 and f"{200 - shown} more" in text
    assert "it will NOT run" in text and "recursive delete" in text


@pytest.mark.parametrize("length", range(1000, 2200, 50))
def test_the_callout_never_costs_the_choice_to_approve(length):
    """A chat whose ``send`` cuts long text: what could be approved without the callout still can be."""
    adapter = SimpleNamespace(splits_long_messages=False, max_message_length_for_chat=lambda _chat: 2000,
                              message_len_fn_for_chat=lambda _chat: len)
    summary = DeleteSummary(tuple(Target(f"/srv/{'deep/' * 8}{i}", True) for i in range(10)))
    plain, named = (approval_text_prompt(adapter, "1", KEY, None, "rm -rf " + "x" * length, "recursive delete", "/", deletes=deletes)
                    for deletes in (None, summary))
    assert ("/approve" in named) == ("/approve" in plain)
    assert len(named) <= 2000 and ("Deletes:" in named or len(plain) > 1800)
