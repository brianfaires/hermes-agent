"""The Telegram standalone sender carries a locked-skill request's buttons (installed PTB; only the
Bot is fake). Fork, card t_94c60fed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
pytest.importorskip("telegram", reason="python-telegram-bot not installed")

from plugins.platforms.telegram import standalone

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def test_the_buttons_ride_on_the_picture_as_its_inline_keyboard(tmp_path):
    picture = tmp_path / "p.png"
    picture.write_bytes(PNG_MAGIC + b"rest")
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=5)
    with patch("plugins.platforms.telegram.standalone._telegram_bot", return_value=bot):
        result = asyncio.run(standalone.standalone_send(
            SimpleNamespace(token="token", extra={}), "4242", "caption", media_files=[(str(picture), False)],
            buttons=[[("Approve", "sk:a:0a1b2c3d:0123456789ab"), ("Reject", "sk:r:0a1b2c3d")]]))
        assert result.get("success"), result
        markup = bot.send_photo.await_args.kwargs["reply_markup"]
        assert [[b.callback_data for b in row] for row in markup.inline_keyboard] == [
            ["sk:a:0a1b2c3d:0123456789ab", "sk:r:0a1b2c3d"]]
        two = asyncio.run(standalone.standalone_send(
            SimpleNamespace(token="token", extra={}), "4242", "c", media_files=[(str(picture), False)] * 2,
            buttons=[[("Approve", "x")]]))
    assert "error" in two and bot.send_photo.await_count == 1
