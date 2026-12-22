"""Discord voice reception helpers.

Modules: ``receiver`` (``VoiceReceiver``: RTP capture, NaCl + DAVE decrypt, per-SSRC Opus decode,
silence-delimited utterances, PCM to WAV); ``speaker`` (who an unmapped voice SSRC belongs to when
Discord has not sent SPEAKING for it: the per-packet roster decision and how it folds into a buffer);
``streamed_reply`` (a call reply spoken clip by clip as it synthesizes, on one mixer speech stream);
``progress_lines`` (the queue that speaks a turn's short mid-turn commentary in the call);
``idle_nudges`` (spoken check-ins in a silent call before the inactivity timer leaves it);
``live_listen`` (how a call listens: live transcription per speaker, the end-of-utterance wait
from the gateway's listening policy, and the upload of a clip with no live transcript);
``delivery`` (the ledger of what the call actually heard of each spoken item, read by the next
model request).
"""

from plugins.platforms.discord.voice.receiver import VoiceReceiver
from plugins.platforms.discord.voice.speaker import note_packet_speaker, packet_speaker

__all__ = ["VoiceReceiver", "note_packet_speaker", "packet_speaker"]
