"""Spoken commands: the profile's ``voice/commands.toml`` alias catalog, its exact-phrase rewrite on
the real Discord voice receive path, the single-approval guard for a spoken /approve or /deny, and
``/voice repeat`` returning the session's last assistant reply."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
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


# The live profile catalogs' shape: a commented header, one ``[stt_aliases]`` table, multiline
# arrays with trailing commas, slash commands with arguments, a plain prompt as a target, versioned
# and spelled-out model names, and the approval / repeat targets. The phrases are stand-ins.
_LIVE_SHAPE = """\
# Spoken Discord phrase aliases. Loaded at gateway startup.
[stt_aliases]
"/new" = [
  "reset session",
  "fresh session",
]
"/stop" = [
  "stop",
  "hold on",
]
"/model sol" = [
  "load sol",
  "switch to soul",
]
"/model opus" = [
  "load opus 5.5",
  "load opus five point five",
]
"/reasoning xhigh" = [
  "reasoning extra high",
]
"/voice repeat" = [
  "say that again",
  "repeat that",
]
"/voice leave" = [
  "hang up",
]
"/approve" = [
  "approve",
  "approved",
]
"/deny" = [
  "deny",
  "denied",
]
"What's my next task? Keep it short." = [
  "what's next",
]
"""


@pytest.mark.parametrize("spoken,expected", [
    ("Fresh session.", "/new"),
    ("Hold on!", "/stop"),
    ("Switch to Soul.", "/model sol"),
    ("load Opus 5.5", "/model opus"),
    ("Load opus five point five.", "/model opus"),
    ("Reasoning extra high.", "/reasoning xhigh"),
    ("Say that again?", "/voice repeat"),
    ("Hang up.", "/voice leave"),
    ("Approved.", "/approve"),
    ("Deny", "/deny"),
    ("What's next?", "What's my next task? Keep it short."),
    ("approve the deploy", "approve the deploy"),
])
def test_live_catalog_shape_parses_and_rewrites(home, caplog, spoken, expected):
    _write(home, _LIVE_SHAPE)
    with caplog.at_level(logging.WARNING):
        aliases = load_stt_aliases()
    assert not caplog.records
    assert len(aliases) == 17
    assert rewrite_stt_alias(aliases, spoken) == expected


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
         patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": transcript}):
        await adapter._process_voice_input(1, 42, b"\x00" * 9600, None)
    callback.assert_awaited_once_with(guild_id=1, user_id=42, transcript=delivered)


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1",
                         user_name="tester", chat_type="dm")


def _event(text: str, kind: MessageType) -> MessageEvent:
    return MessageEvent(text=text, source=_source(), message_id="m1", message_type=kind)


def _runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._background_tasks = set()
    runner._session_db = None
    runner._is_user_authorized = lambda _source: True
    return runner


@pytest.fixture
def approvals():
    from approval import gate
    from approval.gateway_wait import _ApprovalEntry

    def queue(runner, *commands):
        entries = [_ApprovalEntry({"command": c}) for c in commands]
        gate._gateway_queues[runner._session_key_for_source(_source())] = list(entries)
        return entries

    gate._gateway_queues.clear()
    yield queue
    gate._gateway_queues.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,handler", [("/approve", "_handle_approve_command"),
                                             ("/deny", "_handle_deny_command")])
async def test_spoken_answer_with_several_pending_resolves_nothing(approvals, command, handler):
    runner = _runner()
    first, second = approvals(runner, "rm -rf build", "git push --force")

    reply = await getattr(runner, handler)(_event(command, MessageType.VOICE))

    assert "2" in reply and "/approve" in reply
    assert not first.event.is_set() and not second.event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("command,handler,result", [("/approve", "_handle_approve_command", "once"),
                                                    ("/deny", "_handle_deny_command", "deny")])
async def test_spoken_answer_with_one_pending_resolves_it(approvals, command, handler, result):
    runner = _runner()
    (only,) = approvals(runner, "rm -rf build")

    event = _event(command, MessageType.VOICE)
    event.spoken_approval_id = only.data["request_id"]  # stamped by the call when it was said
    await getattr(runner, handler)(event)

    assert only.event.is_set() and only.result == result


@pytest.mark.asyncio
async def test_typed_answer_with_several_pending_still_takes_the_oldest(approvals):
    runner = _runner()
    first, second = approvals(runner, "rm -rf build", "git push --force")

    await runner._handle_approve_command(_event("/approve", MessageType.TEXT))

    assert first.event.is_set() and not second.event.is_set()


def _repeat_runner(history):
    runner = _runner()
    runner.session_store.get_or_create_session.return_value = SimpleNamespace(session_id="s1")
    runner.session_store.load_transcript.return_value = history
    return runner


@pytest.mark.asyncio
async def test_voice_repeat_returns_the_last_assistant_reply():
    runner = _repeat_runner([
        {"role": "user", "content": "what's the weather"},
        {"role": "assistant", "content": "Sunny and 70."},
        {"role": "user", "content": "and tomorrow"},
        {"role": "assistant", "content": [{"type": "text", "text": "Rain tomorrow."}]},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "assistant", "content": "Background task finished.", "display_kind": "notification"},
    ])

    assert await runner._handle_voice_command(_event("/voice repeat", MessageType.VOICE)) == "Rain tomorrow."


@pytest.mark.asyncio
async def test_voice_repeat_without_a_reply_says_so():
    from agent.i18n import t

    runner = _repeat_runner([{"role": "user", "content": "hello"}])

    assert await runner._handle_voice_command(_event("/voice repeat", MessageType.VOICE)) == t(
        "gateway.voice.repeat_none")


@pytest.mark.asyncio
async def test_voice_repeat_with_an_unreadable_history_says_so():
    from gateway.session_transcript import TranscriptReadError
    from gateway.slash_commands_status import history_unreadable

    runner = _repeat_runner([])
    runner.session_store.load_transcript.side_effect = TranscriptReadError("corrupt")

    assert await runner._handle_voice_command(_event("/voice repeat", MessageType.VOICE)) == history_unreadable()
