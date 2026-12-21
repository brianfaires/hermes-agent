"""Voice-channel STT runs under the capturing bot's profile secret scope.

The VC listen loop runs outside any turn. When a plugin listener or timer task spawns it from a
context with no profile scope, an STT provider's credential read (``get_env_value`` via
``get_secret``) under multiplexing raised ``UnscopedSecretError`` in the ``asyncio.to_thread``
worker and every utterance was dropped. The runner hands each adapter its OWNER profile's scope
for that hop. Real runner, real profile homes and ``.env`` files, real secret-scope reads inside
the worker thread, real listen loop.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.secret_scope import UnscopedSecretError, set_multiplex_active
from gateway.config import PlatformConfig, load_gateway_config
from gateway.run import GatewayRunner
from plugins.platforms.discord.adapter import DiscordAdapter
from plugins.platforms.discord.voice.receiver import VoiceReceiver

_KEY = "ELEVENLABS_STT_BASE_URL"
_GUILD, _USER = 1, 42
_TRANSCRIPT = "what broke on the ingest box"


@pytest.fixture
def runner(tmp_path, monkeypatch):
    launch = tmp_path / ".hermes"
    b2 = launch / "profiles" / "b2"
    b2.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.delenv(_KEY, raising=False)
    for home, url in ((launch, "https://launch.invalid/stt"), (b2, "https://b2.invalid/stt")):
        (home / "config.yaml").write_text(json.dumps({"model": {"default": "x"}}), encoding="utf-8")
        (home / ".env").write_text(f"{_KEY}={url}\n", encoding="utf-8")
    config = load_gateway_config()
    config.multiplex_profiles = True
    set_multiplex_active(True)
    try:
        yield GatewayRunner(config)
    finally:
        set_multiplex_active(False)


class _OneUtteranceReceiver:
    """One completed utterance on the first poll, then the receiver stops."""

    def __init__(self) -> None:
        self._running = True

    def check_silence(self) -> list[tuple[int, bytes]]:
        self._running = False
        return [(_USER, b"\x00" * 9600)]


def _adapter(owner: str | None) -> DiscordAdapter:
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._owner_profile = owner
    adapter._voice_text_channels = {_GUILD: 700}
    adapter._is_allowed_user = MagicMock(return_value=True)
    adapter._reset_voice_timeout = MagicMock()
    return adapter


async def _unscoped_listen(adapter: DiscordAdapter) -> tuple[AsyncMock, list]:
    """One utterance through the real listen loop, spawned the way a plugin timer task does it: from
    a context with no profile scope. STT reads the provider's secret in the ``to_thread`` worker."""
    seen: list = []

    def transcribe(_path):
        from hermes_cli.config import get_env_value
        try:
            seen.append(get_env_value(_KEY))
        except UnscopedSecretError as exc:
            seen.append(exc)
            raise
        return {"success": True, "transcript": _TRANSCRIPT}

    adapter._voice_receivers[_GUILD] = cast(VoiceReceiver, _OneUtteranceReceiver())
    callback = adapter._voice_input_callback = AsyncMock()
    with patch("plugins.platforms.discord.voice.receiver.VoiceReceiver.pcm_to_wav"), \
         patch("speech.transcription.transcriber.transcribe_audio", side_effect=transcribe):
        await contextvars.Context().run(asyncio.ensure_future, adapter._voice_listen_loop(_GUILD))
    return callback, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expected", [
    (None, "https://launch.invalid/stt"),   # primary adapter: the launch (default) profile
    ("b2", "https://b2.invalid/stt"),       # secondary bot: its own profile, never the launch's
])
async def test_vc_stt_reads_the_capturing_bots_profile_secrets(runner, owner, expected):
    adapter = _adapter(owner)
    runner._bind_voice_input_callback(adapter)

    callback, seen = await _unscoped_listen(adapter)

    assert seen == [expected]
    callback.assert_awaited_once_with(guild_id=_GUILD, user_id=_USER, transcript=_TRANSCRIPT)


@pytest.mark.asyncio
async def test_unbound_receive_path_still_fails_closed(runner):
    """Without the runner's scope the read must raise, not fall back to ``os.environ``."""
    adapter = _adapter("b2")

    callback, seen = await _unscoped_listen(adapter)

    assert len(seen) == 1 and isinstance(seen[0], UnscopedSecretError)
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_unresolvable_secondary_profile_binds_nothing(runner, monkeypatch):
    """A secondary whose home no longer resolves must not borrow the launch profile's secrets."""
    from gateway.run_adapters import UNRESOLVED_PROFILE_HOME, GatewayAdapterLifecycleMixin
    monkeypatch.setattr(GatewayAdapterLifecycleMixin, "_routed_profile_home",
                        staticmethod(MagicMock(return_value=UNRESOLVED_PROFILE_HOME)))
    adapter = _adapter("gone")
    runner._bind_voice_input_callback(adapter)

    callback, seen = await _unscoped_listen(adapter)

    assert len(seen) == 1 and isinstance(seen[0], UnscopedSecretError)
    callback.assert_not_awaited()
