from __future__ import annotations

"""Continuous PCM mixer for Discord voice. discord.py allows one AudioSource per VoiceClient;
:class:`VoiceMixer` IS that source: installed once per guild, never stops, and every 20 ms sums its
children (looping ambient bed + one-shot speech that ducks the bed) clamped to int16. ``read`` runs on
discord.py's sender thread while children change on the asyncio loop, hence the Lock. Outgoing only."""

import logging
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Callable, List, Optional

import discord

try:
    from .ffmpeg_utils import resolve_ffmpeg_executable
except ImportError:
    from ffmpeg_utils import resolve_ffmpeg_executable

if TYPE_CHECKING:  # numpy is an optional ("voice" extra) dep — never import at runtime top-level
    import numpy as np

logger = logging.getLogger(__name__)


def _require_numpy():
    """Lazy numpy import: the adapter imports this module unconditionally, so a missing
    ``voice`` extra must fail at mix time, not at import time."""
    import numpy as np
    return np

# Discord-native frame geometry (matches discord.opus.Encoder): 48 kHz, stereo, s16, 20 ms frames.
SAMPLE_RATE, CHANNELS, SAMPLE_WIDTH, FRAME_LENGTH_MS = 48000, 2, 2, 20
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_LENGTH_MS // 1000   # 960
FRAME_SIZE = SAMPLES_PER_FRAME * CHANNELS * SAMPLE_WIDTH    # 3840 bytes
BYTES_PER_MS = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH // 1000  # 192
SILENCE_FRAME = b"\x00" * FRAME_SIZE


