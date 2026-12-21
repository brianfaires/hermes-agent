"""ElevenLabs speaking speed (fork-owned): the ``voice_settings`` a request needs to change only its speed."""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Optional

logger = logging.getLogger("tools.tts_tool")  # log-record parity with the origin module

_ELEVENLABS_SETTING_KEYS = ("stability", "similarity_boost", "style", "use_speaker_boost")
_ELEVENLABS_SETTINGS_TTL_S = 600.0  # dashboard edits to a voice reach speed-adjusted requests within this
_ELEVENLABS_SETTINGS_FAILURE_TTL_S = 60.0
# Keyed by (API key digest, base_url, voice_id): one process serves many profiles, and each profile's
# key may belong to another account (or lack Voices: Read).
_elevenlabs_settings_cache: dict[tuple[str, str, str], tuple[float, Optional[dict[str, Any]]]] = {}


def _elevenlabs_stored_settings(client: Any, cache_key: tuple[str, str, str]) -> Optional[dict[str, Any]]:
    """The voice's stored settings (known keys only), cached per account and voice for 10 minutes;
    ``None`` when unreadable (e.g. a key without Voices: Read) or empty, remembered for a minute so
    streamed sentences don't each wait on (and warn about) the same failing read."""
    voice_id = cache_key[-1]
    hit = _elevenlabs_settings_cache.get(cache_key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < (_ELEVENLABS_SETTINGS_TTL_S if hit[1] is not None
                                            else _ELEVENLABS_SETTINGS_FAILURE_TTL_S):
        return hit[1]
    try:
        stored = client.voices.get_settings(voice_id, request_options={"timeout_in_seconds": 5}).model_dump()
        settings = {key: stored[key] for key in _ELEVENLABS_SETTING_KEYS if stored.get(key) is not None} or None
    except Exception as exc:
        logger.warning("ElevenLabs: could not read voice %s settings (%s); speaking at its stored speed",
                       voice_id, exc, exc_info=True)
        settings = None
    _elevenlabs_settings_cache[cache_key] = (now, settings)
    return settings


def _elevenlabs_voice_settings_kwargs(client: Any, api_key: str, voice_id: str, el_config: dict[str, Any],
                                      tts_config: dict[str, Any]) -> dict[str, Any]:
    """``voice_settings`` kwarg for ElevenLabs ``convert``: speed (0.7-1.2) from the per-call speed,
    else ``tts.elevenlabs.speed``, else ``tts.speed``. Empty when unset, blank, unparseable or 1.0.
    ElevenLabs applies a request's voice_settings in place of the voice's stored settings, so the
    stored ones are read and only the speed changes; without them nothing is sent (a speed-only
    payload would reset the voice)."""
    from speech.synthesis.providers import _clamped_number  # providers imports this module
    speed = None
    for candidate in (tts_config.get("_call_speed"), el_config.get("speed"), tts_config.get("speed")):
        if candidate is not None and candidate != "":
            speed = _clamped_number(candidate, float, 0.7, 1.2)
            if speed is not None:
                break
    if speed is None or speed == 1.0:
        return {}
    account = hashlib.sha256(api_key.encode()).hexdigest()
    stored = _elevenlabs_stored_settings(client, (account, el_config.get("base_url") or "", voice_id))
    return {} if stored is None else {"voice_settings": {**stored, "speed": speed}}
