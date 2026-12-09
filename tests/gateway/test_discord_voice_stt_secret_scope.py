"""Voice-channel STT runs under the capturing bot's profile secret scope.

The VC listen loop runs outside any turn: a plugin autojoin listener (or a timeout task) spawns
it, so nothing has bound a profile scope. Under multiplexing an STT provider's credential read
(``get_env_value("ELEVENLABS_STT_BASE_URL")`` via ``get_secret``) then raised
``UnscopedSecretError`` in the ``asyncio.to_thread`` worker and every utterance was dropped.
The runner now hands each adapter its OWNER profile's scope for that hop. Real runner, real
profile homes and ``.env`` files, real secret-scope reads inside the worker thread.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent.secret_scope import UnscopedSecretError, set_multiplex_active
from gateway.config import PlatformConfig, load_gateway_config
from gateway.run import GatewayRunner
from plugins.platforms.discord.adapter import DiscordAdapter

_KEY = "ELEVENLABS_STT_BASE_URL"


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


def _adapter(owner: str | None) -> DiscordAdapter:
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token="fake"))
    adapter._owner_profile = owner
    return adapter


async def _utterance(adapter: DiscordAdapter) -> tuple[AsyncMock, list]:
    """One utterance through the real ``_process_voice_input``; STT reads the provider's secret
    the way ``_transcribe_elevenlabs`` does, in the ``to_thread`` worker."""
    seen: list = []

    def transcribe(_path):
        from hermes_cli.config import get_env_value
        try:
            seen.append(get_env_value(_KEY))
        except UnscopedSecretError as exc:
            seen.append(exc)
            raise
        return {"success": True, "transcript": "what broke on the ingest box"}

    callback = adapter._voice_input_callback = AsyncMock()
    with patch("plugins.platforms.discord.adapter.VoiceReceiver.pcm_to_wav"), \
         patch("tools.transcription_tools.transcribe_audio", side_effect=transcribe):
        await adapter._process_voice_input(1, 42, b"\x00" * 9600, None)
    return callback, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expected", [
    (None, "https://launch.invalid/stt"),   # primary adapter: the launch (default) profile
    ("b2", "https://b2.invalid/stt"),       # secondary bot: its own profile, never the launch's
])
async def test_vc_stt_reads_the_capturing_bots_profile_secrets(runner, owner, expected):
    adapter = _adapter(owner)
    runner._bind_voice_input_callback(adapter)

    callback, seen = await _utterance(adapter)

    assert seen == [expected]
    callback.assert_awaited_once_with(guild_id=1, user_id=42, transcript="what broke on the ingest box")


@pytest.mark.asyncio
async def test_unbound_receive_path_still_fails_closed(runner):
    """Without the runner's scope the read must raise, not fall back to ``os.environ``."""
    adapter = _adapter("b2")

    callback, seen = await _utterance(adapter)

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

    callback, seen = await _utterance(adapter)

    assert len(seen) == 1 and isinstance(seen[0], UnscopedSecretError)
    callback.assert_not_awaited()
