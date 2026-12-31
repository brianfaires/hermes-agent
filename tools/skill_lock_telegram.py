"""Send the user a Telegram approval request for a staged edit to a locked skill (fork).

When ``skill_manage`` stages a write that changes a user-locked skill, any agent (a Kanban worker,
a cron job, a subagent or an attended session) asks for approval in the owning profile's Telegram
home channel: one message per staged write, a picture of the diff and two buttons, Approve and
Reject. The caption also carries the exact ``/skills approve <id> <hash>`` command. The picture is
a page in GitHub's look (``agent.diff_html``: diff2html's stylesheet, pictured by pm's headless
Chromium): a small edit is one row with the old words struck out and the new ones marked, and lines
added, removed or rewritten are full rows. A change of more than 10 lines (added + removed) also
gets that page as an HTML file, sent right after the request (Telegram puts no buttons on a message
with two files). Without Chromium or diff2html, or when that render fails, ``agent.diff_image``
draws the picture (the same inline edits, long lines and context shortened) and no page is sent.

Nothing here applies or approves anything. Approve and Reject run the native ``/skills approve
<id> <hash>`` / ``/skills reject <id>`` command through the Telegram adapter (its ``sk:`` button
handler), which applies exactly the staged change only when the content hash still matches, and
never through ``approve all``. The lock is never touched.

The picture is what the user approves, so it shows the whole change or no request is sent: a
write whose effect cannot be previewed exactly (a patch that would not apply, an op missing its
arguments) gets none, and a change too big to draw goes as the full unified diff in a text file,
never a cut-off picture.

Delivery is best effort: no private Telegram home channel, an unsaved or unpreviewable write, or a
failed send returns None and the caller keeps its previous behaviour (an attended session's
inline prompt, or the staged result naming ``/skills diff``).
"""

from __future__ import annotations

import asyncio
import difflib
import html
import logging
import tempfile
import unicodedata
from pathlib import Path
from typing import Optional

from agent import diff_html
from agent.diff_image import missing_glyphs, render_png
from approval import skill_preview, write_approval as wa
from approval.context import _get_session_platform, _session_env
from gateway.config import Platform, load_gateway_config
from gateway.outbound import senders
from hermes_cli.profiles import current_profile_name
from hermes_cli.skill_write_review import record_hash
from tools.context import run_async
from tools.skill_manager_batch import _op_shape_error

logger = logging.getLogger(__name__)

_SEND_TIMEOUT_S = 60
# Telegram downscales a photo to 2560 px on its long side and refuses one past a 20:1 aspect ratio;
# a taller picture goes as a document, uncompressed.
_PHOTO_MAX_HEIGHT = 2560
# Past any of these the change goes as text: drawing it would be slow, huge or unreadable.
_PICTURE_MAX_HEIGHT = 8_000        # past this it is unreadable on a phone, and slow to compress
_PICTURE_MAX_CHARS = 64_000        # old + new, every file
_PICTURE_MAX_CHANGED_LINES = 120
_PICTURE_MAX_LINE = 1_000          # characters in one changed line
# The renderer compares every removed line of a block with every added one, word by word: bound
# (removed chars x added chars) per block. Prose costs ~20 ms per 1000-char pair; repetitive text
# up to ~1 s.
_PICTURE_MAX_PAIR_CHARS = 2_000_000
_PICTURE_MAX_CHANGED_CHARS = 10_000  # ~170 wrapped lines on the picture: about the height cap
_PICTURE_MAX_TOKEN = 200           # one unbroken run of characters in a changed line
_CAPTION_TEXT_MAX = 300            # gist / skill list, so the caption stays on the picture (1024)
_PAGE_MIN_CHANGED_LINES = 11       # "over 10 lines" (added + removed) also sends the HTML page
# Format characters inside emoji (the joiner in a family, the tags in a flag): the page shows each as its code point.
_EMOJI_FORMAT_CHARS = frozenset(map(chr, (0x200D, *range(0xE0020, 0xE0080))))
APPROVE_PREFIX = "sk:a:"
REJECT_PREFIX = "sk:r:"


def _origin() -> str:
    task = _session_env("HERMES_KANBAN_TASK").strip()
    if task:
        return f"Kanban card {task}"
    platform = (_get_session_platform() or "").strip()
    return f"{platform} session" if platform else "local session"


def _clip(text: str) -> str:
    return text if len(text) <= _CAPTION_TEXT_MAX else text[:_CAPTION_TEXT_MAX - 1] + "…"


def _caption(profile: str, locked: list[str], gist: str, pid: str, digest: str) -> str:
    def esc(text: str) -> str:
        return html.escape(text, quote=False)
    return (f"🔒 <b>Locked skill edit</b> · {esc(profile)} · {esc(_clip(', '.join(locked)))}\n"
            f"{esc(_clip(gist))}\n"
            f"From: {esc(_origin())}\n\n"
            f"Approve applies exactly this change once; the skill stays locked. Or send:\n"
            f"<code>/skills approve {esc(pid)} {esc(digest)}</code>\n"
            f"Reject: <code>/skills reject {esc(pid)}</code>")


