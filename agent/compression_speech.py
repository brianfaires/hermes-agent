"""Spoken assistant output at compression's summary-input boundaries.

On voice surfaces the assistant's real reply is the ``text`` argument of a ``text_to_speech`` call,
often with empty visible content. Summary input would otherwise see that reply only as capped tool
arguments (cut, object-shaped calls not at all) next to a delivery result full of audio paths, and
the static fallback only as "Called tool(s): text_to_speech". ``speech_view`` moves distinct speech
into the assistant's text before the native redaction and bounds run; the turns stay 1:1 so the
typed summarizer input still pairs every call with its result.
"""

import json
import re
from typing import Any

from session_rules.turns import _content_text_for_contains

TTS_TOOL = "text_to_speech"
SPOKEN_LABEL = "[Spoken assistant output]: "
# Replaces a speech call's delivery result: paths and durations are not conversation.
OMITTED_DELIVERY = "[spoken audio delivery omitted]"


def _cc():
    """``agent.context_compressor``, resolved lazily: it imports this module, and these helpers read
    its private tool-call parsers."""
    from agent import context_compressor
    return context_compressor


def spoken_text_key(text: str) -> str:
    """Formatting-insensitive key: links, bold/code markers and whitespace runs do not make speech distinct."""
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?<!\w)(\*\*|__|`)(\S(?:.*?\S)?)\1(?!\w)", r"\2", text)
    return " ".join(text.split())


def _spoken_text(tool_call: Any) -> str | None:
    """The complete ``text`` of a ``text_to_speech`` call; None for other tools or unparseable arguments."""
    name, raw = _cc()._extract_tool_call_name_and_args(tool_call)
    if name != TTS_TOOL:
        return None
    try:
        arguments = json.loads(raw)
    except ValueError:
        return None
    speech = arguments.get("text") if isinstance(arguments, dict) else None
    return speech if isinstance(speech, str) else None


def summary_text(message: dict[str, Any]) -> str:
    """An assistant message's visible content, plus each complete spoken text that is not a
    formatting-only duplicate of it."""
    # Lazy import: agent_runtime_helpers pulls heavy transitive imports.
    from agent.agent_runtime_helpers import strip_think_blocks

    content = message.get("content")
    visible = ("\n".join(_cc()._summary_part_text(part) for part in content if isinstance(part, (dict, str)))
               if isinstance(content, list) else _content_text_for_contains(content))
    # Strip reasoning here: an unterminated <think> block would otherwise swallow the speech appended after it.
    visible = strip_think_blocks(None, visible)
    seen = {spoken_text_key(visible)}
    parts = [visible] if visible else []
    for call in message.get("tool_calls") or ():
        speech = _spoken_text(call)
        if speech and (key := spoken_text_key(speech)) and key not in seen:
            parts.append(SPOKEN_LABEL + speech.strip())
            seen.add(key)
    return "\n".join(parts)


def _is_speech_call(tool_call: Any) -> bool:
    return _cc()._extract_tool_call_name_and_args(tool_call)[0] == TTS_TOOL


def _speech_call_without_text(tool_call: Any) -> dict[str, Any]:
    """A parsed speech call minus its spoken ``text`` and ``output_path``; other arguments (``voice_id``)
    stay for the native capped rendering. Object-shaped calls become dicts; the id keeps the pairing."""
    arguments = json.loads(_cc()._extract_tool_call_name_and_args(tool_call)[1])
    rest = {k: v for k, v in arguments.items() if k not in ("text", "output_path")}
    return {"id": _cc()._tc_get(tool_call, "id"), "type": "function",
            "function": {"name": TTS_TOOL, "arguments": json.dumps(rest, ensure_ascii=False)}}


def _delivers_audio(tool_call: Any) -> bool:
    """A speech call that synthesizes audio: spoken ``text``, or arguments too cut to parse. A parsed
    call without text (``find_voices``) is a lookup whose result is conversation."""
    name, raw = _cc()._extract_tool_call_name_and_args(tool_call)
    if name != TTS_TOOL:
        return False
    try:
        arguments = json.loads(raw)
    except ValueError:
        return True
    return not isinstance(arguments, dict) or isinstance(arguments.get("text"), str)


def _speech_call_ids(turns: list[dict[str, Any]]) -> set[str]:
    """Ids of speech calls whose results are audio deliveries."""
    ids = {
        str(_cc()._tc_get(call, "id") or "")
        for msg in turns if msg.get("role") == "assistant"
        for call in msg.get("tool_calls") or () if _delivers_audio(call)
    }
    ids.discard("")
    return ids


def _reports_failure(content: Any) -> bool:
    """A tool result that says synthesis failed: JSON with ``success: false`` or an ``error`` key."""
    text = _content_text_for_contains(content) if not isinstance(content, str) else content
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(result, dict) and (result.get("success") is False or "error" in result)


def _is_delivery_result(msg: dict[str, Any], speech_ids: set[str]) -> bool:
    """The result of a speech call that delivered audio; a failed synthesis keeps its native rendering."""
    return (msg.get("role") == "tool" and str(msg.get("tool_call_id") or "") in speech_ids
            and not _reports_failure(msg.get("content")))


def speech_view(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of ``turns`` (1:1, originals untouched) for summary input: a speaking assistant turn carries
    its distinct speech as text, its parsed speech calls carry no spoken text, and the results of
    successful deliveries no artifacts. A speech call whose arguments do not parse keeps them, for the
    native capped rendering; failed syntheses and ``find_voices`` results keep theirs."""
    speech_ids = _speech_call_ids(turns)
    view = []
    for msg in turns:
        calls = msg.get("tool_calls") or ()
        if _is_delivery_result(msg, speech_ids):
            msg = {**msg, "content": OMITTED_DELIVERY}
        elif msg.get("role") == "assistant" and any(map(_is_speech_call, calls)):
            msg = {**msg, "content": summary_text(msg), "tool_calls": [
                call if _spoken_text(call) is None else _speech_call_without_text(call) for call in calls]}
        view.append(msg)
    return view


def fallback_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``speech_view`` without speech delivery results, which the static fallback would otherwise list
    as completed tool actions ("generated audio")."""
    speech_ids = _speech_call_ids(turns)
    return [msg for msg in speech_view(turns) if not _is_delivery_result(msg, speech_ids)]


def fallback_assistant_actions(text: str, tool_names: list[str]) -> list[str]:
    """Static-fallback action lines: ordinary tool calls are named, and spoken content is kept even when
    the same message also called ordinary tools."""
    actions = []
    if any(name != TTS_TOOL for name in tool_names):
        actions.append("Called tool(s): " + ", ".join(tool_names[:6]))
    if text and (not tool_names or TTS_TOOL in tool_names):
        actions.append(text)
    return actions
