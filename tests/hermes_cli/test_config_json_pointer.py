"""``hermes config set/get/unset`` with JSON Pointer keys and list appends.

A key starting with ``/`` is an RFC 6901 JSON Pointer, translated to the dotted key the commands
already take, so pointer writes share every guard, the config lock and the atomic write. A trailing
``-`` segment on ``set`` appends to a list (creating it when absent).
"""

import argparse
import os
from unittest.mock import patch

import pytest
import hermes_yaml as yaml

from hermes_cli.config import _set_nested, config_command
from hermes_cli.config_json_pointer import json_pointer_to_config_key


@pytest.fixture(autouse=True)
def home(tmp_path):
    (tmp_path / ".env").touch()
    with patch.dict(os.environ, {"HERMES_HOME": str(tmp_path)}):
        os.environ.pop("HERMES_MANAGED_DIR", None)
        yield tmp_path


def _write(home, text):
    (home / "config.yaml").write_text(text)


def _read(home):
    return yaml.safe_load((home / "config.yaml").read_text()) or {}


def _run(command, key, value=None):
    args = argparse.Namespace(config_command=command, key=key, value=value, force=False, json=False, raw=False)
    config_command(args)


@pytest.mark.parametrize("pointer, key", [
    ("/model/aliases/fast", "model.aliases.fast"),
    ("/fallback_providers/0", "fallback_providers.0"),
    ("/fallback_providers/-", "fallback_providers.-"),
    ("/providers/p/models/grok-4.6", "providers.p.models.grok-4\\.6"),
    ("/a~1b/c~0d", "a/b.c~d"),
    ("/a/~01", "a.~1"),  # ~0 decodes after ~1, so ~01 is a literal "~1"
])
def test_pointer_translation(pointer, key):
    assert json_pointer_to_config_key(pointer) == key


@pytest.mark.parametrize("pointer", ["/", "/a//b", "/a/", "/a/~2", "/a/b~", "/a/k\\/b"])
def test_invalid_pointer_is_refused_without_writing(home, pointer, capsys):
    _write(home, "keep: 1\n")
    with pytest.raises(SystemExit):
        _run("set", pointer, "x")
    assert "Invalid JSON Pointer" in capsys.readouterr().err
    assert _read(home) == {"keep": 1}


def test_map_create_mutate_and_remove_through_pointer(home):
    _write(home, "model:\n  default: openai/gpt-4\n")

    _run("set", "/model/aliases", '{"stable": "openai/gpt-4"}')
    _run("set", "/model/aliases/fast", "openai/gpt-5")
    _run("set", "/model/aliases/stable", "openai/gpt-4.1")
    assert _read(home)["model"]["aliases"] == {"stable": "openai/gpt-4.1", "fast": "openai/gpt-5"}

    _run("unset", "/model/aliases/stable")
    assert _read(home)["model"] == {"default": "openai/gpt-4", "aliases": {"fast": "openai/gpt-5"}}


def test_list_create_append_mutate_and_remove_through_pointer(home):
    _run("set", "/fallback_providers/-", '{"provider": "alpha", "model": "m1"}')
    assert _read(home)["fallback_providers"] == [{"provider": "alpha", "model": "m1"}]

    _run("set", "/fallback_providers/-", '{"provider": "beta", "model": "m2"}')
    _run("set", "/fallback_providers/0/model", "m9")
    assert _read(home)["fallback_providers"] == [
        {"provider": "alpha", "model": "m9"}, {"provider": "beta", "model": "m2"}]

    _run("unset", "/fallback_providers/0")
    assert _read(home)["fallback_providers"] == [{"provider": "beta", "model": "m2"}]


def test_dotted_append_matches_pointer_append(home):
    _write(home, "plugins:\n  enabled:\n  - a\n")
    _run("set", "plugins.enabled.-", "b")
    assert _read(home)["plugins"]["enabled"] == ["a", "b"]


def test_append_echo_names_the_real_index(home, capsys):
    _write(home, "fallback_providers:\n- provider: alpha\n")
    _run("set", "/fallback_providers/-", '{"provider": "beta"}')
    assert "fallback_providers.1" in capsys.readouterr().out


def test_get_reads_a_pointer(home, capsys):
    _write(home, "model:\n  aliases:\n    release/1: provider/model\n")
    _run("get", "/model/aliases/release~11")
    assert capsys.readouterr().out.strip() == "provider/model"


