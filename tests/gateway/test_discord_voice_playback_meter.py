"""How smoothly a call's speech played, in the log (``voice/playback_meter.py``): a gap where the audio
ran out mid-speech, a frame this machine sent late, and nothing for silence nobody hears as a gap.
"""

import asyncio
import logging

import pytest

from plugins.platforms.discord.voice.playback_meter import PlaybackMeter, measure


class Samples:
    def __init__(self, sound):
        self._sound = sound

    def any(self):
        return self._sound


SOUND, SILENCE = Samples(True), Samples(False)


class Speech:
    """Frames sent to a meter every 20 ms of a fake clock."""

    def __init__(self):
        self.now, self.played = 0.0, []
        self.meter = PlaybackMeter(self.played.append, clock=lambda: self.now)

    def send(self, frames, samples=SOUND, *, starving=False, every=0.02):
        for _ in range(frames):
            self.now += every
            self.meter.frame("reply", samples, starving)


def test_a_gap_is_where_the_audio_ran_out_and_came_back():
    speech = Speech()
    speech.send(10, SILENCE)  # the lead silence
    speech.send(50)
    speech.send(13, SILENCE, starving=True)
    speech.send(5, SILENCE)  # a pause in the voice itself
    speech.send(45)
    speech.send(40, SILENCE, starving=True)  # waited, then closed: heard as the end
    speech.meter.end()
    speech.meter.end()
    assert [p.describe() for p in speech.played] == [
        "kind=reply played_s=2.3 gaps=1 gap_ms=260 longest_gap_ms=260 gaps_at_s=1.0 late_frames=0 longest_frame_ms=20"]


def test_a_late_frame_is_counted_and_the_pause_between_two_replies_is_not():
    speech = Speech()
    speech.send(5)
    speech.send(1, every=0.15)
    speech.send(5)
    speech.meter.end()
    speech.now += 30
    speech.send(5)
    speech.meter.end()
    assert [(p.late_frames, round(p.longest_frame, 2)) for p in speech.played] == [(1, 0.15), (0, 0.02)]


@pytest.mark.asyncio
async def test_the_call_mixer_logs_each_stretch_of_speech(caplog):
    np = pytest.importorskip("numpy")
    from plugins.platforms.discord import voice_mixer as vm
    second = np.full(vm.SAMPLE_RATE * vm.CHANNELS, 900, dtype=np.int16).tobytes()
    mixer = vm.VoiceMixer()
    measure(mixer, 111)

    def play():  # discord.py's sender thread
        child = vm.StreamSpeechChild("streamed-speech", hold_gaps=True)
        child.feed(second)
        mixer.attach_speech_stream(child)
        for _ in range(60):  # one second of audio, then ten frames without any
            mixer.read()
        child.feed(second)
        child.end()
        for _ in range(60):
            mixer.read()
        mixer.play_speech(second)
        for _ in range(20):
            mixer.read()
        mixer.stop_speech()

    with caplog.at_level(logging.INFO, logger="plugins.platforms.discord.voice.playback_meter"):
        await asyncio.to_thread(play)
        await asyncio.sleep(0)
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2
    assert lines[0].startswith("Voice playback: guild=111 kind=streamed-speech played_s=2.2 gaps=1 gap_ms=200 "
                               "longest_gap_ms=200 gaps_at_s=1.0 ")
    assert lines[1].startswith("Voice playback: guild=111 kind=clip played_s=0.4 gaps=0 ")
