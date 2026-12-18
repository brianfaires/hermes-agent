"""Defaults a fresh home's merged config serves (``hermes_cli/config_defaults.py``).

Discord call idle check-ins: after ``voice_channel_inactivity_timeout_seconds`` of silence the bot
nudges, and it leaves after ``voice_channel_inactivity_cycles`` such intervals; 300 s and 3 cycles
need no config write.
"""

from hermes_cli.config import load_config


def _home(tmp_path, monkeypatch, config_yaml=None):
    home = tmp_path / "home"
    home.mkdir()
    if config_yaml is not None:
        (home / "config.yaml").write_text(config_yaml, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def test_fresh_home_checks_in_every_five_minutes_and_leaves_after_three(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    discord = load_config()["discord"]
    assert discord["voice_channel_inactivity_timeout_seconds"] == 300
    assert discord["voice_channel_inactivity_cycles"] == 3


def test_user_cycles_override_keeps_the_default_interval(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, "discord:\n  voice_channel_inactivity_cycles: 5\n")
    discord = load_config()["discord"]
    assert discord["voice_channel_inactivity_cycles"] == 5
    assert discord["voice_channel_inactivity_timeout_seconds"] == 300
