from __future__ import annotations

"""Continuous PCM mixer for Discord voice. discord.py allows one AudioSource per VoiceClient;
:class:`VoiceMixer` IS that source: installed once per guild, never stops, and every 20 ms sums its
children (looping ambient bed + one-shot speech that ducks the bed) clamped to int16. ``read`` runs on
discord.py's sender thread while children change on the asyncio loop, hence the Lock. Outgoing only."""

import array
import functools
import logging
import math
import os
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, List, Optional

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


def leading_silence_bytes(pcm: bytes) -> int:
    """Digital silence at the front of ``pcm``, in whole samples (gap padding, lead silence)."""
    silent = len(pcm) - len(pcm.lstrip(b"\x00"))
    return silent - silent % (CHANNELS * SAMPLE_WIDTH)


class MixerChild:
    """One 48 kHz / stereo / s16le PCM stream feeding :class:`VoiceMixer`; ``read_frame``
    yields 20 ms frames, optionally looping, with per-child gain and linear fade-in."""

    __slots__ = ("_fade_done", "_finished", "_pcm", "_pos", "fade_frames", "gain", "loop")

    def __init__(self, pcm: bytes, *, loop: bool = False, gain: float = 1.0, fade_in_ms: int = 0):
        # Pad to whole frames so looping is seamless and the final partial frame doesn't click.
        self._pcm = pcm + b"\x00" * (-len(pcm) % FRAME_SIZE)
        self._pos = self._fade_done = 0
        self.loop, self.gain = loop, float(gain)
        self.fade_frames = max(0, fade_in_ms // FRAME_LENGTH_MS)
        self._finished = False

    @property
    def finished(self) -> bool:
        """Exhausted one-shot clip; the mixer drops it (a :class:`StreamSpeechChild` starving
        between sentences reports False instead and stays attached)."""
        return self._finished

    def delivery(self) -> tuple[bool, float, float]:
        """``(cut, heard_seconds, total_seconds)`` once the clip left the mixer: cut when it stopped
        before playing out (``stop_speech``, the call left). Silence at its front is not counted."""
        lead, pos = leading_silence_bytes(self._pcm), min(self._pos, len(self._pcm))
        bps = BYTES_PER_MS * 1000
        return pos < len(self._pcm), max(0, pos - lead) / bps, (len(self._pcm) - lead) / bps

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


class StreamSpeechChild:
    """A speech child fed incrementally (realtime supervisor speech, or a reply
    synthesized sentence by sentence).

    Unlike :class:`MixerChild` (a fixed clip), the buffer grows while a
    realtime server streams audio.  Starvation is not the end of the stream:
    ``read_frame`` returns None but ``finished`` stays False, so the mixer
    keeps the child attached and the next fed chunk resumes playback.  The
    child is finished only after :meth:`end` once the buffer drains.

    ``hold_gaps``: a starving child plays silence instead, so a reply waiting
    on its next sentence stays one utterance (speech active, bed ducked, no
    event ack slipping in between, #304) and a held sub-frame tail joins the
    next clip without a fade.  Realtime speech keeps the default: the bed
    swells back between sentences.

    Fed from the realtime playout thread, read from discord.py's sender
    thread, cleared from the websocket recv thread — all state is behind a
    lock.
    """

    def __init__(self, name: str, *, gain: float = 1.0, fade_in_ms: int = 40, hold_gaps: bool = False):
        self.name = name
        self.gain = float(gain)
        self.is_speech = True
        self.hold_gaps = hold_gaps
        # Re-applied after every starvation gap so resume doesn't click.
        self.fade_frames = max(0, fade_in_ms // FRAME_LENGTH_MS)
        self._fade_done = 0
        self._buf = bytearray()
        self._ended = False
        self.starving = False  # the last frame read was a wait for audio, not audio
        self._lock = threading.Lock()

    def feed(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            if not self._ended:
                self._buf.extend(pcm)

    def end(self) -> None:
        self._ended = True

    def clear(self) -> None:
        """Drop buffered audio immediately (barge-in)."""
        with self._lock:
            self._buf.clear()

    def head(self, nbytes: int) -> bytes:
        """The first ``nbytes`` still buffered."""
        with self._lock:
            return bytes(self._buf[:nbytes])

    def prepend(self, pcm: bytes) -> None:
        """Put ``pcm`` ahead of what is buffered (the mixer's silence between speech items)."""
        if pcm:
            with self._lock:
                self._buf[:0] = pcm

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return len(self._buf)

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._ended and not self._buf

    @property
    def starved(self) -> bool:
        """Not ended and less than one frame buffered: silence (or nothing) plays now, though a
        held sub-frame tail still counts in :attr:`buffered_bytes`."""
        with self._lock:
            return not self._ended and len(self._buf) < FRAME_SIZE

    def read_frame(self) -> Optional[np.ndarray]:
        with self._lock:
            self.starving = not self._ended and len(self._buf) < FRAME_SIZE
            if len(self._buf) < FRAME_SIZE:
                if self._ended and self._buf:
                    chunk = bytes(self._buf) + b"\x00" * (FRAME_SIZE - len(self._buf))
                    self._buf.clear()
                elif self.hold_gaps and not self._ended:
                    numpy = _require_numpy()
                    return numpy.zeros(FRAME_SIZE // SAMPLE_WIDTH, dtype=numpy.float32)
                else:
                    # Starving (or fully drained): contribute nothing this
                    # tick; fade back in when audio resumes.
                    self._fade_done = 0
                    return None
            else:
                chunk = bytes(self._buf[:FRAME_SIZE])
                del self._buf[:FRAME_SIZE]

        np = _require_numpy()
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
        gain = self.gain
        if self.fade_frames and self._fade_done < self.fade_frames:
            self._fade_done += 1
            gain *= self._fade_done / self.fade_frames
        if gain != 1.0:
            samples = samples * gain
        return samples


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
        # one that was cut, ...): speech starting sooner than this after the last one ended starts
        # with silence. Speech layered over speech still playing and realtime speech (Grok Voice,
        # not ``hold_gaps``) start as they are.
        self._speech_gap = max(0.0, float(speech_gap_seconds))
        self._clock = clock
        self._speech_ended_at: Optional[float] = None
        self._ambient: Optional[MixerChild] = None
        self._speech: list[MixerChild] = []
        self._ambient_gain, self._duck_gain, self._speech_gain = float(ambient_gain), float(duck_gain), float(speech_gain)
        # Level of all speech together (barge-in ducking), and the level the last frame ended on.
        self._speech_level = self._speech_level_now = 1.0
        # When speech ends, ramp the ambient back up over this many frames instead of jumping.
        self._duck_release_frames = max(1, duck_release_ms // FRAME_LENGTH_MS)
        self._duck_release_left = 0
        self._closed = self._speech_active = False
        # discord.py keeps the bot's speaking indicator lit while its player sends frames, silent or
        # not, so an idle mixer (no bed, no speech, no attached speech stream) pauses the player and
        # new audio resumes it.
        self._pause_player: Optional[Callable[[], None]] = None
        self._resume_player: Optional[Callable[[], None]] = None
        self._player_paused = False
        # Called on the sender thread, under the lock (so it must not block), when speech turns
        # audible after silence: a call trace's "first audio" (gateway/call_policy/trace.py).
        self.on_speech_heard: Optional[Callable[[], None]] = None
        self._speech_heard = False
        # Told of every frame of speech and of its end, under the lock, to log how smoothly it played
        # (voice/playback_meter.py).
        self.meter: Optional[Any] = None
        # The cue lane (:meth:`play_cue`): a short sound played as is, outside the speech lane.
        self._cue, self._cue_pos = b"", 0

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

    def play_cue(self, pcm: bytes) -> None:
        """Play a short cue (the "heard you" tick) over whatever plays, replacing a cue still playing.
        It is not speech: it neither ducks the bed nor counts as speech ending for the speech gap."""
        with self._lock:
            if self._closed or not pcm:
                return
            self._cue, self._cue_pos = pcm + b"\x00" * (-len(pcm) % FRAME_SIZE), 0
            self._wake_player_locked()

    def _cue_frame_locked(self) -> Optional[bytes]:
        if self._cue_pos >= len(self._cue):
            return None
        self._cue_pos += FRAME_SIZE
        return self._cue[self._cue_pos - FRAME_SIZE:self._cue_pos]

    def _gap_silence_locked(self, head: Callable[[int], bytes]) -> bytes:
        """Silence to put ahead of new speech so at least ``speech_gap_seconds`` separates it from
        the speech that ended last, counting silence already at its start (the lead silence); b""
        for the first speech, speech after a long enough pause and speech layered over speech
        still playing. ``head(n)`` is the new speech's first ``n`` bytes."""
        if self._speech_gap <= 0 or self._speech_active or self._speech_ended_at is None:
            return b""
        short = self._speech_gap - (self._clock() - self._speech_ended_at)
        if short <= 0:
            return b""
        need = int(short * 1000 + 0.999) * BYTES_PER_MS
        return b"\x00" * (need - leading_silence_bytes(head(need)))

    def play_speech(self, pcm: bytes, *, gain: Optional[float] = None, fade_in_ms: int = 40) -> Optional[MixerChild]:
        """Layer a one-shot speech clip over the ambient bed (ducks ambient). Returns the clip (its
        :meth:`MixerChild.delivery` tells how far it got), or None when nothing was queued."""
        if not pcm:
            return None
        with self._lock:
            if self._closed:  # left voice while the reply decoded: nothing will ever drain it
                return None
            child = MixerChild(
                self._gap_silence_locked(lambda n: pcm[:n]) + pcm,
                gain=self._speech_gain if gain is None else float(gain), fade_in_ms=fade_in_ms,
            )
            self._speech.append(child)
            self._speech_active = True
            self._duck_release_left = 0
            if self._ambient is not None:
                self._ambient.gain = self._duck_gain
            self._wake_player_locked()
            return child

    def attach_speech_stream(self, child: StreamSpeechChild) -> None:
        """Attach (idempotent) a :class:`StreamSpeechChild`.

        The stream survives starvation gaps — it is removed only by
        :meth:`stop_speech` or once ``finished`` after ``child.end()``.
        Ducking engages per-frame while the stream is audible.
        """
        with self._lock:
            if self._closed or child in self._speech:
                return
            if child.hold_gaps:  # a reply or progress line; realtime speech keeps its own timing
                child.prepend(self._gap_silence_locked(child.head))
            self._speech.append(child)
            if child.hold_gaps:  # one utterance from the moment it is attached
                self._speech_active = True
                self._duck_release_left = 0
                if self._ambient is not None:
                    self._ambient.gain = self._duck_gain
            self._wake_player_locked()

    def speech_attached(self, child: StreamSpeechChild) -> bool:
        """True while ``child`` can still play: attached and the mixer open (``stop_speech``,
        ``cleanup`` or draining after ``end()`` detach it)."""
        with self._lock:
            return not self._closed and child in self._speech

    def detach_speech_stream(self, child: StreamSpeechChild) -> None:
        """Drop ``child`` and its unplayed audio now (idempotent); the duck releases when no
        other speech is left."""
        child.end()
        child.clear()
        with self._lock:
            if child in self._speech:
                self._speech.remove(child)
                if not self._speech and self._speech_active:
                    self._begin_duck_release_locked()

    def set_speech_level(self, level: float) -> None:
        """Scale all speech, not the bed, to ``level`` (1.0 = as played): someone talking over the
        bot ducks it. Ramps over the next frame, so the change never clicks."""
        with self._lock:
            self._speech_level = min(1.0, max(0.0, float(level)))

    @property
    def speech_active(self) -> bool:
        with self._lock:
            return self._speech_active

    def stop_speech(self) -> None:
        """Drop any in-flight speech immediately and release the duck."""
        with self._lock:
            self._speech.clear()
            self._begin_duck_release_locked()

    def _begin_duck_release_locked(self) -> None:
        if self._speech_active:  # the gap counts from here, after a cut item too
            self._speech_ended_at = self._clock()
        self._speech_active = self._speech_heard = False
        self._duck_release_left = self._duck_release_frames
        if self.meter is not None:
            self.meter.end()

    def _speech_level_ramp(self, size: int):
        """Per-sample speech gain for this frame: from where the last frame ended to the target."""
        start, self._speech_level_now = self._speech_level_now, self._speech_level
        if start == self._speech_level:
            return self._speech_level
        np = _require_numpy()
        return np.linspace(start, self._speech_level, size, dtype=np.float32)

    def _speech_frame_locked(self) -> Optional[np.ndarray]:
        """This tick's speech, or None. Drops exhausted one-shots; keeps starving streams
        (finished=False despite a None frame)."""
        acc: Optional[np.ndarray] = None
        still_live: list[MixerChild] = []
        starving, kind = True, ""
        for child in self._speech:
            frame = child.read_frame()
            if frame is None:
                if not child.finished:
                    still_live.append(child)
                continue
            starving = starving and getattr(child, "starving", False)
            kind = kind or getattr(child, "name", "clip")
            acc = frame if acc is None else acc + frame
            still_live.append(child)
        self._speech = still_live
        if acc is not None and self.meter is not None:
            self.meter.frame(kind, acc, starving)
        return acc

    def read(self) -> bytes:
        """One 20 ms mixed PCM frame (always FRAME_SIZE bytes) — never b"", which would stop
        discord.py's player; the mixer must run for the lifetime of the connection."""
        with self._lock:
            if self._closed:
                return SILENCE_FRAME
            # Ducking follows audibility: engaged while any child produced a
            # frame this tick, released as soon as none did — so a starving
            # realtime stream lets the ambient bed swell back between sentences.
            acc = self._speech_frame_locked()
            audible = acc is not None
            if acc is not None and (self._speech_level != 1.0 or self._speech_level_now != 1.0):
                acc = acc * self._speech_level_ramp(acc.size)
            if audible and not self._speech_heard and self.on_speech_heard is not None and acc.any():
                self._speech_heard = True  # lead and gap silence are not heard; the first sound is
                self.on_speech_heard()
            if audible:
                if not self._speech_active:
                    self._speech_active = True
                    self._duck_release_left = 0
                    if self._ambient is not None:
                        self._ambient.gain = self._duck_gain
            elif self._speech_active:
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
            cue = self._cue_frame_locked()
            if acc is None and cue is not None:
                return cue  # the cue alone, as is
            if cue is not None:
                acc = acc + _require_numpy().frombuffer(cue, dtype="<i2").astype("float32")
            if acc is None:
                # Idle. A starving speech stream stays attached and keeps the player running: its
                # feed() cannot wake a paused player. Pausing under the lock makes a concurrent
                # play_speech's resume always land after it (a paused player makes no reads).
                if not self._speech and self._pause_player is not None and not self._player_paused:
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
            self._speech.clear()
            self._speech_active = False
            if self.meter is not None:
                self.meter.end()


def ambient_bed_pcm(fx_cfg: dict) -> Optional[bytes]:
    """48k/stereo/s16le PCM for the ambient bed: a decodable ``ambient_path``, else synthesised;
    None when ``ambient_enabled`` is off."""
    if not fx_cfg.get("ambient_enabled"):
        return None
    pcm: Optional[bytes] = None
    path = (fx_cfg.get("ambient_path") or "").strip()
    if path and os.path.isfile(path):
        pcm = decode_to_pcm(path)
        if not pcm:
            logger.warning("Ambient file %s failed to decode; using synth bed", path)
    return pcm or synth_ambient_pcm()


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


HEARD_CUE_MS = 80


@functools.lru_cache(maxsize=1)
def heard_cue_pcm() -> bytes:
    """The "heard you" cue: an 80 ms soft tick (a 1.2 kHz tone with a 5 ms rise and an exponential
    fall), 48 kHz stereo s16le, built in pure Python so it needs neither numpy nor an asset file."""
    count = SAMPLE_RATE * HEARD_CUE_MS // 1000
    rise = SAMPLE_RATE * 5 // 1000
    frames = array.array("h")
    for i in range(count):
        envelope = min(1.0, i / rise) * math.exp(-5.0 * i / count)
        sample = int(0.22 * 32767 * envelope * math.sin(2 * math.pi * 1200.0 * i / SAMPLE_RATE))
        frames.extend((sample, sample))
    if sys.byteorder != "little":
        frames.byteswap()
    return frames.tobytes()
