"""How a Discord call listens: live transcription per speaker, and when silence ends an utterance.

The gateway hands the adapter ``_voice_listen_policy`` when it wires a call: an async callable that
reads the call's listening policy (``gateway/call_policy``) in the bot owner's profile scope. Each
listen loop builds one :class:`CallListening` and ticks it on every poll; the first tick after the
gateway has wired the call reads the policy (a join the gateway adopts after it connected is wired
late).

Without live transcription the receiver ends every utterance on the policy's flat wait and the
finished clip is uploaded to the STT provider (:func:`transcribe`). With it, the listener taps the
receiver's decoded audio without consuming it (the receiver's buffers still answer "is someone
speaking?" and still hold the clip): once an allowed speaker has talked for a moment it opens a live
session from the policy and feeds it that speaker's audio, one channel at 48 kHz that the session
downsamples to 16 kHz, and the silence too, since Discord sends nothing while someone is quiet. The receiver asks the listener how
long to wait for each speaker; the policy answers from the class of the latest live transcript (an
utterance that talked over the bot, :func:`note_cut_in`, never gets the finished wait). When
the utterance ends its session is finalized and the transcript takes the usual path. An utterance
whose session never opened, failed, or heard nothing has its retained clip uploaded instead.

While that wait runs, the gateway hears what was said so far (``_voice_speaker_paused``) so the memory
lookup for the turn can start: once per pause, again only if the live transcript changes.

Barge-in (``mic_guard``) asks :func:`heard_real_words` whether the speech over the bot has said a
real word yet, and marks speech that ducked the bot (:func:`note_over_bot`): such an utterance
waits at least the unclear wait, and if it ends having said nothing or only a backchannel
("mm-hmm") without stopping the bot, it is dropped, never uploaded or taken as a turn.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import tempfile
import threading
import time
from array import array
from contextlib import nullcontext
from typing import Any, Optional

from gateway.call_policy.endpointing import Utterance, holds_real_word, only_backchannel
from plugins.platforms.discord.voice.receiver import VoiceReceiver
from plugins.platforms.discord.voice_commands import normalize_phrase

logger = logging.getLogger(__name__)

# A session is fed one channel of Discord's 48 kHz stereo (a voice is the same on both) and converts
# it to the 16 kHz its provider takes on its own worker thread.
_RATE = 48000
_BYTES_PER_SECOND = _RATE * 2
# Audio a speaker must produce before a session opens: a click or a cough opens none.
_OPEN_AFTER_BYTES = _BYTES_PER_SECOND // 4
# Discord's silence is filled once it outlasts this, then on every poll.
_SILENCE_FILL_AFTER = 0.1
# Quiet this long is a pause: longer than the gap between words, well inside the shortest wait.
_PAUSE_S = 0.3
# A live session that has not settled by then is abandoned for the upload.
_FINALIZE_TIMEOUT_S = 5.0
# The start of an utterance is measured in two halves of this: live transcription can lose words said
# in the first 0.8 s when they are about 25 dB quieter than the rest.
_START_HALF_S = 0.4
# Loudness reads one channel at 8 kHz (every 12th sample of the 48 kHz stereo clip).
_LOUDNESS_STEP, _LOUDNESS_RATE = 12, 8000


class _Stream:
    """One speaker's live transcription for the utterance in progress. The tap fills ``pending``
    under the listener's lock; everything else runs on the gateway loop."""

    def __init__(self) -> None:
        self.pending = bytearray()  # 48 kHz stereo from the tap, not yet fed
        self.backlog = bytearray()  # 48 kHz mono held until the session opens
        self.session: Any = None
        self.failed = False  # this utterance has no live session: its clip is uploaded
        self.fed_at = 0.0
        self.kind: Any = None  # the class and wait the receiver last asked about
        self.wait = 0.0
        self.cut_in = False  # this utterance talked over the bot and stopped it
        self.over_bot = False  # this utterance talked over the bot and ducked it
        self.paused_on = ""  # the transcript the gateway was last told of at a pause

    def transcript(self) -> Optional[str]:
        """The live transcript so far; None while this utterance has no live session."""
        return None if self.session is None else str(self.session.partial_transcript() or "")

    def feed(self, pcm48: bytes, now: float) -> None:
        samples = array("h")
        samples.frombytes(pcm48[: len(pcm48) - len(pcm48) % 4])
        mono = samples[0::2].tobytes()
        if self.session is None:
            self.backlog.extend(mono)
            return
        if self.backlog:
            self.session.push_audio(bytes(self.backlog))
            self.backlog.clear()
        if mono:
            self.session.push_audio(mono)
            self.fed_at = now
        elif now - self.fed_at >= _SILENCE_FILL_AFTER:
            self.session.push_audio(bytes(int((now - self.fed_at) * _BYTES_PER_SECOND) & ~1))
            self.fed_at = now

    def close(self) -> None:
        self.failed = True
        if self.session is not None:
            self.session.cancel()
            self.session = None


