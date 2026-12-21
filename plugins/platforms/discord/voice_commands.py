"""Spoken command aliases for Discord voice-channel transcripts.

The catalog is the profile-local ``voice/commands.toml``; its ``[stt_aliases]`` table maps a
replacement (usually a slash command) to the phrases that trigger it::

    [stt_aliases]
    "/model sonnet" = ["load sonnet", "switch to sonnet"]

A transcript is rewritten only when the WHOLE utterance equals a phrase after normalization
(case, punctuation, apostrophes, whitespace). There is no prefix or fuzzy matching: a phrase
like "wait" must never turn "wait for the build" into ``/stop``, and destructive targets
(``/new``, ``/restart``, ``/deny``) must fire only on the exact words. The rewritten text then
takes the normal gateway path, so authorization and command handling are unchanged.
"""
from __future__ import annotations

import logging
import re
import tomllib
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

_APOSTROPHES_RE = re.compile(r"['\u2018\u2019\u02bc`]")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


def normalize_phrase(text: str) -> str:
    """Case-, punctuation- and whitespace-insensitive form of a phrase or transcript.

    Apostrophes are dropped rather than spaced so "what's" and "whats" (both common STT
    spellings) compare equal.
    """
    folded = _APOSTROPHES_RE.sub("", str(text or "").casefold())
    return " ".join(_PUNCT_RE.sub(" ", folded).split())


def _phrases(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, str)]
    return []


def build_alias_table(table: Any) -> dict[str, str]:
    """Normalized phrase -> replacement. A phrase claimed by two different replacements is
    dropped (and logged): guessing between them could fire the wrong command."""
    if not isinstance(table, dict):
        return {}
    aliases: dict[str, str] = {}
    conflicts: set[str] = set()
    for target, raw in table.items():
        replacement = str(target or "").strip()
        if not replacement:
            continue
        for phrase in _phrases(raw):
            norm = normalize_phrase(phrase)
            if not norm or norm in conflicts:
                continue
            if aliases.get(norm, replacement) != replacement:
                logger.warning("Discord STT alias phrase %r maps to both %r and %r; ignoring it",
                               norm, aliases.pop(norm), replacement)
                conflicts.add(norm)
                continue
            aliases[norm] = replacement
    return aliases


def load_stt_aliases() -> dict[str, str]:
    """Read ``[stt_aliases]`` from this profile's ``voice/commands.toml`` (resolved under the
    caller's profile scope). A missing or broken catalog yields no aliases, never a failed
    adapter start."""
    path = get_hermes_home() / "voice" / "commands.toml"
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            table = tomllib.load(handle).get("stt_aliases")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Could not load Discord STT aliases from %s: %s", path, exc)
        return {}
    if table is not None and not isinstance(table, dict):
        logger.warning("Discord STT aliases in %s must be a TOML table", path)
        return {}
    aliases = build_alias_table(table)
    logger.info("Loaded %d Discord STT alias phrases from %s", len(aliases), path)
    return aliases


def rewrite_stt_alias(aliases: dict[str, str], transcript: str) -> str:
    """The configured replacement when *transcript* is exactly an alias phrase, else *transcript*."""
    replacement = aliases.get(normalize_phrase(transcript)) if aliases else None
    if replacement is None:
        return transcript
    logger.info("Discord STT alias matched; voice input rewritten to %s", replacement.split()[0])
    return replacement
