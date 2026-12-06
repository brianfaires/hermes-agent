"""Profile-local Discord voice FX settings and event phrase selection."""
from __future__ import annotations

import logging
import random
from typing import Any

from hermes_cli.config import read_raw_config

logger = logging.getLogger(__name__)
EVENTS = frozenset({"busy", "cancellation", "join", "model_switch", "restart_join", "session_resume"})


def load_voice_fx_config(extra: dict) -> dict[str, Any]:
    """Read ``discord.voice_fx`` from config.yaml (not .env; off by default) with safe defaults."""
    defaults: dict[str, Any] = {
        "enabled": False,        # master switch for the mixer subsystem
        "ambient_enabled": True, # idle "thinking" bed while tools run
        "ambient_path": "",      # optional custom loop file; "" = synthesised
        "ambient_gain": 0.18,    # idle bed loudness (0..1)
        "duck_gain": 0.06,       # ambient loudness while speech plays
        "speech_gain": 1.0,      # TTS / ack loudness
        "lead_silence_ms": 200,  # silence prepended to each clip so the
                                 # voice socket's warm-up doesn't clip the first word
        "ack_enabled": True,     # speak a short phrase before tool calls
        "ack_phrases": None,     # None = the caller's localized defaults
    }
    defaults.update({f"{event}_ack_phrases": None for event in EVENTS})
    defaults.update(event_acks_enabled=False, session_resume_user_turn_threshold=2)
    try:
        cfg = read_raw_config() or {}
        fx = ((cfg.get("discord") or {}).get("voice_fx") or {})
        if isinstance(fx, dict):
            for k, v in fx.items():
                if k in defaults and v is not None:
                    defaults[k] = v
    except Exception as e:
        logger.debug("Could not load discord.voice_fx config: %s", e)
    fx = extra.get("voice_fx")
    if isinstance(fx, dict):
        defaults.update({k: v for k, v in fx.items() if k in defaults and v is not None})
    return defaults


def select_phrase(config: dict, event: str, user_turn_count: int | None = None,
                  defaults: list[str] | tuple[str, ...] = ()) -> str | None:
    """One selector for all events; non-busy speech is opt-in, resume uses strict >.

    ``defaults`` are the caller's localized generic phrases, used when no valid list is configured.
    """
    if event not in EVENTS or not config.get("ack_enabled"):
        return None
    if event != "busy" and config.get("event_acks_enabled") is not True:
        return None
    if event == "session_resume":
        threshold = config.get("session_resume_user_turn_threshold", 2)
        if type(threshold) is not int or threshold < 0:
            threshold = 2
        if type(user_turn_count) is not int or user_turn_count <= threshold:
            return None
    for phrases in (config.get(f"{event}_ack_phrases"), config.get("ack_phrases")):
        if isinstance(phrases, list) and phrases and all(isinstance(p, str) and p.strip() for p in phrases):
            return random.choice(phrases)
    return random.choice(defaults) if defaults else None
