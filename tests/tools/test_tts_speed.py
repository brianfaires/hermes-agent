"""Tests for TTS speed configuration across providers."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in (
        "OPENAI_API_KEY",
        "MINIMAX_API_KEY",
        "MINIMAX_GROUP_ID",
        "HERMES_SESSION_PLATFORM",
    ):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Edge TTS speed
# ---------------------------------------------------------------------------

class TestEdgeTtsSpeed:
    def _run(self, tts_config, tmp_path):
        mock_comm = MagicMock()
        mock_comm.save = AsyncMock()
        mock_edge = MagicMock()
        mock_edge.Communicate = MagicMock(return_value=mock_comm)

        with patch("tools.tts_tool._import_edge_tts", return_value=mock_edge):
            from tools.tts_tool import _generate_edge_tts
            asyncio.run(_generate_edge_tts("Hello", str(tmp_path / "out.mp3"), tts_config))
        return mock_edge.Communicate

    def test_default_no_rate_kwarg(self, tmp_path):
        """No speed config => no rate kwarg passed to Communicate."""
        comm_cls = self._run({}, tmp_path)
        kwargs = comm_cls.call_args[1]
        assert "rate" not in kwargs


    def test_speed_exactly_one_no_rate(self, tmp_path):
        """Explicit speed=1.0 should not pass rate kwarg."""
        comm_cls = self._run({"speed": 1.0}, tmp_path)
        kwargs = comm_cls.call_args[1]
        assert "rate" not in kwargs


# ---------------------------------------------------------------------------
# ElevenLabs speed
# ---------------------------------------------------------------------------

class TestElevenLabsSpeed:
    @pytest.fixture(autouse=True)
    def _fresh_settings_cache(self, monkeypatch):
        from speech.synthesis import elevenlabs_speed
        elevenlabs_speed._elevenlabs_settings_cache.clear()
        monkeypatch.setattr("tools.tts_tool._resolve_provider_key", lambda env_var, provider_id: "k")
        yield
        elevenlabs_speed._elevenlabs_settings_cache.clear()

    @staticmethod
    def _client(mock_import, stored):
        client = mock_import.return_value.return_value
        client.voices.get_settings.return_value.model_dump.return_value = stored
        client.text_to_speech.convert.side_effect = lambda **kw: iter([b"audio"])
        client.text_to_speech.convert_as_stream.side_effect = lambda **kw: iter([b"audio"])
        return client

    def _kwargs(self, tts_config, tmp_path, stored=None):
        from tools import tts_tool

        with patch.object(tts_tool, "_import_elevenlabs") as mock_import:
            client = self._client(mock_import, stored or {"stability": 0.5})
            tts_tool._generate_elevenlabs("hi", str(tmp_path / "out.mp3"), tts_config)
            return client.text_to_speech.convert.call_args.kwargs

    def test_speed_keeps_the_voices_stored_settings(self, tmp_path):
        stored = {"stability": 0.3, "similarity_boost": 0.8, "style": None, "use_speaker_boost": True, "speed": 1.0,
                  "unknown_field": "x"}
        kw = self._kwargs({"elevenlabs": {"speed": 1.1}}, tmp_path, stored)
        assert kw["voice_settings"] == {"stability": 0.3, "similarity_boost": 0.8, "use_speaker_boost": True,
                                        "speed": 1.1}

    def test_unreadable_stored_settings_send_no_voice_settings(self, tmp_path):
        from tools import tts_tool

        with patch.object(tts_tool, "_import_elevenlabs") as mock_import:
            client = self._client(mock_import, {})
            client.voices.get_settings.side_effect = RuntimeError("offline")
            tts_tool._generate_elevenlabs("hi", str(tmp_path / "out.mp3"), {"elevenlabs": {"speed": 1.1}})
            # A speed-only payload would reset the voice: keep the voice, lose only the speed.
            assert "voice_settings" not in client.text_to_speech.convert.call_args.kwargs

    def test_failed_settings_read_is_remembered_briefly(self, tmp_path):
        from tools import tts_tool

        with patch.object(tts_tool, "_import_elevenlabs") as mock_import:
            client = self._client(mock_import, {})
            client.voices.get_settings.side_effect = RuntimeError("401")
            for _ in range(3):
                tts_tool._generate_elevenlabs("hi", str(tmp_path / "out.mp3"), {"elevenlabs": {"speed": 1.1}})
            assert client.voices.get_settings.call_count == 1

    def test_stored_settings_are_reread_after_ten_minutes(self, tmp_path, monkeypatch):
        from speech.synthesis import elevenlabs_speed
        from tools import tts_tool

        now = [1000.0]
        monkeypatch.setattr(elevenlabs_speed.time, "monotonic", lambda: now[0])
        with patch.object(tts_tool, "_import_elevenlabs") as mock_import:
            client = self._client(mock_import, {"stability": 0.5})
            for step in (0.0, 599.0, 2.0):
                now[0] += step
                tts_tool._generate_elevenlabs("hi", str(tmp_path / "out.mp3"), {"elevenlabs": {"speed": 1.1}})
            assert client.voices.get_settings.call_count == 2

    def test_settings_are_cached_per_account_not_per_voice(self, tmp_path, monkeypatch):
        """One process serves many profiles: another key's read (or failure) must not stand in."""
        from tools import tts_tool

        with patch.object(tts_tool, "_import_elevenlabs") as mock_import:
            client = self._client(mock_import, {})
            client.voices.get_settings.side_effect = [RuntimeError("401"), MagicMock(**{
                "model_dump.return_value": {"stability": 0.9}})]
            sent = []
            for key in ("key-without-voices-read", "other-profile-key"):
                monkeypatch.setattr("tools.tts_tool._resolve_provider_key", lambda env_var, provider_id, k=key: k)
                tts_tool._generate_elevenlabs("hi", str(tmp_path / "out.mp3"), {"elevenlabs": {"speed": 1.1}})
                sent.append(client.text_to_speech.convert.call_args.kwargs.get("voice_settings"))
            assert sent == [None, {"stability": 0.9, "speed": 1.1}]

    def test_empty_stored_settings_send_nothing(self, tmp_path):
        kw = self._kwargs({"elevenlabs": {"speed": 1.1}}, tmp_path, {"stability": None, "speed": 1.0})
        assert "voice_settings" not in kw

    def test_unparseable_section_speed_falls_back_to_global(self, tmp_path):
        assert self._kwargs({"speed": 0.9, "elevenlabs": {"speed": "fast"}}, tmp_path)["voice_settings"] == {"stability": 0.5, "speed": 0.9}

    def test_per_call_speed_beats_the_elevenlabs_section(self, tmp_path):
        from tools.tts_tool import _apply_call_overrides
        cfg, _ = _apply_call_overrides({"provider": "elevenlabs", "elevenlabs": {"speed": 1.1}}, 0.8)
        assert self._kwargs(cfg, tmp_path)["voice_settings"] == {"stability": 0.5, "speed": 0.8}

    def test_blank_elevenlabs_speed_string_falls_back_to_global(self, tmp_path):
        assert self._kwargs({"speed": 0.9, "elevenlabs": {"speed": ""}}, tmp_path)["voice_settings"] == {"stability": 0.5, "speed": 0.9}

    def test_null_elevenlabs_speed_falls_back_to_global(self, tmp_path):
        kw = self._kwargs({"speed": 0.9, "elevenlabs": {"speed": None}}, tmp_path)
        assert kw["voice_settings"] == {"stability": 0.5, "speed": 0.9}

    @pytest.mark.parametrize("cfg, expected", [
        ({"elevenlabs": {"speed": 1.1}}, 1.1),
        ({"elevenlabs": {"speed": 1.11}}, 1.11),
        ({"speed": 0.9}, 0.9),
        ({"speed": 0.9, "elevenlabs": {"speed": 1.05}}, 1.05),
        ({"elevenlabs": {"speed": 5}}, 1.2),
        ({"elevenlabs": {"speed": 0.1}}, 0.7),
    ])
    def test_speed_sent(self, cfg, expected, tmp_path):
        assert self._kwargs(cfg, tmp_path)["voice_settings"] == {"stability": 0.5, "speed": expected}

    @pytest.mark.parametrize("cfg", [{}, {"elevenlabs": {"speed": 1.0}}, {"elevenlabs": {"speed": "fast"}},
                                     {"elevenlabs": {"speed": ""}}, {"speed": ""}])
    def test_speed_omitted(self, cfg, tmp_path):
        assert "voice_settings" not in self._kwargs(cfg, tmp_path)

    def test_streamer_passes_voice_settings(self):
        from speech.synthesis import streaming

        with patch("tools.tts_tool._import_elevenlabs") as mock_import:
            client = self._client(mock_import, {"stability": 0.4})
            client.text_to_speech.convert_as_stream.side_effect = lambda **kw: iter([b"pcm"])
            streamer = streaming.ElevenLabsStreamer({}, {"speed": 1.1})
            assert list(streamer.stream("hi")) == [b"pcm"]
            assert list(streamer.stream("again")) == [b"pcm"]
            assert client.text_to_speech.convert_as_stream.call_args.kwargs["voice_settings"] == {"stability": 0.4, "speed": 1.1}
            assert client.voices.get_settings.call_count == 1  # once per voice, not per sentence

    def test_streamer_uses_global_speed(self):
        from speech.synthesis import streaming

        with patch("tools.tts_tool._import_elevenlabs") as mock_import:
            client = self._client(mock_import, {"stability": 0.4})
            assert list(streaming.ElevenLabsStreamer({"speed": 0.9}, {}).stream("hi")) == [b"audio"]
            assert client.text_to_speech.convert_as_stream.call_args.kwargs["voice_settings"] == {"stability": 0.4, "speed": 0.9}