class CallListening:
    """One call's listening state. The receiver calls :meth:`wait` and :meth:`ended` from its
    poll on the gateway loop; the tap calls :meth:`_on_pcm` from the socket thread."""

    def __init__(self, adapter: Any, guild_id: int, receiver: Any) -> None:
        self._adapter, self._guild_id, self._receiver = adapter, guild_id, receiver
        self._policy: Any = None
        self._lock = threading.Lock()
        self._streams: dict[int, _Stream] = {}  # ssrc -> the utterance in progress
        self._ended: dict[int, list[_Stream]] = {}  # user -> ended utterances awaiting transcribe()
        self._pause_tasks: set[asyncio.Task] = set()
        adapter.__dict__.setdefault("_voice_listening", {})[guild_id] = self

    async def tick(self, *, classic: bool = True) -> None:
        """One listen-loop poll. ``classic`` is False while Grok Voice owns the call's audio."""
        if self._policy is None and callable(load := getattr(self._adapter, "_voice_listen_policy", None)):
            self._policy = await self._load(load)
        # The loop transcribes each ended utterance before its next poll: any left were not wanted.
        for stream in [s for ended in self._ended.values() for s in ended]:
            stream.close()
        self._ended.clear()
        if not classic:
            self._drop_streams()
            return
        with self._lock:
            fresh = [(ssrc, stream, bytes(stream.pending)) for ssrc, stream in self._streams.items()]
            for _ssrc, stream, _pcm in fresh:
                stream.pending.clear()
        try:
            now = time.monotonic()
            for ssrc, stream, pcm in fresh:
                if not stream.failed:
                    stream.feed(pcm, now)
                    if stream.session is None and len(stream.backlog) >= _OPEN_AFTER_BYTES:
                        await self._open(ssrc, stream)
                    self._note_pause(ssrc, stream)
        except Exception:  # health: allow BLE001 -- live transcription must never stop the call listening
            logger.warning("Live transcription failed (guild=%d); uploading utterances for the rest of the call",
                           self._guild_id, exc_info=True)
            self._detach()
            self._drop_streams()

    def _note_pause(self, ssrc: int, stream: _Stream) -> None:
        """Tell the gateway what an allowed speaker has said once they go quiet. Someone trailing off
        ("and", "um") will probably go on, so they get half of their long wait first."""
        said = (stream.transcript() or "").strip()
        paused = getattr(self._adapter, "_voice_speaker_paused", None)
        if said == stream.paused_on or not callable(paused) or not holds_real_word(said):
            return
        with self._receiver._lock:
            last = self._receiver._last_packet_time.get(ssrc)
            user_id = self._receiver._ssrc_to_user.get(ssrc) or self._receiver._capture_speaker.get(ssrc, 0)
        kind, wait = self._policy.wait_for(said)
        if last is None or not user_id \
                or time.monotonic() - last < (wait / 2 if kind is Utterance.UNFINISHED else _PAUSE_S):
            return
        stream.paused_on = said
        if normalize_phrase(said) in getattr(self._adapter, "_stt_aliases", {}):
            return  # a spoken command
        task = asyncio.get_running_loop().create_task(paused(self._guild_id, user_id, said))
        self._pause_tasks.add(task)
        task.add_done_callback(self._pause_tasks.discard)

    async def _load(self, load) -> Any:
        try:
            policy = await load()
        except Exception:  # health: allow BLE001 -- an unreadable policy keeps the built-in wait, never ends the call
            logger.warning("Voice listening settings unreadable (guild=%d); keeping the default wait",
                           self._guild_id, exc_info=True)
            return False  # not None: read once per call
        _kind, self._receiver.silence_threshold = policy.wait_for(None)
        live = policy.open_stream is not None
        if live:
            self._receiver.endpoint, self._receiver.pcm_tap = self, self._on_pcm
        logger.info("Voice call listening (guild=%d): live transcription %s, flat wait %.2fs",
                    self._guild_id, "on" if live else "off", self._receiver.silence_threshold)
        return policy

    async def _open(self, ssrc: int, stream: _Stream) -> None:
        """Open the session for an allowed speaker; nobody else's audio is sent anywhere."""
        with self._receiver._lock:
            user_id = self._receiver._ssrc_to_user.get(ssrc) or self._receiver._capture_speaker.get(ssrc, 0)
        if not user_id:
            return  # not attributed yet: keep the backlog, ask again on the next poll
        client = getattr(self._adapter, "_client", None)
        guild = client.get_guild(self._guild_id) if client is not None else None
        session = None
        if self._adapter._is_allowed_user(str(user_id), guild=guild, is_dm=False):
            try:
                session = await self._policy.open_stream()
            except Exception:  # health: allow BLE001 -- the clip is still uploaded when the utterance ends
                logger.warning("Live transcription session failed to start (guild=%d)", self._guild_id, exc_info=True)
        if session is None:
            stream.close()
            return
        with self._lock:
            current = self._streams.get(ssrc) is stream
        if not current:  # the utterance ended or was dropped while the session opened
            session.cancel()
            return
        session.set_input_rate(_RATE)
        stream.session, stream.fed_at = session, time.monotonic()
        stream.feed(b"", stream.fed_at)  # the backlog

    def _on_pcm(self, ssrc: int, pcm: bytes) -> None:
        with self._lock:
            self._streams.setdefault(ssrc, _Stream()).pending.extend(pcm)

    def wait(self, ssrc: int) -> float:
        """Seconds of silence that end *ssrc*'s utterance, from the class of its live transcript."""
        with self._lock:
            stream = self._streams.get(ssrc)
        transcript = stream.transcript() if stream is not None and not stream.failed else None
        kind, seconds = self._policy.wait_for(transcript, cut_in=stream is not None and (stream.cut_in or stream.over_bot))
        if stream is not None:
            stream.kind, stream.wait = kind, seconds
        return seconds

    def cut_in(self, ssrcs) -> None:
        """These speakers' utterances in progress just talked over the bot and stopped it."""
        with self._lock:
            for ssrc in ssrcs:
                if (stream := self._streams.get(ssrc)) is not None:
                    stream.cut_in = True

    def over_bot(self, ssrcs) -> None:
        """These speakers' utterances in progress are talking over the bot (it is ducked)."""
        with self._lock:
            for ssrc in ssrcs:
                if (stream := self._streams.get(ssrc)) is not None:
                    stream.over_bot = True

    def real_words(self, ssrcs) -> Optional[bool]:
        """Whether these speakers' live transcripts hold a real word (not only a backchannel); None
        when none of them has a live transcript coming (no live transcription, or it failed)."""
        if getattr(self._receiver, "endpoint", None) is not self:
            return None
        with self._lock:
            streams = [self._streams.get(ssrc) for ssrc in ssrcs]
        coming = False
        for stream in streams:
            if stream is not None and stream.failed:
                continue
            coming = True  # no audio tapped yet, or the session is opening: it may still say one
            if stream is not None and holds_real_word(stream.transcript() or ""):
                return True
        return False if coming else None

    def ended(self, ssrc: int, user_id: int) -> None:
        with self._lock:
            stream = self._streams.pop(ssrc, None)
        if stream is None:
            return
        if user_id:
            self._ended.setdefault(user_id, []).append(stream)
        else:
            stream.close()

    def take(self, user_id: int) -> Optional[_Stream]:
        streams = self._ended.get(user_id)
        return streams.pop(0) if streams else None

    def _detach(self) -> None:
        if getattr(self._receiver, "endpoint", None) is self:
            self._receiver.endpoint = None
            vars(self._receiver).pop("pcm_tap", None)  # back to the receiver's own

    def _drop_streams(self) -> None:
        with self._lock:
            streams, self._streams = list(self._streams.values()), {}
        for stream in streams:
            stream.close()

    def close(self) -> None:
        """The call stopped listening: end every session and let go of the receiver."""
        self._detach()
        self._drop_streams()
        for stream in [s for ended in self._ended.values() for s in ended]:
            stream.close()
        self._ended.clear()
        calls = self._adapter.__dict__.get("_voice_listening") or {}
        if calls.get(self._guild_id) is self:
            calls.pop(self._guild_id)