def _png_height(png: bytes) -> int:
    return int.from_bytes(png[20:24], "big") if png[12:16] == b"IHDR" else 0


def _drawable(changes: list[tuple[str, str, str]]) -> bool:
    """Whether the picture stays cheap to draw and readable: bounded input, changed lines, line
    length and unbroken runs, and every changed character in the font."""
    if sum(len(old) + len(new) for _label, old, new in changes) > _PICTURE_MAX_CHARS:
        return False
    changed: list[str] = []
    pairs = 0
    for _label, old, new in changes:
        a, b = old.splitlines(), new.splitlines()
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag != "equal":
                changed += a[i1:i2] + b[j1:j2]
                pairs += sum(map(len, a[i1:i2])) * sum(map(len, b[j1:j2]))
    return (len(changed) <= _PICTURE_MAX_CHANGED_LINES and pairs <= _PICTURE_MAX_PAIR_CHARS
            and sum(map(len, changed)) <= _PICTURE_MAX_CHANGED_CHARS
            and all(len(line) <= _PICTURE_MAX_LINE for line in changed)
            and all(len(run) <= _PICTURE_MAX_TOKEN for line in changed for run in line.split())
            and not missing_glyphs("".join(changed)))  # a character drawn as an empty box hides the change


def _text_diff(changes: list[tuple[str, str, str]]) -> str:
    return "".join("".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{label}",
                                                f"b/{label}")) for label, old, new in changes)


def _symbol(ch: str) -> bool:
    """An emoji or other symbol that never reorders the text around it."""
    return unicodedata.category(ch) in ("So", "Sk") and unicodedata.bidirectional(ch) in ("ON", "L")


def _write_page(record: dict, changes: list[tuple[str, str, str]], title: str,
                folder: Path) -> tuple[Path | None, int, Path | None]:
    """``(page picture, its height, the page)`` in *folder*, the paths None when not made: the
    page only for a change of more than 10 lines, the picture only when it fits
    (``diff_html.MAX_HEIGHT``). Chromium has no way to say it drew an empty box, and a box hides the
    change: an emoji the fallback font lacks gets its code point beside it, and a change with any
    other such character gets neither. Nor does one with a format character (U+202E and kin) from
    outside an emoji: Chromium would reorder or hide what the approval binds."""
    try:
        if sum(len(old) + len(new) for _label, old, new in changes) > diff_html.MAX_DIFF_CHARS:
            raise diff_html.Unavailable("the change is too big to compare cheaply")
        removed, added = diff_html.changed_lines(changes)
        changed = "".join(removed + added)
        if any(unicodedata.category(ch) == "Cf" and ch not in _EMOJI_FORMAT_CHARS for ch in changed):
            raise diff_html.Unavailable("a changed line holds a direction or invisible format character")
        undrawable = missing_glyphs(changed)
        if not all(map(_symbol, undrawable)):
            raise diff_html.Unavailable("a changed character may not be drawable")
        page = diff_html.render(changes, title=title, footer=f"{len(added)} added · {len(removed)} removed",
                                name_symbols=undrawable)
    except diff_html.Unavailable as exc:
        logger.info("locked skill approval: no diff2html picture for %s (%s); drawing it instead", record["id"], exc)
        return None, 0, None
    except Exception:  # never lose the request over the picture: the drawn one stands in
        logger.warning("locked skill approval: diff2html picture for %s failed; drawing it instead", record["id"],
                       exc_info=True)
        return None, 0, None
    if page is None:
        return None, 0, None
    html_path = None
    if len(added) + len(removed) >= _PAGE_MIN_CHANGED_LINES:
        html_path = folder / f"skill-edit-{record['id']}.html"
        html_path.write_text(page.html, encoding="utf-8")
    png_path = None
    if page.png is not None:
        png_path = folder / f"skill-edit-{record['id']}.png"
        png_path.write_bytes(page.png)
    return png_path, page.height, html_path