class MixerChild:
    """One 48 kHz / stereo / s16le PCM stream feeding :class:`VoiceMixer`; ``read_frame``
    yields 20 ms frames, optionally looping, with per-child gain and linear fade-in."""

    __slots__ = ("_fade_done", "_finished", "_pcm", "_pos", "fade_frames", "gain", "loop", "silent_lead", "stopped")

    def __init__(self, pcm: bytes, *, loop: bool = False, gain: float = 1.0, fade_in_ms: int = 0):
        # Pad to whole frames so looping is seamless and the final partial frame doesn't click.
        self._pcm = pcm + b"\x00" * (-len(pcm) % FRAME_SIZE)
        self._pos = self._fade_done = 0
        self.loop, self.gain = loop, float(gain)
        self.fade_frames = max(0, fade_in_ms // FRAME_LENGTH_MS)
        self._finished = False
        self.stopped = False  # dropped unfinished (``stop_speech``, the mixer closed)
        self.silent_lead = 0.0  # seconds of silence at the front (gap padding + lead silence)

    def heard_seconds(self) -> float:
        """Audio already sent (silence padding included)."""
        return min(self._pos, len(self._pcm)) / (BYTES_PER_MS * 1000)

    def total_seconds(self) -> float:
        return len(self._pcm) / (BYTES_PER_MS * 1000)

    def read_frame(self) -> Optional[np.ndarray]:
        """Next 20 ms frame as a float32 ndarray, or None when done."""
        if self._finished:
            return None
        if self._pos >= len(self._pcm):
            if self.loop and self._pcm:
                self._pos = 0
            else:
                self._finished = True
                return None
        np = _require_numpy()
        chunk = self._pcm[self._pos:self._pos + FRAME_SIZE]
        self._pos += FRAME_SIZE
        if len(chunk) < FRAME_SIZE:
            chunk = chunk + b"\x00" * (FRAME_SIZE - len(chunk))
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
        gain = self.gain
        if self.fade_frames and self._fade_done < self.fade_frames:
            self._fade_done += 1
            gain *= self._fade_done / self.fade_frames
        if gain != 1.0:
            samples = samples * gain
        return samples


class SpeechStream:
    """A speech child that grows while it plays: a reply synthesized sentence by sentence appends
    each clip as it lands, and the clips play back to back with no gap. While open and waiting
    on the next clip it reads as silence, so the reply stays one utterance: ``speech_active``
    holds, the bed stays ducked and no event ack slips in between sentences (#304). Every
    method except :meth:`read_frame` takes the mixer lock; the mixer calls ``read_frame`` with
    it already held. Clips queue as-is, so a lock hold copies one frame, never the backlog."""

    def __init__(self, mixer: VoiceMixer, *, gain: float, fade_in_ms: int = 0):
        self._mixer, self.gain = mixer, float(gain)
        self._clips: deque[bytes] = deque()
        self._head = self._queued = self._fade_done = 0  # offset into _clips[0]; unplayed bytes
        self._pushed = 0  # every byte ever queued
        self.silent_lead = 0.0  # seconds of silence at the front (gap padding + lead silence)
        self.fade_frames = max(0, fade_in_ms // FRAME_LENGTH_MS)
        self._closed = self._aborted = self._finished = False

    def _push_locked(self, pcm: bytes) -> None:
        self._clips.append(bytes(pcm))
        self._queued += len(pcm)
        self._pushed += len(pcm)

    def append(self, pcm: bytes) -> bool:
        """Queue ``pcm`` after what is already queued; False once the stream was stopped,
        aborted or its mixer closed (the caller stops producing)."""
        with self._mixer._lock:
            if self._aborted or self._closed or self._mixer._closed:
                return False
            if pcm:
                self._push_locked(pcm)
                self._mixer._wake_player_locked()
            return True

    def close(self) -> None:
        """No more clips: play out what is queued, then end."""
        with self._mixer._lock:
            self._closed = True

    def abort(self) -> None:
        """Drop everything not yet played and end now (idempotent)."""
        with self._mixer._lock:
            self._mixer._drop_stream_locked(self)

    @property
    def done(self) -> bool:
        """True once everything appended has played (after :meth:`close`), the stream was
        aborted or stopped, or its mixer closed: nothing more will play."""
        with self._mixer._lock:
            return self._finished or self._aborted or self._mixer._closed

    def remaining_seconds(self) -> float:
        """Queued audio not yet played, including a held sub-frame tail."""
        with self._mixer._lock:
            return self._queued / (BYTES_PER_MS * 1000)

    def queued_seconds(self) -> float:
        """Everything ever queued on this stream (silence padding included)."""
        with self._mixer._lock:
            return self._pushed / (BYTES_PER_MS * 1000)

    @property
    def cut(self) -> bool:
        """True when it ended before playing out what was queued: aborted, stopped or the mixer
        closed with audio still unplayed."""
        with self._mixer._lock:
            return self._aborted or (self._mixer._closed and not self._finished and self._queued > 0)

    @property
    def starved(self) -> bool:
        """True while open and playing silence: less than one frame is queued. A clip that is
        not a whole number of frames leaves a partial tail queued, so ``remaining_seconds()``
        stays above 0 while :meth:`read_frame` already sends silence; this is the real test."""
        with self._mixer._lock:
            return not self._closed and self._queued < FRAME_SIZE

    def _take_locked(self, size: int) -> bytes:
        parts = []
        while size > 0 and self._clips:
            clip = self._clips[0]
            part = clip[self._head:self._head + size]
            parts.append(part)
            size -= len(part)
            self._head += len(part)
            if self._head >= len(clip):
                self._clips.popleft()
                self._head = 0
        out = b"".join(parts)
        self._queued -= len(out)
        return out

    def read_frame(self) -> Optional[np.ndarray]:
        """Next 20 ms frame; silence while open and underrun; None once closed and drained."""
        if self._finished or self._aborted:
            return None
        np = _require_numpy()
        if self._queued <= 0 or (self._queued < FRAME_SIZE and not self._closed):
            if self._closed:
                self._finished = True
                return None
            # Underrun: hold a partial tail (it joins the next clip seamlessly) and send silence.
            return np.zeros(FRAME_SIZE // SAMPLE_WIDTH, dtype=np.float32)
        chunk = self._take_locked(FRAME_SIZE)
        if len(chunk) < FRAME_SIZE:  # closed: the last partial frame, padded
            chunk += b"\x00" * (FRAME_SIZE - len(chunk))
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
        gain = self.gain
        if self.fade_frames and self._fade_done < self.fade_frames:
            self._fade_done += 1
            gain *= self._fade_done / self.fade_frames
        return samples * gain if gain != 1.0 else samples


class VoiceMixer(discord.AudioSource):
    """Continuous ``discord.AudioSource`` mixing N children: :meth:`set_ambient` installs the
    looping idle bed, :meth:`play_speech` layers a one-shot clip over it (ducking the bed).
    Both are safe from the asyncio thread while discord.py drains :meth:`read`."""

    def is_opus(self) -> bool:  # pragma: no cover - trivial
        return False

    def __init__(self, *, ambient_gain: float = 0.18, duck_gain: float = 0.06, speech_gain: float = 1.0,
                 duck_release_ms: int = 400, speech_gap_seconds: float = 0.0,
                 clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        # Silence kept between consecutive speech items (a reply after a progress line, a line after
        # one that was cut, ...): new speech starting sooner than this after the last one ended is
        # front-padded with silence. Layered speech (an ack over a playing reply) is not padded.
        self._speech_gap = max(0.0, float(speech_gap_seconds))
        self._clock = clock
        self._speech_ended_at: Optional[float] = None
        self._ambient: Optional[MixerChild] = None
        self._speech: list[MixerChild | SpeechStream] = []
        self._ambient_gain, self._duck_gain, self._speech_gain = float(ambient_gain), float(duck_gain), float(speech_gain)
        # When speech ends, ramp the ambient back up over this many frames instead of jumping.
        self._duck_release_frames = max(1, duck_release_ms // FRAME_LENGTH_MS)
        self._duck_release_left = 0
        self._closed = self._speech_active = False
        # discord.py keeps the bot's speaking indicator lit while its player sends frames, silent or
        # not, so an idle mixer (no bed, no speech) pauses the player and new audio resumes it.
        self._pause_player: Optional[Callable[[], None]] = None
        self._resume_player: Optional[Callable[[], None]] = None
        self._player_paused = False

    def bind_player(self, pause: Callable[[], None], resume: Callable[[], None]) -> None:
        """Hand the mixer its player's pause/resume (``VoiceClient.pause``/``resume``)."""
        with self._lock:
            self._pause_player, self._resume_player = pause, resume

    def _wake_player_locked(self) -> None:
        if self._player_paused:
            self._player_paused = False
            self._resume_player()

    def set_ambient(self, pcm: Optional[bytes], *, gain: Optional[float] = None) -> None:
        """Install (or clear, with ``pcm=None``) the looping ambient bed."""
        with self._lock:
            if gain is not None:
                self._ambient_gain = float(gain)
            if not pcm:
                self._ambient = None
                return
            gain_now = self._duck_gain if self._speech_active else self._ambient_gain
            self._ambient = MixerChild(pcm, loop=True, gain=gain_now, fade_in_ms=200)
            self._wake_player_locked()

    def _gap_padded_locked(self, pcm: bytes) -> bytes:
        """``pcm`` front-padded so at least ``speech_gap_seconds`` of silence separates it from the
        speech that ended last, counting silence already at its start (the lead silence). Speech
        layered over speech still playing, the first speech, and speech after a long enough pause
        start as they are."""
        if self._speech_gap <= 0 or self._speech or self._speech_ended_at is None:
            return pcm
        short = self._speech_gap - (self._clock() - self._speech_ended_at)
        if short <= 0:
            return pcm
        need = int(short * 1000 + 0.999) * BYTES_PER_MS
        head = pcm[:need]
        lead = len(head) - len(head.lstrip(b"\x00"))
        pad = need - (lead - lead % (CHANNELS * SAMPLE_WIDTH))
        return b"\x00" * pad + pcm if pad > 0 else pcm

    @staticmethod
    def _silent_lead_seconds(pcm: bytes) -> float:
        head = pcm[:5000 * BYTES_PER_MS]
        return (len(head) - len(head.lstrip(b"\x00"))) / (BYTES_PER_MS * 1000)

    def _mark_speech_ended_locked(self) -> None:
        self._speech_ended_at = self._clock()

    def play_speech(self, pcm: bytes, *, gain: Optional[float] = None, fade_in_ms: int = 40) -> Optional[MixerChild]:
        """Layer a one-shot speech clip over the ambient bed (ducks ambient). Returns the child
        (its ``stopped`` / ``heard_seconds`` tell how far it got), or None when nothing queued."""
        if not pcm:
            return None
        with self._lock:
            if self._closed:  # left voice while the reply decoded: nothing will ever drain it
                return None
            pcm = self._gap_padded_locked(pcm)
            child = MixerChild(
                pcm, gain=self._speech_gain if gain is None else float(gain), fade_in_ms=fade_in_ms,
            )
            child.silent_lead = self._silent_lead_seconds(pcm)
            self._speech.append(child)
            self._speech_active = True
            self._duck_release_left = 0
            if self._ambient is not None:
                self._ambient.gain = self._duck_gain
            self._wake_player_locked()
            return child

    @property
    def speech_active(self) -> bool:
        with self._lock:
            return self._speech_active

    def open_speech_stream(self, pcm: bytes, *, gain: Optional[float] = None, fade_in_ms: int = 40) -> Optional[SpeechStream]:
        """Start a growable speech child with ``pcm`` as its first clip (see :class:`SpeechStream`);
        None when the mixer already closed."""
        with self._lock:
            if self._closed or not pcm:
                return None
            stream = SpeechStream(self, gain=self._speech_gain if gain is None else float(gain),
                                  fade_in_ms=fade_in_ms)
            pcm = self._gap_padded_locked(pcm)
            stream.silent_lead = self._silent_lead_seconds(pcm)
            stream._push_locked(pcm)
            self._speech.append(stream)
            self._speech_active = True
            self._duck_release_left = 0
            if self._ambient is not None:
                self._ambient.gain = self._duck_gain
            self._wake_player_locked()
            return stream

    def _drop_stream_locked(self, stream: SpeechStream) -> None:
        stream._aborted = True
        if stream in self._speech:
            self._speech.remove(stream)
            if not self._speech and self._speech_active:
                self._mark_speech_ended_locked()  # a cut line: the gap counts from the cut
                self._begin_duck_release_locked()

    def stop_speech(self) -> None:
        """Drop any in-flight speech immediately and release the duck."""
        with self._lock:
            if self._speech or self._speech_active:
                self._mark_speech_ended_locked()
            for child in self._speech:
                if isinstance(child, SpeechStream):
                    child._aborted = True
                else:
                    child.stopped = True
            self._speech.clear()
            self._begin_duck_release_locked()

    def _begin_duck_release_locked(self) -> None:
        self._speech_active = False
        self._duck_release_left = self._duck_release_frames

    def read(self) -> bytes:
        """One 20 ms mixed PCM frame (always FRAME_SIZE bytes) — never b"", which would stop
        discord.py's player; the mixer must run for the lifetime of the connection."""
        with self._lock:
            if self._closed:
                return SILENCE_FRAME
            acc: Optional[np.ndarray] = None
            # Speech children (drop exhausted ones; release duck when last ends)
            if self._speech:
                still_live: list[MixerChild | SpeechStream] = []
                for child in self._speech:
                    frame = child.read_frame()
                    if frame is None:
                        continue
                    acc = frame if acc is None else acc + frame
                    still_live.append(child)
                self._speech = still_live
                if not self._speech and self._speech_active:
                    self._mark_speech_ended_locked()
                    self._begin_duck_release_locked()
            # Ambient bed — ramp gain back up during duck-release.
            if self._ambient is not None:
                if self._duck_release_left > 0 and not self._speech_active:
                    self._duck_release_left -= 1
                    frac = 1.0 - (self._duck_release_left / self._duck_release_frames)
                    self._ambient.gain = self._duck_gain + (self._ambient_gain - self._duck_gain) * frac
                elif not self._speech_active and self._duck_release_left == 0:
                    self._ambient.gain = self._ambient_gain
                amb = self._ambient.read_frame()
                if amb is not None:
                    acc = amb if acc is None else acc + amb
            if acc is None:
                # Nothing left to send: pause under the lock so a concurrent play_speech's resume
                # always lands after it (the player thread waits while paused; no reads race).
                if self._pause_player is not None and not self._player_paused:
                    self._player_paused = True
                    self._pause_player()
                return SILENCE_FRAME
            np = _require_numpy()
            np.clip(acc, -32768, 32767, out=acc)
            return acc.astype(np.int16).tobytes()

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def cleanup(self) -> None:
        """Called by discord.py when its player stops (``vc.stop``/disconnect) and by the adapter on
        leave. Clearing ``_speech_active`` ends any caller waiting for queued speech to drain."""
        with self._lock:
            self._closed = True
            self._ambient = None
            for child in self._speech:
                if isinstance(child, SpeechStream):
                    child._aborted = True
                else:
                    child.stopped = True
            self._speech.clear()
            self._speech_active = False


def decode_to_pcm(path: str, *, timeout: float = 30.0) -> Optional[bytes]:
    """Decode any audio file to 48 kHz / stereo / s16le PCM via ffmpeg; None on failure."""
    import subprocess
    try:
        proc = subprocess.run(
            [resolve_ffmpeg_executable(), "-y", "-loglevel", "error", "-i", path, "-f", "s16le",
             "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        logger.warning("decode_to_pcm failed for %s: %s", path, e)
        return None
    if proc.returncode != 0:
        logger.warning("ffmpeg decode failed for %s (rc=%d): %s",
                       path, proc.returncode, (proc.stderr or b"").decode("utf-8", "replace")[:200])
        return None
    return proc.stdout or None


def synth_ambient_pcm(seconds: float = 4.0) -> bytes:
    """Synthesise a subtle looping ambient bed: two detuned sine partials with a slow tremolo
    plus filtered noise; whole-cycle frequencies make the loop point click-free. Mono -> stereo."""
    np = _require_numpy()
    n = int(SAMPLE_RATE * seconds)
    t = np.arange(n, dtype=np.float64) / SAMPLE_RATE

    def _whole_cycle_freq(target: float) -> float:
        cycles = max(1, round(target * seconds))
        return cycles / seconds
    f1 = _whole_cycle_freq(110.0)
    f2 = _whole_cycle_freq(110.5)
    trem = _whole_cycle_freq(0.5)   # ~0.5 Hz tremolo
    pad = (0.55 * np.sin(2 * np.pi * f1 * t) + 0.45 * np.sin(2 * np.pi * f2 * t))
    tremolo = 0.6 + 0.4 * (0.5 * (1 + np.sin(2 * np.pi * trem * t)))
    signal = pad * tremolo
    rng = np.random.default_rng(7)
    noise = rng.standard_normal(n)
    kernel = np.ones(64) / 64.0
    noise = np.convolve(noise, kernel, mode="same")
    signal = signal + 0.08 * noise
    # Normalise to a modest peak (mixer applies the real ambient gain on top).
    peak = float(np.max(np.abs(signal))) or 1.0
    signal = (signal / peak) * 0.5
    mono16 = (signal * 32767.0).astype(np.int16)
    stereo16 = np.repeat(mono16[:, None], CHANNELS, axis=1).reshape(-1)
    return stereo16.tobytes()
