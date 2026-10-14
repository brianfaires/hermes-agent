"""Profile-local broker selection; all accounts and responses are synthetic."""
import json
from pathlib import Path

from hermes_constants import set_hermes_home_override, reset_hermes_home_override
from hermes_cli.plugins import PluginManager
from plugins.google_workspace_broker import plugin


def test_broker_selection_follows_active_profile_not_process_environment(tmp_path, monkeypatch):
    plugin_dir = Path(plugin.__file__).parent
    manifest = PluginManager()._parse_manifest(plugin_dir / "plugin.yaml", plugin_dir, "bundled", "")
    assert manifest is not None
    homes = [tmp_path / name for name in ("alpha", "beta", "unconfigured")]
    paths = [tmp_path / "alpha-socket.json", tmp_path / "beta-socket.json"]
    for index, home in enumerate(homes):
        home.mkdir()
        config = {} if index == 2 else {"plugins": {"entries": {
            manifest.key: {"settings": {"socket_config_path": str(paths[index])}}
        }}}
        (home / "config.yaml").write_text(json.dumps(config))
    monkeypatch.setenv("GOOGLE_WORKSPACE_BROKER_CONFIG", str(paths[0]))
    seen = []

    class FakeClient:
        def call(self, operation, params):
            return {"account": str(seen[-1])}

    def from_config(path):
        seen.append(Path(path))
        return FakeClient()

    monkeypatch.setattr(plugin.BrokerClient, "from_config_file", from_config)
    handler = plugin._handler({"gmail.search_messages"})
    for index, home in enumerate(homes):
        token = set_hermes_home_override(home)
        try:
            result = json.loads(handler({"operation": "gmail.search_messages"}))
            if index < 2:
                assert result == {"account": str(paths[index])}
                assert plugin._available()
            else:
                assert "error" in result
                assert not plugin._available()
        finally:
            reset_hermes_home_override(token)
    assert seen == [paths[0], paths[0], paths[1], paths[1]]
