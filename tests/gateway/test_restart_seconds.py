"""Explicit restart budgets at the slash-command boundary."""
from unittest.mock import MagicMock

import pytest

import gateway.run as gateway_run
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


@pytest.mark.asyncio
@pytest.mark.parametrize("arg, expected", [
    ("", None), ("12", 12), ("0", 0), ("3601", 3600),
    ("9" * 5000, 3600), ("0" * 5000 + "12", 12),
    ("-1", "usage"), ("1.5", "usage"), ("1 2", "usage"),
    ("+1", "usage"), ("١", "usage"), ("no", "usage"),
])
async def test_restart_arguments_before_side_effects(tmp_path, monkeypatch, arg, expected):
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner, _ = make_restart_runner()
    runner.request_restart = MagicMock(return_value=True)
    event = MessageEvent(text=f"/restart {arg}", message_type=MessageType.TEXT,
                         source=make_restart_source(), platform_update_id=123)
    reply = await runner._handle_restart_command(event)
    if expected == "usage":
        assert "Usage: /restart [seconds]" in str(reply)
        assert not runner.request_restart.called
        assert not list(tmp_path.glob(".restart*"))
    else:
        assert runner.request_restart.call_args.kwargs.get("drain_timeout") == expected
        assert (tmp_path / ".restart_notify.json").exists()
        assert (tmp_path / ".restart_last_processed.json").exists()
