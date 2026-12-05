"""Telegram spellings reach the shared fleet operation through existing access gates."""

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from hermes_cli.commands import resolve_command
from hermes_cli.commands_platforms import telegram_bot_commands
from tests.gateway.test_slash_access_dispatch import _make_runner
pytest_plugins = ("tests.hermes_cli.test_fast_all",)


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["fast-all", "fast_all"])
@pytest.mark.parametrize("action", ["on", "off"])
async def test_telegram_menu_and_dispatch(fleet, spelling, action):
    _, paths, _ = fleet
    assert "fast_all" in dict(telegram_bot_commands(include_plugins=False))
    runner = _make_runner(platform=Platform.TELEGRAM)
    source = SessionSource(platform=Platform.TELEGRAM, user_id="owner", chat_id="c1", chat_type="dm")
    event = MessageEvent(text=f"/{spelling} {action}", source=source, message_id="m1")
    result = await runner._handle_message(event)
    assert result == f"fast-mode: {action}\n(for all profiles and codex)", result
    tier = "fast" if action == "on" else "normal"
    assert all(f'service_tier: "{tier}"' in p.read_text() for p in paths)
    busy = await runner._dispatch_busy_slash_command(event, resolve_command(spelling), "key", source)
    assert "(for all profiles and codex)" not in busy
    assert runner._busy_slash_route(resolve_command(spelling)) == runner._busy_slash_route(resolve_command("fast"))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["preflight", "partial"])
async def test_gateway_failure_does_not_claim_all_targets_succeeded(fleet, monkeypatch, boundary):
    from hermes_cli.config_backend import write_config_key

    root, paths, server = fleet
    if boundary == "preflight":
        server.path.unlink()
    else:
        def fail_one(path, key, value):
            if path == paths[1]:
                raise RuntimeError("fixture writer failure")
            write_config_key(path, key, value)

        monkeypatch.setattr("hermes_cli.fast_all.write_config_key", fail_one)
    runner = _make_runner(platform=Platform.TELEGRAM)
    source = SessionSource(platform=Platform.TELEGRAM, user_id="owner", chat_id="c1", chat_type="dm")
    event = MessageEvent(text="/fast_all on", source=source, message_id="m1")
    result = await runner._handle_message(event)
    assert isinstance(result, str)
    assert "fast-mode:" not in result
    assert "(for all profiles and codex)" not in result
    assert not server.writes and not (root / "fast-all.json").exists()
    if boundary == "preflight":
        assert "preflight failed" in result
        assert all('service_tier: "normal"' in p.read_text() for p in paths)
    else:
        assert "FAILED at ang" in result and "partial" in result
        assert 'service_tier: "fast"' in paths[0].read_text()
        assert all('service_tier: "normal"' in p.read_text() for p in paths[1:])


@pytest.mark.asyncio
async def test_existing_admin_gate_refuses_fast_all(fleet):
    assert resolve_command("fast_all") is not None
    root, paths, server = fleet
    before = [p.read_bytes() for p in paths]
    runner = _make_runner(platform=Platform.TELEGRAM, platform_extra={"allow_admin_from": ["owner"]})
    source = SessionSource(platform=Platform.TELEGRAM, user_id="other", chat_id="c1", chat_type="dm")
    event = MessageEvent(text="/fast_all on", source=source, message_id="m1")
    result = await runner._handle_message(event)
    assert "admin" in result.lower(), result
    assert [p.read_bytes() for p in paths] == before
    assert not server.writes and not (root / "fast-all.json").exists()