def _listening(adapter: Any, guild_id: int) -> Optional[CallListening]:
    return (adapter.__dict__.get("_voice_listening") or {}).get(guild_id)


def note_cut_in(adapter: Any, guild_id: int, ssrcs) -> None:
    """Barge-in stopped the bot: the utterances of ``ssrcs`` in progress cut in (``mic_guard``)."""
    if (listening := _listening(adapter, guild_id)) is not None:
        listening.cut_in(ssrcs)


def note_over_bot(adapter: Any, guild_id: int, ssrcs) -> None:
    """Barge-in ducked the bot: the utterances of ``ssrcs`` in progress talk over it (``mic_guard``)."""
    if (listening := _listening(adapter, guild_id)) is not None:
        listening.over_bot(ssrcs)


def heard_real_words(adapter: Any, guild_id: int, ssrcs) -> Optional[bool]:
    """:meth:`CallListening.real_words` for the call in ``guild_id``; None when it has no listener."""
    listening = _listening(adapter, guild_id)
    return listening.real_words(ssrcs) if listening is not None else None


async def _finalize(guild_id: int, stream: _Stream) -> Optional[dict]:
    """The live session's final transcript, or None to upload the clip instead."""
    session, stream.session = stream.session, None
    if session is None:
        logger.info("Voice utterance (guild=%d): no live session; uploading the clip", guild_id)
        return None
    result = await asyncio.to_thread(session.finalize, _FINALIZE_TIMEOUT_S)
    said = str(result.get("transcript") or "").strip()
    heard = len(said)
    if result.get("success") and stream.over_bot and not stream.cut_in and (not said or only_backchannel(said)):
        logger.info("Voice utterance (guild=%d): only %s over the bot's speech; dropped", guild_id,
                    "a backchannel" if said else "sound")
        return {**result, "transcript": ""}
    if not result.get("success") or not heard:
        logger.warning("Voice utterance (guild=%d): live transcription %s; uploading the clip", guild_id,
                       f"failed ({result.get('error')})" if not result.get("success") else "heard nothing")
        return None
    logger.info("Voice utterance (guild=%d): %s, ended after %.2fs of silence; live transcript (%d chars)",
                guild_id, getattr(stream.kind, "value", "unclear"), stream.wait, heard)
    return result


