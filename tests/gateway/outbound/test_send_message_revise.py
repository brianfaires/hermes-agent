"""``hermes send --edit`` / ``--delete``, and the sent-text index for out-of-process sends."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram.error import TelegramError

from gateway import rich_sent_store
from gateway.outbound import send
from plugins.platforms.telegram import standalone, telegram_outbound

CHAT = "8244556262"
REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def index(tmp_path, monkeypatch):
    path = tmp_path / "state" / "rich_sent_index.json"
    monkeypatch.setattr(rich_sent_store, "_store_path", lambda: str(path))
    return path


@pytest.fixture
def telegram(index, monkeypatch):
    """The real Telegram sender over a fake bot, with the config lookup and session mirror stubbed."""
    bot = SimpleNamespace(delete_message=AsyncMock(return_value=True), edit_message_text=AsyncMock(),
                          send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))
    mirrored = []
    monkeypatch.setattr(standalone, "_telegram_bot", lambda token, extra=None: bot)
    monkeypatch.setattr(send, "_resolve_tool_target", lambda target: (target, CHAT, None, None))
    monkeypatch.setattr(send, "load_gateway_config", lambda: None)
    monkeypatch.setattr(send, "_resolve_platform_config",
                        lambda name, config: (name, SimpleNamespace(token="fake", extra={}), None, None))
    monkeypatch.setattr(send, "_authorize_relay_target", lambda *a, **k: None)
    monkeypatch.setattr(send, "_plugin_standalone_sender", lambda name: (standalone.standalone_send, None))
    monkeypatch.setattr(send, "_mirror_sent_message", lambda p, c, text, t: mirrored.append(text) or True)
    return SimpleNamespace(bot=bot, mirrored=mirrored)


def test_an_out_of_process_send_is_indexed_for_later_reactions(telegram):
    with patch.object(telegram_outbound, "send_rich_standalone", AsyncMock(return_value=None)):
        result = asyncio.run(standalone._send_telegram("fake", CHAT, "**Needs you:** pick A or B."))
    assert result["message_id"] == "42"
    assert rich_sent_store.lookup(CHAT, "42") == "Needs you: pick A or B."


def test_delete_removes_the_message_and_tells_the_session(telegram):
    rich_sent_store.record(CHAT, 7, "An update is ready.")
    result = json.loads(send.revise_sent_message("telegram", "7", None))
    assert result["success"] and result["deleted"]
    telegram.bot.delete_message.assert_awaited_once_with(chat_id=int(CHAT), message_id=7)
    assert telegram.mirrored == ['[Deleted message 7 from this chat. It said: "An update is ready."]']
    assert rich_sent_store.lookup_marker(CHAT, "7", "deleted")


def test_a_refused_delete_reports_why_and_changes_nothing(telegram):
    rich_sent_store.record(CHAT, 7, "old")
    telegram.bot.delete_message.side_effect = TelegramError("Message can't be deleted for everyone")
    result = json.loads(send.revise_sent_message("telegram", "7", None))
    assert "can't be deleted" in result["error"]
    assert not telegram.mirrored
    assert rich_sent_store.lookup_marker(CHAT, "7", "deleted") is None


def test_edit_changes_the_text_in_place(telegram):
    rich_sent_store.record(CHAT, 7, "A long failure report.")
    result = json.loads(send.revise_sent_message("telegram", "7", "Fixed."))
    assert result["success"] and result["edited"]
    assert telegram.bot.edit_message_text.await_args.kwargs["message_id"] == 7
    telegram.bot.send_message.assert_not_awaited()
    assert rich_sent_store.lookup(CHAT, "7") == "Fixed."
    assert telegram.mirrored == ['[Edited message 7 in this chat. It now says: "Fixed."]']


def test_other_platforms_are_refused(telegram):
    assert "only supported for Telegram" in json.loads(send.revise_sent_message("discord", "7", None))["error"]
    telegram.bot.delete_message.assert_not_awaited()


def test_processes_writing_the_index_together_lose_nothing(index):
    code = ("import sys; from gateway import rich_sent_store as s; s._store_path = lambda: sys.argv[1]\n"
            "for i in range(25): assert s.record('c', f'{sys.argv[2]}-{i}', 'x')")
    writers = [subprocess.Popen([sys.executable, "-c", code, str(index), name], cwd=REPO) for name in "ab"]
    assert [w.wait(timeout=60) for w in writers] == [0, 0]
    assert len(json.loads(index.read_text())) == 50
