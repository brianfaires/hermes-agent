"""A protected-file request on Telegram: the diff picture with its buttons, else the text diff (fork).

Real turn runner, approval queue and Telegram adapter; only the bot and Chromium are replaced.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import diff_html
from approval import gate
from approval.file_changes import FileChange, text_diff
from approval.gateway_wait import _ApprovalEntry
from gateway.config import PlatformConfig
from gateway.platforms.base import SendResult
from plugins.platforms.telegram.adapter import TelegramAdapter

KEY = "agent:main:telegram:dm:1"
PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\x04\x38\0\0\x01\0"
SMALL = (FileChange("/home/u/.hermes/SOUL.md", "Be brief.\n", "Be very brief.\n"),)
LONG = (FileChange("/home/u/AGENTS.md", "", "".join(f"Rule {i}.\n" for i in range(12))),)


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(diff_html, "render", lambda *_a, **_k: diff_html.DiffPage("<html>page</html>", PNG, 256))
    monkeypatch.setattr(f"{TelegramAdapter.__module__}.InlineKeyboardButton",
                        lambda label, callback_data: SimpleNamespace(text=label, callback_data=callback_data))
    monkeypatch.setattr(f"{TelegramAdapter.__module__}.InlineKeyboardMarkup",
                        lambda rows: SimpleNamespace(inline_keyboard=rows))
    made = TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra={}))
    made._app, made._bot = MagicMock(), AsyncMock()
    for name, number in (("send_photo", 50), ("send_document", 51), ("send_message", 52)):
        getattr(made._bot, name).return_value = SimpleNamespace(message_id=number, chat_id=12345)
    yield made
    gate._gateway_queues.pop(KEY, None)


def _ask(adapter, changes):
    from gateway.run_turn_runner import TurnRunner

    entry = _ApprovalEntry({"command": f"<write to {changes[0].path}>\n\n{text_diff(changes, changes[0].path)}",
                            "description": "Write to protected agent-instruction file(s): SOUL.md. These files steer",
                            "allow_permanent": False, "allow_session": False, "timeout_s": 300})
    entry.changes = changes
    gate._gateway_queues[KEY] = [entry]
    runner = object.__new__(TurnRunner)
    runner._approval_owner = None
    runner._ctx = SimpleNamespace(_status_adapter=adapter, _status_chat_id="12345", _status_thread_metadata=None,
                                  session_key=KEY, source=SimpleNamespace(chat_id="12345", platform="telegram"))

    def schedule(coro, _label):
        result = asyncio.run(coro)
        return SimpleNamespace(result=lambda timeout=None: result)

    runner._schedule = schedule
    runner._close_native_stream_boundary = lambda _why: None
    runner._approval_notify_sync(dict(entry.data))
    return entry


def _buttons(call):
    return [b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


def test_a_small_change_is_one_picture_with_the_buttons(adapter):
    entry = _ask(adapter, SMALL)
    (photo,) = adapter._bot.send_photo.call_args_list
    assert photo.kwargs["photo"] == PNG and "<code>/home/u/.hermes/SOUL.md</code>" in photo.kwargs["caption"]
    assert [data.split(":")[1] for data in _buttons(photo)] == ["once", "deny"]
    assert "disable_notification" not in photo.kwargs
    adapter._bot.send_document.assert_not_called()
    adapter._bot.send_message.assert_not_called()
    assert entry.card_deny_only is False


def test_a_longer_change_is_followed_by_its_page(adapter):
    _ask(adapter, LONG)
    (page,) = adapter._bot.send_document.call_args_list
    assert page.kwargs["document"] == b"<html>page</html>" and page.kwargs["filename"].endswith(".html")
    assert page.kwargs.get("reply_markup") is None and adapter._bot.send_photo.call_count == 1


def test_a_change_that_cannot_be_drawn_is_a_text_file_with_the_buttons(adapter, monkeypatch):
    def unavailable(*_a, **_k):
        raise diff_html.Unavailable("no Chromium")
    monkeypatch.setattr(diff_html, "render", unavailable)
    monkeypatch.setattr("agent.diff_media._drawable", lambda _changes: False)
    _ask(adapter, SMALL)
    (sent,) = adapter._bot.send_document.call_args_list
    assert b"-Be brief.\n+Be very brief.\n" in sent.kwargs["document"] and len(_buttons(sent)) == 2


def test_a_refused_picture_falls_back_to_the_text_diff(adapter):
    from telegram.error import BadRequest
    adapter._bot.send_photo.side_effect = BadRequest("PHOTO_INVALID_DIMENSIONS")
    entry = _ask(adapter, SMALL)
    (card,) = adapter._bot.send_message.call_args_list
    assert "-Be brief.\n+Be very brief." in card.kwargs["text"] and len(_buttons(card)) == 2
    assert entry.card_deny_only is False and len(adapter._approval_state) == 1


def test_another_chat_gets_the_text_diff():
    asked = []

    class _Other:
        def pause_typing_for_chat(self, _chat): ...

        async def send_exec_approval(self, **kw):
            asked.append(kw["command"])
            return SendResult(success=True, message_id="1")

    _ask(_Other(), SMALL)
    gate._gateway_queues.pop(KEY, None)
    assert asked and asked[0].endswith("-Be brief.\n+Be very brief.")


@pytest.mark.asyncio
async def test_a_tap_answers_the_request_and_keeps_the_picture(adapter, monkeypatch):
    entry = await asyncio.to_thread(_ask, adapter, SMALL)
    monkeypatch.setattr(adapter, "_callback_authorized", AsyncMock(return_value=True))
    data = _buttons(adapter._bot.send_photo.call_args)[0]
    message = SimpleNamespace(message_id=50, chat_id=12345, chat=SimpleNamespace(type="private"), text_html=None,
                              message_thread_id=None, caption_html=adapter._bot.send_photo.call_args.kwargs["caption"])
    query = AsyncMock(data=data, message=message, from_user=SimpleNamespace(id=1, first_name="Brian"),
                      inline_message_id=None)
    await adapter._handle_callback_query(SimpleNamespace(callback_query=query), MagicMock())
    assert entry.result == "once"
    edited = query.edit_message_caption.call_args.kwargs
    assert "Brian" in edited["caption"] and "SOUL.md" in edited["caption"] and edited["reply_markup"] is None
    query.edit_message_text.assert_not_called()


def test_an_unanswered_card_says_so_and_loses_its_buttons(adapter):
    entry = _ask(adapter, SMALL)
    entry.settle("timeout")
    closed = adapter._bot.edit_message_caption.call_args.kwargs
    assert closed["message_id"] == 50 and closed["reply_markup"] is None and "SOUL.md" in closed["caption"]
    adapter._bot.send_message.assert_not_called()
