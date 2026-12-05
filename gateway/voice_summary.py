"""Session-only, deterministic spoken extracts after confirmed final text delivery."""

import asyncio
import contextlib
import logging
import os
import re
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass

from tools.tts_text_normalize import prepare_spoken_text


def extract_summary(text: str) -> str:
    """First two readable sentences, capped at a whole word within 500 characters."""
    if not text or text.strip() in {'[SILENT]', '(empty)'}:
        return ''
    # Inline code and media directives are not a spoken summary, even if their labels are readable.
    text = re.sub(r'(?m)^(?: {4}| {0,3}\t)(?![ \t]*(?:[-*+]|\d+[.)])\s)[^\n]*(?:\n|$)', ' ', text)
    text = re.sub(r'```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|`[^`]*`', ' ', text)
    text = re.sub(r'\[\[(?:audio_as_voice|as_document)\]\]|!\[[^\]]*\]\([^)]*\)', ' ', text)
    spoken = prepare_spoken_text(text, max_chars=None)
    for index, boundary in enumerate(re.finditer(r'''[.!?]["'\u201d\u2019)\]]*(?=\s|$)''', spoken)):
        if index == 1:
            spoken = spoken[:boundary.end()]
            break
    if len(spoken) > 500:
        spoken = spoken[:501].rsplit(' ', 1)[0] if ' ' in spoken[:501] else ''
    return spoken.strip() if any(c.isalnum() for c in spoken) else ''


async def summary_command(runner, event, args: str) -> str:
    """Handle the summary namespace before the legacy voice toggle can run."""
    words = args.split()
    if len(words) != 2 or words[1] not in {'on', 'off', 'status'}:
        return 'Usage: /voice summary on|off|status'
    entry = await runner.async_session_store.get_or_create_session(event.source)
    key, sid = entry.session_key, entry.session_id
    if words[1] != 'status':
        if not runner.session_store.set_voice_summary(key, sid, words[1] == 'on'):
            return 'Session changed; repeat /voice summary on|off|status.'
    enabled = runner.session_store.voice_summary_enabled(key, sid)
    return (f'Spoken summaries: {"on" if enabled else "off"} (session-only). '
            'Uses the first two readable sentences, up to 500 characters. '
            'No change to full-response read-aloud settings.')


@dataclass
class SummaryTurn:
    """Identity captured before turn work; a best-effort attempt belongs to this turn alone."""

    session_key: str
    session_id: str
    generation: int
    attempted: bool = False
    silent: bool = False

    def current(self, runner) -> bool:
        return (not self.silent and bool(self.session_key and self.session_id) and self.generation is not None
                and runner._is_session_run_current(self.session_key, self.generation) is True
                and runner.session_store.voice_summary_enabled(self.session_key, self.session_id) is True)


@dataclass
class SummaryScope:
    """One outer handler's live leaf; recursive queued turns replace it without touching results."""

    turn: SummaryTurn | None = None


summary_scope: ContextVar[SummaryScope | None] = ContextVar('voice_summary_scope', default=None)


def current_summary_turn() -> SummaryTurn | None:
    scope = summary_scope.get()
    return scope.turn if scope is not None else None


def begin_summary_turn(session_key, session_id, generation) -> None:
    scope = summary_scope.get()
    if scope is not None:
        scope.turn = SummaryTurn(session_key, session_id, generation)


def _remove_paths(result) -> None:
    paths, requested = result
    for path in set(paths) | ({requested} if requested else set()):
        with contextlib.suppress(OSError):
            os.remove(path)


def _remove_finished_synthesis(task) -> None:
    # Shielded synthesis may finish after its owner is cancelled (including its worker thread).
    if not task.cancelled():
        with contextlib.suppress(Exception):
            _remove_paths(task.result())


async def speak_summary(runner, adapter, source, turn, text, metadata, reply_to) -> None:
    """Await a confirmed final's one-shot speech; callers supply positive text delivery evidence."""
    if not isinstance(turn, SummaryTurn) or turn.attempted or adapter is None:
        return
    result = ([], None)
    try:
        if not turn.current(runner):
            return
        spoken = extract_summary(text)
        if not spoken:
            return
        turn.attempted = True  # Claim before any await, including concurrent delivery paths.
        synthesis = asyncio.create_task(adapter._synthesize_auto_tts(spoken, source))
        try:
            result = await asyncio.shield(synthesis)
        except asyncio.CancelledError:
            synthesis.add_done_callback(_remove_finished_synthesis)
            raise
        for path in result[0]:
            if not turn.current(runner):
                break
            try:
                await adapter.send_voice(chat_id=source.chat_id, audio_path=path,
                                         metadata=metadata, reply_to=reply_to)
            except Exception:
                logging.getLogger(__name__).debug('Spoken summary chunk failed')
    except Exception:
        # Do not expose provider errors or content; text delivery remains successful.
        logging.getLogger(__name__).debug('Spoken summary failed')
    finally:
        _remove_paths(result)


def certain_stream(consumer, text: str) -> bool:
    """Legacy/unknown receipts cannot authorize speech, even if they suppress duplicate text."""
    if consumer is None or getattr(consumer, 'delivery_uncertain', False) is not False:
        return False
    matcher = getattr(consumer, 'delivered_final_matches', None)
    try:
        durable = getattr(consumer, 'has_durably_delivered_text', None)
        if callable(durable) and durable(text) is True:
            return True
        return (callable(matcher) and matcher(text) is True
                and (getattr(consumer, 'final_content_delivered', False) is True
                     or getattr(consumer, 'final_response_sent', False) is True))
    except Exception:
        return False


def arm_final_summary(runner, event, turn) -> None:
    """Bounded in-memory handoff to normal/authority delivery; never persisted for recovery.

    The raw inbound id survives authority's event copies, unlike arbitrary event attributes.
    This is a handoff table, not dedup: the shared SummaryTurn owns its one-shot state.
    """
    inbound = event.ledger_message_id or event.message_id
    if not isinstance(turn, SummaryTurn) or not inbound or turn.attempted:
        return
    pending = getattr(runner, '_pending_voice_summaries', None)
    if pending is None:
        pending = runner._pending_voice_summaries = OrderedDict()
    pending[(turn.session_key, str(inbound))] = turn
    while len(pending) > 128:
        pending.popitem(last=False)


def take_final_summary(runner, event, session_key):
    pending = getattr(runner, '_pending_voice_summaries', None)
    if not isinstance(pending, OrderedDict):
        return None
    inbound = event.ledger_message_id or event.message_id
    return pending.pop((session_key, str(inbound)), None)