def test_pointer_segment_with_a_dot_is_one_key(home):
    _run("set", "/model/aliases/gpt-5.1", "openai/gpt-5.1")
    assert _read(home)["model"]["aliases"] == {"gpt-5.1": "openai/gpt-5.1"}


def test_out_of_range_index_is_refused_without_writing(home, capsys):
    original = "fallback_providers:\n- provider: alpha\n"
    _write(home, original)
    with pytest.raises(SystemExit):
        _run("set", "/fallback_providers/5", '{"provider": "beta"}')
    assert "out of range" in capsys.readouterr().err
    assert (home / "config.yaml").read_text() == original


def test_append_to_a_scalar_is_refused(home, capsys):
    _write(home, "custom_key: text\n")
    with pytest.raises(SystemExit):
        _run("set", "/custom_key/-", "x")
    assert "not a list" in capsys.readouterr().err
    assert _read(home) == {"custom_key": "text"}


def test_unset_missing_list_index_reports_not_set(home, capsys):
    _write(home, "fallback_providers: []\n")
    with pytest.raises(SystemExit):
        _run("unset", "/fallback_providers/0")
    assert "not set" in capsys.readouterr().err


def test_set_nested_list_index_rules():
    config = {"items": ["a"]}
    _set_nested(config, "items.1", "b")  # next slot appends
    _set_nested(config, "items.0", "z")  # existing slot replaces
    assert config == {"items": ["z", "b"]}
    for bad in ("items.3", "items.-1", "items.01", "items.x.y"):
        with pytest.raises(ValueError):
            _set_nested(config, bad, "q")
    assert config == {"items": ["z", "b"]}


@pytest.fixture
def managed(home, tmp_path, monkeypatch):
    managed_dir = tmp_path / "managed"
    managed_dir.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
    from hermes_cli import managed_scope

    def pin(text):
        (managed_dir / "config.yaml").write_text(text)
        managed_scope.invalidate_managed_cache()

    yield pin
    managed_scope.invalidate_managed_cache()


@pytest.mark.parametrize("pinned, key, value", [
    ("model:\n  default: managed/model\n", "/model/default", "user/override"),
    ("model:\n  aliases:\n    a.b: managed/model\n", "/model/aliases/a.b", "user/override"),
    ("fallback_providers:\n- provider: admin\n", "/fallback_providers/-", '{"provider": "user"}'),
    ("fallback_providers:\n- provider: admin\n", "fallback_providers.-", '{"provider": "user"}'),
])
def test_managed_key_refuses_pointer_and_append_writes(home, managed, pinned, key, value):
    managed(pinned)
    with pytest.raises(SystemExit):
        _run("set", key, value)
    assert not (home / "config.yaml").exists()


def test_managed_list_refuses_append_to_an_existing_user_list(home, managed):
    managed("fallback_providers:\n- provider: admin\n")
    original = "fallback_providers:\n- provider: mine\n"
    _write(home, original)
    with pytest.raises(SystemExit):
        _run("set", "/fallback_providers/-", '{"provider": "user"}')
    assert (home / "config.yaml").read_text() == original


@pytest.mark.parametrize("key", ["OPENAI_API_KEY.-", "/OPENAI_API_KEY/-", "PATH.-", "/HERMES_YOLO_MODE/-"])
def test_append_to_an_environment_variable_is_refused(home, key, capsys):
    with pytest.raises(SystemExit):
        _run("set", key, "plain-fake-value")
    assert "environment variable" in capsys.readouterr().err
    assert not (home / "config.yaml").exists()
    assert (home / ".env").read_text() == ""


@pytest.mark.parametrize("key, kind", [("/terminal/backend/-", "str"), ("/agent/-", "mapping")])
def test_append_where_the_schema_wants_no_list_is_refused(home, key, kind, capsys):
    with pytest.raises(SystemExit):
        _run("set", key, "x")
    assert f"takes a {kind}, not a list" in capsys.readouterr().err
    assert not (home / "config.yaml").exists()


def test_append_to_a_mapping_keeps_dash_as_a_key(home):
    _write(home, "model:\n  aliases:\n    fast: a/b\n")
    _run("set", "/model/aliases/-", "c/d")
    assert _read(home)["model"]["aliases"] == {"fast": "a/b", "-": "c/d"}
