"""Discord voice FX settings and event acknowledgement phrases.

``discord.voice_fx`` (config.yaml, then ``platforms.discord.voice_fx`` from the adapter's platform
extras) holds the mixer settings and the fallback phrase lists. The profile-local
``<HERMES_HOME>/voice/acknowledgements.yaml`` (schema 2) is the phrase catalog: per event, groups of
phrases with weights and model globs. Both are read once, when the adapter is constructed under its
profile's runtime scope.
"""
from __future__ import annotations

import logging
import math
import random
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from ruamel.yaml.error import YAMLError

from hermes_cli.config import read_raw_config
from hermes_constants import get_hermes_home
from hermes_yaml import safe_load

logger = logging.getLogger(__name__)
# ``tool_call``: first tool call of a turn (always on). ``busy``: a voice join while the session is mid-turn.
EVENTS = frozenset({"busy", "cancellation", "join", "model_switch", "restart_join", "session_resume", "tool_call"})
# Config list keys per event, first valid wins; ``busy_ack_phrases`` predates the rename and stays the
# tool-call ack's fallback, so join-while-busy uses ``busy_join_ack_phrases``.
_CONFIG_KEYS = {event: (f"{event}_ack_phrases",) for event in EVENTS} | {
    "busy": ("busy_join_ack_phrases",), "tool_call": ("tool_call_ack_phrases", "busy_ack_phrases")}

CatalogEntry = tuple[str, float, list[str], list[str]]  # (text, weight, include globs, exclude globs)


def load_voice_fx_config(extra: dict) -> dict[str, Any]:
    """``discord.voice_fx`` from config.yaml (not .env; off by default) over safe defaults, then the
    platform extras' ``voice_fx``, plus this profile's phrase catalog."""
    defaults: dict[str, Any] = {
        "enabled": False,        # master switch for the mixer subsystem
        "ambient_enabled": True, # idle "thinking" bed while tools run
        "ambient_path": "",      # optional custom loop file; "" = synthesised
        "ambient_gain": 0.18,    # idle bed loudness (0..1)
        "duck_gain": 0.06,       # ambient loudness while speech plays
        "speech_gain": 1.0,      # TTS / ack loudness
        "lead_silence_ms": 200,  # silence prepended to each clip so the
                                 # voice socket's warm-up doesn't clip the first word
        "speech_gap_seconds": 1.0,  # silence between consecutive spoken items, a cut one included
        "ack_enabled": True,     # speak a short phrase before tool calls
        "ack_delay_seconds": 1.5,  # the tool-call ack waits this long; a quick tool or reply skips it
        "ack_phrases": None,     # None = the caller's localized defaults
        "progress_lines_enabled": True,  # speak short mid-turn commentary in the call
    }
    defaults.update({key: None for keys in _CONFIG_KEYS.values() for key in keys})
    defaults.update(event_acks_enabled=False, session_resume_user_turn_threshold=2)
    discord = read_raw_config().get("discord")
    for fx in ((discord or {}).get("voice_fx") if isinstance(discord, dict) else None, extra.get("voice_fx")):
        if isinstance(fx, dict):
            defaults.update({k: v for k, v in fx.items() if k in defaults and v is not None})
    defaults["phrase_catalog"] = load_phrase_catalog(get_hermes_home() / "voice" / "acknowledgements.yaml")
    return defaults


def heard_cue_enabled(extra: dict) -> bool:
    """``voice_fx.heard_cue`` (default on), read now: config.yaml's ``discord.voice_fx``, then the
    platform extras', layered as :func:`load_voice_fx_config` layers them."""
    enabled = True
    discord = read_raw_config().get("discord")
    for fx in ((discord or {}).get("voice_fx") if isinstance(discord, dict) else None, extra.get("voice_fx")):
        if isinstance(fx, dict) and isinstance(fx.get("heard_cue"), bool):
            enabled = fx["heard_cue"]
    return enabled


def speech_gap_seconds(fx_cfg: dict) -> float:
    """``voice_fx.speech_gap_seconds``: the silence the mixer keeps between consecutive speech
    items, a cut one included (default 1.0; 0 turns it off; an unreadable value is the default)."""
    try:
        gap = float(fx_cfg.get("speech_gap_seconds", 1.0))
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, gap) if math.isfinite(gap) else 1.0


def ack_delay_seconds(fx_cfg: dict) -> float:
    """``voice_fx.ack_delay_seconds``: how long the tool-call ack waits before it plays, so a tool
    that finishes (or a reply that starts) within it skips the ack (default 1.5; 0 plays at once;
    an unreadable value is the default)."""
    try:
        delay = float(fx_cfg.get("ack_delay_seconds", 1.5))
    except (TypeError, ValueError):
        return 1.5
    return max(0.0, delay) if math.isfinite(delay) else 1.5


def _resolve(layers: tuple[dict, ...], key: str, default: Any, section: str | None = None) -> Any:
    """Leaf-level precedence: the last layer (defaults -> group -> phrase) that sets *key* wins."""
    for layer in reversed(layers):
        scope = layer.get(section) if section else layer
        if isinstance(scope, dict) and key in scope:
            return scope[key]
    return default