def _dbfs(samples: array) -> str:
    """RMS level in dB below full scale; ``n/a`` when the utterance was too short to reach this part."""
    if not samples:
        return "n/a"
    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    return f"{20 * math.log10(max(rms, 1.0) / 32768):.1f}"


def _log_loudness(guild_id: int, user_id: int, pcm: bytes) -> None:
    """How loud the utterance started against the rest, as it reached us (48 kHz stereo, silence
    between packets left out). Tells a start the transcriber missed (quiet, but here) from one lost
    on the way in (missing: the clip is short for its words). Numbers only; no audio is kept."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 4])
    mono = samples[::_LOUDNESS_STEP]
    half = int(_START_HALF_S * _LOUDNESS_RATE)
    logger.info("Voice utterance loudness (guild=%d, user=%d): audio %.2fs; first 0.4s %s, next 0.4s %s, rest %s dBFS",
                guild_id, user_id, len(pcm) / (2 * _BYTES_PER_SECOND),
                _dbfs(mono[:half]), _dbfs(mono[half:2 * half]), _dbfs(mono[2 * half:]))


async def _upload(adapter: Any, pcm_data: bytes) -> dict:
    """The whole clip as a WAV to the STT provider, in the capturing bot's profile scope (set by the
    runner; ``to_thread`` copies it into the worker) so STT credential reads resolve under
    multiplexing: the listen loop runs outside any turn."""
    from speech.transcription.transcriber import transcribe_audio
    tmp_f = tempfile.NamedTemporaryFile(suffix=".wav", prefix="vc_listen_", delete=False)
    wav_path = tmp_f.name
    tmp_f.close()
    try:
        await asyncio.to_thread(VoiceReceiver.pcm_to_wav, pcm_data, wav_path)
        stt_scope = getattr(adapter, "_voice_stt_scope", None)
        async with (stt_scope() if callable(stt_scope) else nullcontext()):
            return await asyncio.to_thread(transcribe_audio, wav_path)
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


async def transcribe(adapter: Any, guild_id: int, user_id: int, pcm_data: bytes) -> dict:
    """The transcription envelope (``success`` / ``transcript``) for one ended utterance: its live
    session's final transcript when it has one, else the uploaded clip's. In speaker mode a
    transcript that is the bot's own recent words (``MicGuard.heard_itself``) comes back empty."""
    _log_loudness(guild_id, user_id, pcm_data)
    listening = _listening(adapter, guild_id)
    stream = listening.take(user_id) if listening is not None else None
    result = await _finalize(guild_id, stream) if stream is not None else None
    if result is None:
        result = await _upload(adapter, pcm_data)
    guard = getattr(adapter, "voice_mic_guard", None)
    if guard is not None and result.get("success") and guard.heard_itself(guild_id, str(result.get("transcript") or "")):
        logger.info("Voice utterance (guild=%d): the bot's own voice heard back through open speakers; dropped",
                    guild_id)
        return {**result, "transcript": ""}
    return result


__all__ = ["CallListening", "heard_real_words", "note_cut_in", "note_over_bot", "transcribe"]
