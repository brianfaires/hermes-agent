"""Cuts a finished reply into the clips a call plays back to back (``gateway/voice_reply.py``)."""

from __future__ import annotations

from speech.synthesis.streaming import SentenceChunker


def plan_reply_clips(text: str, *, min_len: int = 20, caps: tuple[int, ...] = (150, 300)) -> list[str]:
    """Cut a finished reply's spoken script into clips that play back to back as each lands: the
    first sentence alone (the shortest wait for first audio), then whole sentences packed up to a
    growing cap (150, then 300 characters). Each later clip then finishes synthesizing before the
    one ahead of it finishes playing, with few request seams. Sentences are never split; one
    longer than its cap is a clip of its own."""
    chunker = SentenceChunker(min_len=min_len)
    sentences = [s.strip() for s in chunker.feed(text) + chunker.flush() if s.strip()]
    if not sentences:
        return []
    clips, current = [sentences[0]], ""
    for sentence in sentences[1:]:
        cap = caps[min(len(clips) - 1, len(caps) - 1)]
        if current and len(current) + 1 + len(sentence) > cap:
            clips.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}" if current else sentence
    if current:
        clips.append(current)
    return clips