def _model_list(value: Any, default: list[str]) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else default


def _group_entries(defaults: dict, group: dict) -> list[CatalogEntry]:
    entries: list[CatalogEntry] = []
    for phrase in group.get("phrases") or []:
        item = {"text": phrase} if isinstance(phrase, str) else phrase
        if not isinstance(item, dict):
            continue
        layers = (defaults, group, item)
        text = str(item.get("text") or "").strip()
        weight = float(_resolve(layers, "weight", 1))
        if text and _resolve(layers, "enabled", True) is not False and weight > 0:
            include = _model_list(_resolve(layers, "include", None, "models"), ["*"])
            exclude = _model_list(_resolve(layers, "exclude", None, "models"), [])
            entries.append((text, weight, include, exclude))
    return entries


def load_phrase_catalog(path: Path) -> dict[str, list[CatalogEntry]]:
    """Parse ``voice/acknowledgements.yaml`` (schema 2) into ``event -> [(text, weight, include, exclude)]``.

    Settings resolve defaults -> group -> phrase; disabled or non-positive-weight phrases are dropped.
    A missing file is silent; a malformed one is logged and yields no catalog (config lists apply).
    """
    if not path.is_file():
        return {}
    try:
        raw = safe_load(path.read_text(encoding="utf-8-sig")) or {}
        if raw.get("schema_version") != 2 or not isinstance(raw.get("acknowledgements"), dict):
            raise ValueError("expected schema_version 2 with an acknowledgements mapping")
        catalog: dict[str, list[CatalogEntry]] = {}
        for event, data in raw["acknowledgements"].items():
            groups = data.get("groups") if isinstance(data, dict) else None
            for group in (groups or {}).values():
                if isinstance(group, dict) and (entries := _group_entries(raw.get("defaults") or {}, group)):
                    catalog.setdefault(str(event), []).extend(entries)
        return catalog
    except (OSError, ValueError, TypeError, AttributeError, YAMLError) as e:
        logger.warning("Ignoring voice acknowledgement catalog %s: %s", path, e)
        return {}


def _model_matches(name: str, patterns: list[str]) -> bool:
    """Shell-style globs (``gpt-*-sol``, ``*-luna``, ``*``), case-insensitive."""
    return any(fnmatchcase(name.lower(), p.lower()) for p in patterns)


def _catalog_phrase(config: dict, event: str, model: str) -> str | None:
    """Weighted pick from the profile catalog for *model* (provider-free); ``[name]`` becomes the model."""
    name = (model or "").strip().rsplit("/", 1)[-1]
    entries = (config.get("phrase_catalog") or {}).get(event) or []
    eligible = [(text, weight) for text, weight, include, exclude in entries
                if not _model_matches(name, exclude) and _model_matches(name, include)
                and (name or "[name]" not in text)]
    if not eligible:
        return None
    text = random.choices([e[0] for e in eligible], weights=[e[1] for e in eligible])[0]
    return text.replace("[name]", name)


def select_phrase(config: dict, event: str, user_turn_count: int | None = None,
                  defaults: list[str] | tuple[str, ...] = (), *, model: str = "") -> str | None:
    """One selector for all events; only the tool-call ack is on by default, resume uses strict >.

    The profile catalog wins for events it covers; else config lists, then ``defaults``
    (the caller's localized phrases).
    """
    if event not in EVENTS or not config.get("ack_enabled"):
        return None
    if event != "tool_call" and config.get("event_acks_enabled") is not True:
        return None
    if event == "session_resume":
        threshold = config.get("session_resume_user_turn_threshold", 2)
        if type(threshold) is not int or threshold < 0:
            threshold = 2
        if type(user_turn_count) is not int or user_turn_count <= threshold:
            return None
    if (phrase := _catalog_phrase(config, event, model)) is not None:
        return phrase
    for phrases in (*(config.get(key) for key in _CONFIG_KEYS[event]), config.get("ack_phrases")):
        if isinstance(phrases, list) and phrases and all(isinstance(p, str) and p.strip() for p in phrases):
            return random.choice(phrases)
    return random.choice(defaults) if defaults else None


def call_phrases(config: dict, defaults: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Every phrase :func:`select_phrase` could pick in a call without knowing the model, tool-call
    acks first: the catalog's phrases (those naming the model, ``[name]``, wait for first use) and
    each enabled event's fallback list. Empty when acks are off."""
    if not config.get("ack_enabled"):
        return []
    events = sorted(EVENTS, key=lambda e: (e != "tool_call", e)) if config.get("event_acks_enabled") is True \
        else ["tool_call"]
    phrases: dict[str, None] = {}
    for event in events:
        catalog = [text for text, *_ in (config.get("phrase_catalog") or {}).get(event) or [] if "[name]" not in text]
        lists = [config.get(key) for key in _CONFIG_KEYS[event]] + [config.get("ack_phrases")]
        fallback = next((p for p in lists if isinstance(p, list) and p
                         and all(isinstance(x, str) and x.strip() for x in p)), list(defaults))
        phrases.update(dict.fromkeys([*catalog, *fallback]))
    return list(phrases)
