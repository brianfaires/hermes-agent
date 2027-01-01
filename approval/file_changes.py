"""What approving a protected-file write changes, as the approval request shows it (fork).

``tools.builtin.files.rehearsal`` works the changes out; the gate puts the text diff in the request's
command, where every surface shows it, and hangs the changes on the pending entry, from which a chat
that can send pictures draws them (``gateway.edit_approval_card``).
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass

from agent.redact import redact_sensitive_text

# As much of the diff as every surface's card holds next to the rest of the request.
_TEXT_MAX_CHARS = 1500


@dataclass(frozen=True)
class FileChange:
    """One file's exact text before and after; None where there is no file."""

    path: str
    before: str | None
    after: str | None


def _comparable(change: FileChange) -> tuple[str, str]:
    """Both texts as lines to compare. Line endings every line of both shares are not a change, so
    they are not shown; any other carriage return stays, and is drawn as its code point."""
    texts = [text for text in (change.before, change.after) if text is not None]
    if all(text.count("\r") == text.count("\n") == text.count("\r\n") for text in texts):
        texts = [text.replace("\r\n", "\n") for text in texts]
    before = texts.pop(0) if change.before is not None else ""
    return before, texts[0] if texts else ""


def shown(changes: Sequence[FileChange]) -> list[tuple[str, str, str]]:
    """``(label, before, after)`` per file with credentials masked. A change that masking, or an empty
    file, would leave invisible is said in words."""
    sections = []
    for change in changes:
        before, after = _comparable(change)
        old, new = (redact_sensitive_text(text, force=True, file_read=True) for text in (before, after))
        suffix = " (new file)" if change.before is None else " (deleted)" if change.after is None else ""
        if before != after and old == new:
            new += "\n(a masked value changes)\n"
        elif before == after:  # an empty file created or deleted
            old, new = ("(empty file)\n", "") if change.after is None else ("", "(empty file)\n")
        sections.append((change.path + suffix, old, new))
    return sections


def text_diff(changes: Sequence[FileChange]) -> str:
    """The changes as unified diff text, cut with a note past ``_TEXT_MAX_CHARS``. One edited file
    needs no header: the request already names it."""
    parts = []
    for (label, old, new), change in zip(shown(changes), changes, strict=True):
        lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1))[2:]
        lines = lines or ["(only line endings change)"]
        named = len(changes) > 1 or change.before is None or change.after is None
        parts.append("\n".join([*([label] if named else []), *lines]))
    text = "\n\n".join(parts)
    if len(text) <= _TEXT_MAX_CHARS:
        return text
    return f"{text[:_TEXT_MAX_CHARS]}\n… ({len(text) - _TEXT_MAX_CHARS} more characters of this change are not shown)"
