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

# Past this the text is cut, and says so. Below it a surface that cannot show all of it offers Deny only.
_TEXT_MAX_CHARS = 60_000


@dataclass(frozen=True)
class FileChange:
    """One file's exact text before and after; None where there is no file."""

    path: str
    before: str | None
    after: str | None


class NotShowable(Exception):
    """A change cannot be shown as text; the message says why, for the person asked."""


def _comparable(change: FileChange) -> tuple[str, str]:
    """Both texts as lines to compare. Line endings every line of both shares are not a change, so
    they are not shown; any other carriage return stays, and is drawn as its code point."""
    texts = [text for text in (change.before, change.after) if text is not None]
    if all(text.count("\r") == text.count("\n") == text.count("\r\n") for text in texts):
        texts = [text.replace("\r\n", "\n") for text in texts]
    before = texts.pop(0) if change.before is not None else ""
    return before, texts[0] if texts else ""


def shown(changes: Sequence[FileChange]) -> list[tuple[str, str, str]]:
    """``(label, before, after)`` per file with credentials masked; a file whose change that would hide
    altogether, or an empty file, says so in words."""
    sections = []
    for change in changes:
        before, after = _comparable(change)
        old, new = _masked(before), _masked(after)
        suffix = " (new file)" if change.before is None else " (deleted)" if change.after is None else ""
        if before != after and old == new:
            new += "\n(a masked value changes)\n"
        elif before == after:  # an empty file created or deleted
            old, new = ("(empty file)\n", "") if change.after is None else ("", "(empty file)\n")
        sections.append((change.path + suffix, old, new))
    return sections


def _masked(text: str) -> str:
    return redact_sensitive_text(text, force=True, file_read=True)


def not_fully_shown(changes: Sequence[FileChange]) -> str:
    """Why :func:`shown` leaves part of the change out, for the person asked; empty when it does not.
    Masking can cover several lines, so every line that changes must still be there."""
    for before, after in map(_comparable, changes):
        for text, other in ((before, after), (after, before)):
            kept, lines = set(_masked(text).split("\n")), text.split("\n")
            matcher = difflib.SequenceMatcher(None, lines, other.split("\n"))
            if any(line not in kept for tag, i, j, *_ in matcher.get_opcodes() if tag != "equal" for line in lines[i:j]):
                return "part of it looks like a credential and is masked"
    return ""


def text_diff(changes: Sequence[FileChange], asked: str = "") -> str:
    """The changes as unified diff text. Each file is named, except an edit of *asked*, the one file the
    request names already. Lines are split at newlines alone, so a changed line ending shows."""
    parts = []
    for (label, old, new), change in zip(shown(changes), changes, strict=True):
        lines = list(difflib.unified_diff(old.split("\n"), new.split("\n"), lineterm="", n=1))[2:]
        if lines[-1] == " ":  # the empty end of an unchanged last line
            lines.pop()
        parts.append("\n".join(lines if label == change.path == asked else [label, *lines]))
    text = "\n\n".join(parts)
    if len(text) <= _TEXT_MAX_CHARS:
        return text
    return f"{text[:_TEXT_MAX_CHARS]}\n… ({len(text) - _TEXT_MAX_CHARS} more characters of this change are not shown)"
