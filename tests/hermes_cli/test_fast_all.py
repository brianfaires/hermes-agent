"""Fleet defaults change through native writers, with no session mutation."""

import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli.fast_all import dispatch_fast_all


FORMATTED = '''# Subscription route must remain unchanged.
model:
  provider: "openai-codex"  # subscription only
  default: 'gpt-5.5'
agent:
  # Requested tier; unrelated effort stays pinned.
  service_tier: "normal"
  reasoning_effort: "high"
plugins:
  enabled:
    - "sentinel"  # keep list indentation
'''


class FakeCodex:
    """Native config RPC boundary; no app-server or account access."""

    def __init__(self, path):
        self.path = path
        self.config = {"service_tier": None, "features": {"fast_mode": False},
                       "model": "subscription-sentinel", "model_reasoning_effort": "high"}
        self.version = "v1"
        self.writes = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def initialize(self, **kwargs):
        return {}

    def request(self, method, params):
        if method == "config/read":
            assert params == {"includeLayers": True}
            return {"config": copy.deepcopy(self.config), "origins": {}, "layers": [
                {"name": {"type": "user", "file": str(self.path)},
                 "version": self.version, "config": copy.deepcopy(self.config), "disabledReason": None}]}
        assert method == "config/batchWrite"
        assert params["filePath"] == str(self.path)
        assert params["expectedVersion"] == self.version
        assert all(edit["mergeStrategy"] == "replace" for edit in params["edits"])
        self.writes.append(params)
        edits = {edit["keyPath"]: edit["value"] for edit in params["edits"]}
        assert set(edits) == {"service_tier", "features.fast_mode"}
        self.config["service_tier"] = edits["service_tier"]
        self.config["features"]["fast_mode"] = edits["features.fast_mode"]
        self.version += "x"
        return {"status": "ok", "version": self.version, "filePath": str(self.path)}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    paths = [root / "config.yaml"]
    for name in ("ang", "ops", "rook"):
        path = root / "profiles" / name / "config.yaml"
        path.parent.mkdir(parents=True)
        paths.append(path)
    for path in paths:
        path.write_text(FORMATTED)
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    codex_path = codex_home / "config.toml"
    codex_path.write_text('# Native transport owns this file.\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    server = FakeCodex(codex_path)
    monkeypatch.setattr("hermes_cli.fast_all.CodexAppServerClient", lambda **kwargs: server)
    monkeypatch.setattr("hermes_cli.fast_all.locate_command", lambda name: SimpleNamespace(command=("/fixture/codex",)))
    return root, paths, server


@pytest.mark.parametrize("position", range(4))
def test_unrelated_edit_before_native_reread_is_preserved(fleet, monkeypatch, position):
    from utils import files

    root, paths, _ = fleet
    native_load = files._roundtrip_load
    injected = False

    def load(path):
        nonlocal injected
        if path == paths[position] and not injected:
            injected = True
            path.write_text(path.read_text().replace("'gpt-5.5'", "'new-model'"))
        return native_load(path)

    monkeypatch.setattr(files, "_roundtrip_load", load)
    result = dispatch_fast_all("on")
    assert injected
    assert paths[position].read_text() == FORMATTED.replace("'gpt-5.5'", "'new-model'").replace(
        'service_tier: "normal"', 'service_tier: "fast"')
    assert "complete: on" in result, result
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": True}


def test_toggle_persists_exact_scalars_and_codex_settings(fleet):
    root, paths, server = fleet
    result = dispatch_fast_all("")
    assert "complete" in result.lower(), result
    for path in paths:
        assert path.read_text() == FORMATTED.replace('service_tier: "normal"', 'service_tier: "fast"')
    assert server.config == {"service_tier": "fast", "features": {"fast_mode": True},
                             "model": "subscription-sentinel", "model_reasoning_effort": "high"}
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": True}
    assert all(f"{name}:" in result for name in ("default", "ang", "ops", "rook"))
    assert "features.fast_mode" in result and "service_tier" in result
    assert "explicit/frozen" in result
    result = dispatch_fast_all("")
    assert "complete" in result.lower(), result
    assert all(path.read_text() == FORMATTED for path in paths)
    assert server.config["service_tier"] is None
    assert server.config["features"]["fast_mode"] is False
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": False}


@pytest.mark.parametrize("last,unanimous,expected", [
    (None, False, True), (True, False, False), (False, False, True),
    (True, True, True),
])
def test_mixed_uses_last_record_but_unanimous_live_values_win(fleet, last, unanimous, expected):
    root, paths, server = fleet
    if last is not None:
        (root / "fast-all.json").write_text(json.dumps({"last_fast": last}))
    if not unanimous:
        paths[1].write_text(FORMATTED.replace('"normal"', '"fast"'))
    result = dispatch_fast_all("")
    assert "complete" in result, result
    assert json.loads((root / "fast-all.json").read_text())["last_fast"] is expected
    assert server.config["features"]["fast_mode"] is expected


@pytest.mark.parametrize("problem", ["indentation", "inline-comment", "corrupt-record", "typed-record",
                                     "missing-codex", "missing-profile", "typed-tier", "typed-feature"])
def test_preflight_refuses_without_changing_any_target(fleet, problem):
    root, paths, server = fleet

    def missing_profile():
        paths[-1].unlink()
        (paths[-1].parent / "SOUL.md").write_text("Still a real profile")

    problems = {
        "indentation": lambda: paths[-1].write_text(FORMATTED.replace("\n  ", "\n    ")),
        "inline-comment": lambda: paths[-1].write_text(FORMATTED.replace('service_tier: "normal"', 'service_tier: "normal"  # tier')),
        "corrupt-record": lambda: (root / "fast-all.json").write_text("{"),
        "typed-record": lambda: (root / "fast-all.json").write_text('{"last_fast": "false"}'),
        "missing-codex": server.path.unlink,
        "missing-profile": missing_profile,
        "typed-tier": lambda: paths[-1].write_text(FORMATTED.replace('"normal"', "42")),
        "typed-feature": lambda: server.config["features"].update(fast_mode="false"),
    }
    problems[problem]()
    before = {p: p.read_bytes() for p in paths if p.exists()}
    record = root / "fast-all.json"
    record_before = record.read_bytes() if record.exists() else None
    result = dispatch_fast_all("")
    assert "preflight failed" in result, result
    if problem in {"indentation", "inline-comment"}:
        assert "unsupported formatting" in result
    assert {p: p.read_bytes() for p in paths if p.exists()} == before
    assert not server.writes
    assert (record.read_bytes() if record.exists() else None) == record_before


def test_writer_failure_reports_partial_without_advancing_record(fleet, monkeypatch):
    from hermes_cli.config_backend import write_config_key

    root, paths, server = fleet
    (root / "fast-all.json").write_text('{"last_fast": false}')

    def fail_one(path, key, value):
        if path == paths[1]:
            raise RuntimeError("fixture writer failure")
        write_config_key(path, key, value)

    monkeypatch.setattr("hermes_cli.fast_all.write_config_key", fail_one)
    result = dispatch_fast_all("")
    assert "FAILED at ang" in result and "partial" in result, result
    assert all(f"{name}:" in result for name in ("default", "ang", "ops", "rook", "Codex"))
    assert "not attempted" in result
    assert 'service_tier: "fast"' in paths[0].read_text()
    assert all(p.read_text() == FORMATTED for p in paths[1:])
    assert not server.writes
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": False}


def test_status_is_read_only_and_explicit_on_is_idempotent(fleet):
    root, paths, server = fleet
    result = dispatch_fast_all("status")
    assert "service_tier=None, features.fast_mode=False" in result
    assert not server.writes and not (root / "fast-all.json").exists()
    assert all(p.read_text() == FORMATTED for p in paths)
    assert "complete: on" in dispatch_fast_all("on")
    assert "complete: on" in dispatch_fast_all("on")
    assert "complete: off" in dispatch_fast_all("off")


def test_codex_settings_are_reported_independently_and_mismatch_is_mixed(fleet):
    root, _, server = fleet
    server.config["service_tier"] = "fast"
    result = dispatch_fast_all("")
    assert "complete: on" in result, result
    assert "service_tier='fast', features.fast_mode=False -> service_tier='fast', features.fast_mode=True" in result
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": True}


@pytest.mark.parametrize("command", ["/fast-all on", "/fast_all on"])
def test_cli_dispatch_preserves_session_overrides(fleet, capsys, command):
    from cli import HermesCLI

    _, paths, _ = fleet
    cli = object.__new__(HermesCLI)
    cli._slash_metrics_surface = None
    cli.config = {}
    cli.service_tier = "cold"
    cli.agent = SimpleNamespace(service_tier="cold")
    assert cli.process_command(command) is True
    assert "complete: on" in capsys.readouterr().out
    assert all('service_tier: "fast"' in p.read_text() for p in paths)
    assert cli.service_tier == cli.agent.service_tier == "cold"


def test_unanimous_fast_overrides_stale_off_record(fleet):
    root, paths, server = fleet
    for path in paths:
        path.write_text(FORMATTED.replace('"normal"', '"fast"'))
    server.config.update(service_tier="fast", features={"fast_mode": True})
    (root / "fast-all.json").write_text('{"last_fast": false}')
    assert "complete: off" in dispatch_fast_all("")
    assert all(p.read_text() == FORMATTED for p in paths)


def test_concurrent_toggles_serialize_the_entire_read_apply_record_cycle(fleet):
    root, paths, server = fleet
    ready = threading.Barrier(2)

    def toggle():
        ready.wait(timeout=10)
        return dispatch_fast_all("")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(toggle), pool.submit(toggle)
        results = [first.result(timeout=30), second.result(timeout=30)]
    assert all("complete" in result for result in results), results
    assert all(p.read_text() == FORMATTED for p in paths)
    assert server.config["service_tier"] is None
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": False}


@pytest.mark.parametrize("failure", ["version-conflict", "readback"])
def test_codex_failure_does_not_claim_fleet_completion(fleet, monkeypatch, failure):
    root, paths, server = fleet
    native_request = server.request

    def request(method, params):
        if method == "config/batchWrite" and failure == "version-conflict":
            raise RuntimeError("native expectedVersion conflict")
        response = native_request(method, params)
        if method == "config/batchWrite" and failure == "readback":
            server.config["features"]["fast_mode"] = False
        return response

    monkeypatch.setattr(server, "request", request)
    result = dispatch_fast_all("on")
    assert "FAILED at Codex" in result, result
    assert "partial" in result and "unverified" in result
    assert all('service_tier: "fast"' in p.read_text() for p in paths)
    assert not (root / "fast-all.json").exists()


def test_named_caller_discovers_all_live_profiles_without_resurrecting_tombstones(fleet, monkeypatch):
    from hermes_constants import profile_tombstone_path

    root, paths, _ = fleet
    marker = profile_tombstone_path(paths[-1].parent)
    marker.parent.mkdir()
    marker.write_text("deleted")
    monkeypatch.setenv("HERMES_HOME", str(paths[1].parent))
    result = dispatch_fast_all("on")
    assert "complete" in result and "rook:" not in result, result
    assert all('service_tier: "fast"' in p.read_text() for p in paths[:-1])
    assert paths[-1].read_text() == FORMATTED
    assert (root / "fast-all.json").exists()
    assert not (paths[1].parent / "fast-all.json").exists()


def test_native_failure_does_not_expose_private_exception_text(fleet, monkeypatch):
    def private_error(*args):
        raise RuntimeError("private-config-sentinel")

    monkeypatch.setattr("hermes_cli.fast_all.write_config_key", private_error)
    result = dispatch_fast_all("on")
    assert "FAILED at default" in result
    assert "private-config-sentinel" not in result


def test_record_failure_never_claims_unchanged_or_complete(fleet, monkeypatch):
    from utils import atomic_json_write

    root, _, _ = fleet

    def published_then_failed(path, value):
        atomic_json_write(path, value)
        raise OSError("fixture fsync acknowledgement lost")

    monkeypatch.setattr("hermes_cli.fast_all.atomic_json_write", published_then_failed)
    result = dispatch_fast_all("on")
    assert "FAILED at fast-all.json" in result
    assert "record state unverified" in result and "record not advanced" not in result
    assert "complete:" not in result
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": True}


@pytest.mark.parametrize("problem", ["roster", "lock", "backend", "locked-key"])
def test_native_preflight_boundaries_refuse_without_writes(fleet, monkeypatch, problem):
    from hermes_cli.config_backend import get_config_backend

    root, paths, server = fleet
    if problem == "roster":
        iterdir = Path.iterdir

        def denied(path):
            if path == root / "profiles":
                raise PermissionError("fixture roster denied")
            return iterdir(path)

        monkeypatch.setattr(Path, "iterdir", denied)
    elif problem == "lock":
        def denied_lock(*args, **kwargs):
            raise TimeoutError("fixture lock denied")

        monkeypatch.setattr("hermes_cli.fast_all._FileLock", denied_lock)
    elif problem == "backend":
        monkeypatch.setattr(get_config_backend(), "supports_file_tooling", lambda: False)
    else:
        monkeypatch.setattr(get_config_backend(), "locked", lambda *args: "fixture-policy")
    result = dispatch_fast_all("on")
    assert "preflight failed" in result, result
    assert all(p.read_text() == FORMATTED for p in paths)
    assert not server.writes and not (root / "fast-all.json").exists()


def test_codex_rereads_version_before_keyed_publication(fleet, monkeypatch):
    import hermes_cli.fast_all as feature

    root, _, server = fleet
    native_write = feature.write_config_key

    def write(path, key, value):
        native_write(path, key, value)
        server.config["model"] = "concurrent-model"
        server.version += "edit"

    monkeypatch.setattr(feature, "write_config_key", write)
    result = dispatch_fast_all("on")
    assert "complete: on" in result, result
    assert server.config["model"] == "concurrent-model"
    assert json.loads((root / "fast-all.json").read_text()) == {"last_fast": True}


def test_final_readback_failure_does_not_advance_record(fleet, monkeypatch):
    root, paths, server = fleet
    native_request = server.request

    def request(method, params):
        response = native_request(method, params)
        if method == "config/batchWrite":
            paths[0].write_text(FORMATTED)
        return response

    monkeypatch.setattr(server, "request", request)
    result = dispatch_fast_all("on")
    assert "FAILED at final readback" in result, result
    assert "complete:" not in result
    assert not (root / "fast-all.json").exists()


def test_slack_native_fast_all_keeps_usage_and_profile_fallback(monkeypatch):
    from hermes_cli import commands_platforms

    monkeypatch.setattr(commands_platforms, "_iter_plugin_command_entries", lambda: iter(()))
    names = {name for name, _, _ in commands_platforms.slack_native_slashes()}
    assert {"hermes", "fast-all", "usage"} <= names
    assert len(names) <= commands_platforms._SLACK_MAX_SLASH_COMMANDS
    assert "profile" not in names
    mapping = commands_platforms.slack_subcommand_map()
    for name in ("fast-all", "fast_all", "profile"):
        assert mapping[name] == f"/{name}"


def test_unavailable_native_codex_backend_fails_before_profile_writes(fleet, monkeypatch):
    root, paths, server = fleet

    def unavailable(method, params):
        raise RuntimeError("native config/read unavailable")

    monkeypatch.setattr(server, "request", unavailable)
    result = dispatch_fast_all("on")
    assert "preflight failed" in result and "RuntimeError" in result
    assert all(p.read_text() == FORMATTED for p in paths)
    assert not server.writes and not (root / "fast-all.json").exists()
