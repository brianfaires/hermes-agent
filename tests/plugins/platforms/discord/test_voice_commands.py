"""Spoken command aliases: the profile's ``voice/commands.toml`` catalog, exact-phrase matching,
and the rewrite on the real Discord voice receive path (``_process_voice_input``)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice_commands import (
    build_alias_table, load_stt_aliases, normalize_phrase, rewrite_stt_alias,
)

_CATALOG = """\
# Spoken Discord phrase aliases.
[stt_aliases]
"/new" = [
  "reset session",
  "new session",
]
"/stop" = ["stop", "wait"]
"/status" = ["what's your status"]
"/model opus48" = ["load opus 4.8"]
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "voice").mkdir()
    return tmp_path


def _write(home, text):
    (home / "voice" / "commands.toml").write_text(text, encoding="utf-8")


def test_catalog_loads_from_profile_home(home):
    _write(home, _CATALOG)
    aliases = load_stt_aliases()
    assert aliases["reset session"] == "/new"
    assert aliases["wait"] == "/stop"
    assert aliases["whats your status"] == "/status"
    assert aliases["load opus 4 8"] == "/model opus48"


@pytest.mark.parametrize("payload", [
    None,                                   # no catalog at all
    b"\xff\xfe\x00",                        # not UTF-8
    b"[stt_aliases\n",                      # not TOML
    b"stt_aliases = ['/new']\n",            # not a table
])
def test_broken_or_missing_catalog_yields_no_aliases(home, payload, caplog):
    if payload is not None:
        (home / "voice" / "commands.toml").write_bytes(payload)
    with caplog.at_level(logging.WARNING):
        assert load_stt_aliases() == {}
    assert (payload is None) == (not caplog.records)


def test_catalog_is_per_profile_home(tmp_path, monkeypatch):
    one, two = tmp_path / "one", tmp_path / "two"
    for home, body in ((one, "[stt_aliases]\n'/stop' = ['hold on']\n"),
                       (two, "[stt_aliases]\n'/status' = ['hold on']\n")):
        (home / "voice").mkdir(parents=True)
        (home / "voice" / "commands.toml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(one))
    assert load_stt_aliases() == {"hold on": "/stop"}
    monkeypatch.setenv("HERMES_HOME", str(two))
    assert load_stt_aliases() == {"hold on": "/status"}


@pytest.mark.parametrize("spoken,expected", [
    ("Reset session.", "/new"),
    ("  NEW   session!  ", "/new"),
    ("What's your status?", "/status"),
    ("whats your status", "/status"),
    ("Load Opus 4.8.", "/model opus48"),
    ("Wait.", "/stop"),
    # Never a prefix, suffix or fuzzy match: a destructive command needs its exact words.
    ("new session about taxes", "new session about taxes"),
    ("please reset session", "please reset session"),
    ("wait for the build to finish", "wait for the build to finish"),
    ("reset sessions", "reset sessions"),
])
def test_only_whole_utterance_matches(home, spoken, expected):
    _write(home, _CATALOG)
    assert rewrite_stt_alias(load_stt_aliases(), spoken) == expected


def test_phrase_claimed_by_two_commands_is_dropped(caplog):
    with caplog.at_level(logging.WARNING):
        aliases = build_alias_table({"/new": ["start over", "new session"], "/undo": ["Start over!"]})
    assert aliases == {"new session": "/new"}
    assert "start over" in caplog.text


def test_normalization_is_shared_by_phrase_and_transcript():
    assert normalize_phrase("Don’t stop — OK?") == normalize_phrase("dont stop ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("transcript,delivered", [
    ("Load opus 4.8.", "/model opus48"),
    ("load opus 4.8 and summarize the thread", "load opus 4.8 and summarize the thread"),
])
async def test_voice_receive_path_rewrites_before_the_gateway(home, transcript, delivered):
    _write(home, _CATALOG)
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))  # loads at startup
    callback = adapter._voice_input_callback = AsyncMock()
    with patch("plugins.platforms.discord.adapter.VoiceReceiver.pcm_to_wav"), \
         patch("tools.transcription_tools.transcribe_audio",
               return_value={"success": True, "transcript": transcript}):
        await adapter._process_voice_input(1, 42, b"\x00" * 9600, None)
    callback.assert_awaited_once_with(guild_id=1, user_id=42, transcript=delivered)
