"""Synthesized acknowledgement clips kept on disk between calls, so a phrase is bought once.

``voice/ack_audio.py`` keeps a call's acks in memory; these files let the next call (or the next
gateway process) fill that memory without a TTS request. A clip's name is a digest of the ``tts``
config and the phrase: any change of provider, voice, model or speed makes new clips. They live in the
owning profile's ``cache/voice_acks`` and may be deleted at any time.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


def clip_path(tts_config: dict[str, Any], phrase: str) -> Path:
    """Where ``phrase``'s clip in the voice ``tts_config`` describes is kept, whether or not it exists."""
    voice = json.dumps([tts_config, phrase], sort_keys=True, default=str)
    return get_hermes_home() / "cache" / "voice_acks" / f"{hashlib.sha256(voice.encode()).hexdigest()}.audio"


def keep(audio: str, kept: Path) -> None:
    """Copy a freshly synthesized file to ``kept``; a reader never sees a partial clip."""
    kept.parent.mkdir(parents=True, exist_ok=True)
    partial = kept.with_name(f"{kept.name}.{os.getpid()}.partial")
    shutil.copyfile(audio, partial)
    os.replace(partial, kept)