# ---------------------------------------------------------------------------
# OpenAI TTS speed
# ---------------------------------------------------------------------------

class TestOpenaiTtsSpeed:
    def _run(self, tts_config, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        mock_response = MagicMock()
        mock_client = MagicMock()
        mock_client.audio.speech.create.return_value = mock_response
        mock_cls = MagicMock(return_value=mock_client)

        with patch("tools.tts_tool._import_openai_client", return_value=mock_cls), \
             patch("speech.synthesis.openai_compatible._resolve_openai_audio_client_config",
                   return_value=("test-key", None, False)):
            from tools.tts_tool import _generate_openai_tts
            _generate_openai_tts("Hello", str(tmp_path / "out.mp3"), tts_config)
        return mock_client.audio.speech.create

    def test_default_no_speed_kwarg(self, tmp_path, monkeypatch):
        """No speed config => no speed kwarg in create call."""
        create = self._run({}, tmp_path, monkeypatch)
        kwargs = create.call_args[1]
        assert "speed" not in kwargs


    def test_speed_clamped_high(self, tmp_path, monkeypatch):
        """Speed above 4.0 is clamped to 4.0."""
        create = self._run({"speed": 10.0}, tmp_path, monkeypatch)
        kwargs = create.call_args[1]
        assert kwargs["speed"] == 4.0


# ---------------------------------------------------------------------------
# OpenAI TTS language (lang_code for OpenAI-compatible endpoints)
# ---------------------------------------------------------------------------

class TestOpenaiTtsLangCode:
    def _run(self, tts_config, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        mock_response = MagicMock()
        mock_client = MagicMock()
        mock_client.audio.speech.create.return_value = mock_response
        mock_cls = MagicMock(return_value=mock_client)

        with patch("tools.tts_tool._import_openai_client", return_value=mock_cls), \
             patch("speech.synthesis.openai_compatible._resolve_openai_audio_client_config",
                   return_value=("test-key", None, False)):
            from tools.tts_tool import _generate_openai_tts
            _generate_openai_tts("Hola", str(tmp_path / "out.mp3"), tts_config)
        return mock_client.audio.speech.create

    def test_default_no_extra_body(self, tmp_path, monkeypatch):
        """No language config => no extra_body kwarg in create call."""
        create = self._run({}, tmp_path, monkeypatch)
        kwargs = create.call_args[1]
        assert "extra_body" not in kwargs


    def test_language_coexists_with_speed(self, tmp_path, monkeypatch):
        """language and speed are forwarded independently."""
        create = self._run({"openai": {"language": "es", "speed": 2.0}},
                           tmp_path, monkeypatch)
        kwargs = create.call_args[1]
        assert kwargs["extra_body"] == {"lang_code": "es"}
        assert kwargs["speed"] == 2.0

    def test_consent_attestation_merges_into_extra_body(self, tmp_path, monkeypatch):
        """tts.openai.consent_attestation rides in the JSON body next to lang_code (#99775):
        OpenAI-compatible servers 400 ``consent_required`` on cloned voices without it."""
        create = self._run({"openai": {"language": "es", "consent_attestation": "I have consent"}},
                           tmp_path, monkeypatch)
        assert create.call_args[1]["extra_body"] == {
            "lang_code": "es", "consent_attestation": "I have consent"}


# ---------------------------------------------------------------------------
# MiniMax TTS (t2a_v2 endpoint: nested voice_setting/audio_setting,
# JSON response with hex-encoded audio.  Falls back to the legacy
# text_to_speech endpoint shape when the base_url points at it.)
# ---------------------------------------------------------------------------


def _hex_response(payload_audio: bytes = b"\x00\x01\x02\x03"):
    """Build a mock response shaped like a successful t2a_v2 reply."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.headers = {"Content-Type": "application/json"}
    mock_response.json.return_value = {
        "data": {"audio": payload_audio.hex(), "status": 2},
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }
    return mock_response


class TestMinimaxTtsT2aV2:
    """Default path: base_url contains 't2a_v2'."""

    def _run(self, tts_config, tmp_path, monkeypatch, response=None):
        monkeypatch.setenv("MINIMAX_API_KEY", "test-key")
        resp = response if response is not None else _hex_response()
        with patch("requests.post", return_value=resp) as mock_post:
            from tools.tts_tool import _generate_minimax_tts
            output = _generate_minimax_tts("Hello", str(tmp_path / "out.mp3"), tts_config)
        return mock_post, output

    def test_nested_payload(self, tmp_path, monkeypatch):
        """Default endpoint uses nested voice_setting / audio_setting."""
        mock_post, _ = self._run({}, tmp_path, monkeypatch)
        payload = mock_post.call_args[1]["json"]
        assert payload["text"] == "Hello"
        assert "voice_setting" in payload
        assert payload["voice_setting"]["voice_id"]
        assert "audio_setting" in payload
        assert payload["audio_setting"]["format"] == "mp3"
        # Don't send flat top-level voice_id alongside nested voice_setting.
        assert "voice_id" not in payload

    def test_decodes_hex_audio(self, tmp_path, monkeypatch):
        """t2a_v2 hex-encoded audio is decoded and written verbatim."""
        _, output = self._run({}, tmp_path, monkeypatch)
        with open(output, "rb") as f:
            assert f.read() == b"\x00\x01\x02\x03"


    def test_api_error_raises(self, tmp_path, monkeypatch):
        """Non-zero base_resp.status_code surfaces as RuntimeError."""
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"Content-Type": "application/json"}
        resp.json.return_value = {
            "data": {"audio": "", "status": 1},
            "base_resp": {"status_code": 2013, "status_msg": "invalid voice"},
        }
        with pytest.raises(RuntimeError, match="2013"):
            self._run({}, tmp_path, monkeypatch, response=resp)


class TestMinimaxTtsLegacyTextToSpeech:
    """Legacy path: caller pins base_url to the old text_to_speech endpoint."""

    LEGACY_URL = "https://api.minimax.chat/v1/text_to_speech"

    def _run(self, tts_config, tmp_path, monkeypatch):
        monkeypatch.setenv("MINIMAX_API_KEY", "test-key")
        cfg = dict(tts_config)
        cfg.setdefault("minimax", {})["base_url"] = self.LEGACY_URL
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "audio/mpeg"}
        mock_response.content = b"\x00\x01\x02\x03"
        with patch("requests.post", return_value=mock_response) as mock_post:
            from tools.tts_tool import _generate_minimax_tts
            output = _generate_minimax_tts("Hello", str(tmp_path / "out.mp3"), cfg)
        return mock_post, output

    def test_flat_payload(self, tmp_path, monkeypatch):
        """Legacy endpoint keeps the flat {model, text, voice_id} shape."""
        mock_post, _ = self._run({}, tmp_path, monkeypatch)
        payload = mock_post.call_args[1]["json"]
        assert "voice_id" in payload
        assert "voice_setting" not in payload
        assert "audio_setting" not in payload

    def test_writes_raw_audio(self, tmp_path, monkeypatch):
        """Legacy endpoint returns raw bytes written directly to file."""
        _, output = self._run({}, tmp_path, monkeypatch)
        with open(output, "rb") as f:
            assert f.read() == b"\x00\x01\x02\x03"


# ---------------------------------------------------------------------------
# Tool-level speed parameter (text_to_speech_tool speed injection)
# ---------------------------------------------------------------------------

class TestToolLevelSpeed:
    """Verify that the speed parameter on text_to_speech_tool injects into config."""

    def test_speed_injected_into_config(self, tmp_path, monkeypatch):
        """When speed is passed to the tool, it overrides config speed."""
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        mock_response = MagicMock()
        mock_client = MagicMock()
        mock_client.audio.speech.create.return_value = mock_response
        mock_cls = MagicMock(return_value=mock_client)

        with patch("tools.tts_tool._import_openai_client", return_value=mock_cls), \
             patch("speech.synthesis.openai_compatible._resolve_openai_audio_client_config",
                   return_value=("test-key", None, False)), \
             patch("tools.tts_tool._load_tts_config", return_value={"provider": "openai", "openai": {}}), \
             patch("tools.tts_tool._get_provider", return_value="openai"), \
             patch("tools.tts_tool._resolve_command_provider_config", return_value=None), \
             patch("tools.tts_tool._resolve_max_text_length", return_value=4096), \
             patch("tools.tts_tool._generate_openai_tts") as mock_gen, \
             patch("gateway.session_context.get_session_env", return_value=""):
            from tools.tts_tool import text_to_speech_tool
            text_to_speech_tool("Hello", str(tmp_path / "out.mp3"), speed=0.7)

        # Verify the tts_config passed to the generator has speed=0.7
        call_args = mock_gen.call_args
        config_passed = call_args[0][2]  # (text, output_path, tts_config)
        assert config_passed["speed"] == 0.7

    def test_speed_clamped_range(self, tmp_path, monkeypatch):
        """Speed values outside 0.25-4.0 are clamped."""
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")

        with patch("tools.tts_tool._load_tts_config", return_value={"provider": "openai", "openai": {}}), \
             patch("tools.tts_tool._get_provider", return_value="openai"), \
             patch("tools.tts_tool._resolve_command_provider_config", return_value=None), \
             patch("tools.tts_tool._resolve_max_text_length", return_value=4096), \
             patch("tools.tts_tool._generate_openai_tts") as mock_gen, \
             patch("gateway.session_context.get_session_env", return_value=""):
            from tools.tts_tool import text_to_speech_tool
            text_to_speech_tool("Hello", str(tmp_path / "out.mp3"), speed=10.0)

        config_passed = mock_gen.call_args[0][2]
        assert config_passed["speed"] == 4.0

    def test_no_speed_preserves_config(self, tmp_path, monkeypatch):
        """When speed is None, config is not mutated."""
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        original_config = {"provider": "openai", "openai": {}, "speed": 1.5}

        with patch("tools.tts_tool._load_tts_config", return_value=original_config), \
             patch("tools.tts_tool._get_provider", return_value="openai"), \
             patch("tools.tts_tool._resolve_command_provider_config", return_value=None), \
             patch("tools.tts_tool._resolve_max_text_length", return_value=4096), \
             patch("tools.tts_tool._generate_openai_tts") as mock_gen, \
             patch("gateway.session_context.get_session_env", return_value=""):
            from tools.tts_tool import text_to_speech_tool
            text_to_speech_tool("Hello", str(tmp_path / "out.mp3"), speed=None)

        config_passed = mock_gen.call_args[0][2]
        assert config_passed.get("speed") == 1.5  # original config preserved
        assert original_config.get("speed") == 1.5  # original not mutated