def _write_media(record: dict, changes: list[tuple[str, str, str]], profile: str, locked: list[str],
                 folder: Path) -> tuple[Path, bool, Path | None]:
    """``(file, send it as a document, HTML page to send after it)``: the whole diff as a picture,
    or as a unified diff text file when it is too big to draw or cannot be drawn."""
    title = f"{profile} · {changes[0][0] if len(changes) == 1 else ', '.join(locked)}"
    png_path, height, html_path = _write_page(record, changes, f"{profile} · {', '.join(locked)}", folder)
    if png_path is not None:
        return png_path, height > _PHOTO_MAX_HEIGHT, html_path
    rendered = None
    try:
        if _drawable(changes):
            rendered = render_png(changes, title=title, max_height=_PICTURE_MAX_HEIGHT)
    except Exception:  # too tall, no Pillow or no DejaVu font: text instead, never lose the request
        logger.info("locked skill approval: no diff picture for %s; sending it as text", record["id"],
                    exc_info=True)
    if rendered is not None:
        path = folder / f"skill-edit-{record['id']}.png"
        path.write_bytes(rendered.png)
        return path, _png_height(rendered.png) > _PHOTO_MAX_HEIGHT, html_path
    path = folder / f"skill-edit-{record['id']}.diff.txt"
    path.write_text(_text_diff(changes), encoding="utf-8")
    return path, True, html_path


def _previewable_changes(record: dict) -> list[tuple[str, str, str]]:
    """The record's file changes when it is saved and the picture can show exactly what approving
    it applies; raises ``ValueError`` otherwise."""
    if wa.get_pending(wa.SKILLS, record.get("id", "")) is None:
        raise ValueError("the staged write was not saved")
    payload = record.get("payload") or {}
    for op in (payload.get("operations") or []) if payload.get("action") == "batch" else [payload]:
        if isinstance(op, dict) and (shape := _op_shape_error(op.get("action", ""), op)):
            raise ValueError(f"an operation would fail: {shape}")
    if not (changes := skill_preview.skill_pending_file_changes(record)):
        raise ValueError("it changes nothing")
    return changes


def _send_page(sender, pconfig, home, page: Path, pid: str) -> None:
    """The diff page, captionless, after the request it belongs to (its file name carries *pid*).
    Best effort: the request stands alone."""
    try:
        result = run_async(asyncio.wait_for(
            sender(pconfig, home.chat_id, "", thread_id=home.thread_id, media_files=[(str(page), False)],
                   force_document=True), _SEND_TIMEOUT_S))
    except Exception:
        logger.warning("locked skill approval: the diff page for %s was not sent", pid, exc_info=True)
        return
    if not (isinstance(result, dict) and result.get("success")):
        logger.warning("locked skill approval: the diff page for %s not delivered: %s", pid,
                       (result or {}).get("error") if isinstance(result, dict) else result)
        return
    logger.info("locked skill approval: diff page for %s sent as message %s", pid, result.get("message_id"))


def _private_chat(chat_id: object) -> bool:
    return str(chat_id).strip().isdigit()  # a user's private chat; groups and channels are negative


def request_on_telegram(record: dict, locked: list[str], gist: str) -> Optional[str]:
    """Send the approval request for staged write *record* (changing *locked*) to this profile's
    Telegram home channel. Returns the chat id it went to, or None when nothing was sent."""
    try:
        config = load_gateway_config()
        pconfig = config.platforms.get(Platform.TELEGRAM)
        home = config.get_home_channel(Platform.TELEGRAM)
        if pconfig is None or not pconfig.enabled or home is None or not _private_chat(home.chat_id):
            return None
        try:
            changes = _previewable_changes(record)
        except ValueError as exc:
            logger.info("locked skill approval: no request for %s: %s", record.get("id"), exc)
            return None
        sender, err = senders._plugin_standalone_sender("telegram")
        if err:
            logger.info("locked skill approval: no Telegram sender (%s)", err.get("error"))
            return None
        profile = current_profile_name("default") or "default"
        pid, digest = record["id"], record_hash(record)
        buttons = [[("✅ Approve", f"{APPROVE_PREFIX}{pid}:{digest}"), ("✖️ Reject", f"{REJECT_PREFIX}{pid}")]]
        with tempfile.TemporaryDirectory(prefix="skill-approval-") as tmp:
            media, as_document, page = _write_media(record, changes, profile, locked, Path(tmp))
            send = sender(pconfig, home.chat_id, _caption(profile, locked, gist, pid, digest),
                          thread_id=home.thread_id, media_files=[(str(media), False)],
                          force_document=as_document, **senders._optional_sender_kwargs(sender, buttons=buttons))
            result = run_async(asyncio.wait_for(send, _SEND_TIMEOUT_S))
            if page is not None and isinstance(result, dict) and result.get("success"):
                _send_page(sender, pconfig, home, page, pid)
    except Exception:
        logger.warning("locked skill approval: Telegram request for %s failed", record.get("id"), exc_info=True)
        return None
    if not (isinstance(result, dict) and result.get("success")):
        logger.warning("locked skill approval: Telegram request for %s not delivered: %s", record.get("id"),
                       (result or {}).get("error") if isinstance(result, dict) else result)
        return None
    logger.info("locked skill approval: request for %s (%s) sent to Telegram as message %s", pid, ", ".join(locked),
                result.get("message_id"))
    return str(home.chat_id)
