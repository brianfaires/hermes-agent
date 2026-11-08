"""Messaging commands preserve text-mode plugin payloads (#130)."""
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner, _profile_runtime_scope
from gateway.session import SessionSource
from hermes_cli.plugins import get_plugin_manager


def install(home):
    plugin = home / 'plugins' / 'text-example'
    plugin.mkdir(parents=True)
    (plugin / 'plugin.yaml').write_text('name: text-example\nversion: 1.0.0\n')
    (plugin / '__init__.py').write_text(
        'from hermes_constants import get_hermes_home\n'
        'def capture(raw):\n'
        '    (get_hermes_home() / "captured.txt").write_text(raw)\n'
        '    return "Logged"\n'
        'def register(ctx):\n'
        '    ctx.register_command("log", capture, args_hint="<text>", argument_mode="text")\n'
        '    ctx.register_command("capture_note", capture, argument_mode="text")\n'
        '    ctx.register_command("options-example", capture, argument_mode="options")\n')
    (home / 'config.yaml').write_text('plugins:\n  enabled: [text-example]\n')
    manager = get_plugin_manager()
    manager.discover_and_load(force=True)
    assert not manager._plugins['text-example'].error


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, command", [(Platform.DISCORD, "log"), (Platform.TELEGRAM, "log@TestBot")])
async def test_gateway_preserves_text_while_options_keep_dash_repair(tmp_path, monkeypatch, platform, command):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with _profile_runtime_scope(tmp_path):
        install(tmp_path)
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig()
        source = SessionSource(platform=platform, chat_id="notes", user_id="owner", chat_type="dm")
        note = " café — note\n\n    pasted – line\nend \n"
        event = MessageEvent(text=f"/{command} " + note, source=source)
        handled, result, _ = await runner._hm_dispatch_plugin_command(event, source, event.get_command())
        assert handled and result == "Logged"
        assert (tmp_path / "captured.txt").read_text() == note
        options = MessageEvent(text="/options-example  —flag \n", source=source)
        await runner._hm_dispatch_plugin_command(options, source, options.get_command())
        assert (tmp_path / "captured.txt").read_text() == "--flag"
