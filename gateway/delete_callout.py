"""The line of an approval request that names what a flagged command deletes, above the command (fork).

``approval.delete_targets`` works it out; here it becomes text in the chat's own markup.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from approval.delete_targets import DeleteSummary, Target


def inline_code(text: str) -> str:
    """Markdown inline code that *text* cannot close."""
    if "`" not in text:
        return f"`{text}`"
    fence = "`" * (max(map(len, re.findall("`+", text))) + 1)
    return f"{fence} {text} {fence}"


def _markdown_bold(text: str) -> str:
    return f"**{text}**"


def _html_bold(text: str) -> str:
    return f"<b>{html.escape(text)}</b>"


def _html_code(text: str) -> str:
    return f"<code>{html.escape(text)}</code>"


# (bold, inline code) per chat markup.
MARKUP: dict[str, tuple[Callable[[str], str], Callable[[str], str]]] = {
    "plain": (str, inline_code), "markdown": (_markdown_bold, inline_code), "html": (_html_bold, _html_code)}


def _line(target: Target, code: Callable[[str], str]) -> str:
    notes = [] if target.resolved else ["unresolved"]
    if target.note:
        notes.append(f"{target.note} {code(target.detail)}" if target.detail else target.note)
    return f"• {code(target.text)}" + (f" — {', '.join(notes)}" if notes else "")


def delete_callout(summary: DeleteSummary | None, markup: str = "markdown", *, measure: Callable[[str], int] = len,
                   limit: int | None = None) -> str:
    """The callout, or "" without a *summary*. Past *limit* it says how many deletes it leaves out."""
    if summary is None:
        return ""
    bold, code = MARKUP[markup]
    if not summary.targets:
        if summary.only_text_of:
            return f"🗑️ {bold('No delete found.')} The flagged text is only in {', '.join(map(code, summary.only_text_of))}."
        return f"🗑️ {bold('Could not work out what this deletes.')} Read the command."
    lines = [_line(target, code) for target in summary.targets]
    for shown in range(len(lines), -1, -1):
        left = len(lines) - shown
        more = [f"• {bold(f'{left} more')}: read the command"] if left else []
        text = "\n".join([f"🗑️ {bold('Deletes:')}", *lines[:shown], *more])
        if limit is None or measure(text) <= limit:
            break
    return text


def adapter_callout(adapter: Any, summary: DeleteSummary | None, limit: int | None = None) -> str:
    """The callout in *adapter*'s approval-card markup."""
    return delete_callout(summary, adapter._EA_CALLOUT_MARKUP, measure=adapter.message_len_fn, limit=limit)
