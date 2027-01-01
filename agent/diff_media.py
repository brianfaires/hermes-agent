"""The picture, page or text file an approval request shows a change with (fork).

Shared by the locked-skill request (``tools.skill_lock_telegram``) and the protected-file request
(``gateway.edit_approval_card``). The picture is a page in GitHub's look (``agent.diff_html``); a change
of more than 10 lines (added + removed) also gets that page as an HTML file. Without Chromium or
diff2html, or when that render fails, ``agent.diff_image`` draws the picture and there is no page. A
change too big to draw, or with a character that cannot be drawn, is the full unified diff in a text
file: never a cut-off picture.
"""

from __future__ import annotations

import difflib
import logging
import unicodedata
from pathlib import Path

from agent import diff_html
from agent.diff_image import missing_glyphs, render_png
from agent.redact_approval_display import reveal_hidden

logger = logging.getLogger(__name__)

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
_PAGE_MIN_CHANGED_LINES = 11       # "over 10 lines" (added + removed) also sends the HTML page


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
    """An emoji or other symbol."""
    return unicodedata.category(ch) in ("So", "Sk")


def _write_page(changes: list[tuple[str, str, str]], title: str, stem: str,
                folder: Path) -> tuple[Path | None, int, Path | None]:
    """``(page picture, its height, the page)`` of the revealed *changes* in *folder*, the
    paths None when not made: the page only for a change of more than 10 lines, the picture only
    when it fits (``diff_html.MAX_HEIGHT``). Chromium has no way to say it drew an empty box, and a box hides the
    change: an emoji the fallback font lacks gets its code point beside it, and a change with any
    other such character gets neither."""
    try:
        if sum(len(old) + len(new) for _label, old, new in changes) > diff_html.MAX_DIFF_CHARS:
            raise diff_html.Unavailable("the change is too big to compare cheaply")
        removed, added = diff_html.changed_lines(changes)
        undrawable = missing_glyphs("".join(removed + added))
        if not all(map(_symbol, undrawable)):
            raise diff_html.Unavailable("a changed character may not be drawable")
        page = diff_html.render(changes, title=title, footer=f"{len(added)} added · {len(removed)} removed",
                                name_symbols=undrawable)
    except diff_html.Unavailable as exc:
        logger.info("no diff2html picture for %s (%s); drawing it instead", stem, exc)
        return None, 0, None
    except Exception:  # never lose the request over the picture: the drawn one stands in
        logger.warning("diff2html picture for %s failed; drawing it instead", stem, exc_info=True)
        return None, 0, None
    if page is None:
        return None, 0, None
    html_path = None
    if len(added) + len(removed) >= _PAGE_MIN_CHANGED_LINES:
        html_path = folder / f"{stem}.html"
        html_path.write_text(page.html, encoding="utf-8")
    png_path = None
    if page.png is not None:
        png_path = folder / f"{stem}.png"
        png_path.write_bytes(page.png)
    return png_path, page.height, html_path


def write_media(changes: list[tuple[str, str, str]], *, title: str, page_title: str, stem: str,
                folder: Path) -> tuple[Path, bool, Path | None]:
    """``(file, send it as a document, HTML page to send after it)`` for the ``(label, old, new)``
    *changes*, written to *folder* as ``<stem>.*``: the whole diff as a picture, or as a unified diff
    text file when it is too big to draw or cannot be drawn. Hidden and reordering characters are
    revealed here, before any of the three is made."""
    changes = [(reveal_hidden(label), reveal_hidden(old), reveal_hidden(new)) for label, old, new in changes]
    png_path, height, html_path = _write_page(changes, reveal_hidden(page_title), stem, folder)
    if png_path is not None:
        return png_path, height > _PHOTO_MAX_HEIGHT, html_path
    rendered = None
    try:
        if _drawable(changes):
            rendered = render_png(changes, title=reveal_hidden(title), max_height=_PICTURE_MAX_HEIGHT)
    except Exception:  # too tall, no Pillow or no DejaVu font: text instead, never lose the request
        logger.info("no diff picture for %s; sending it as text", stem, exc_info=True)
    if rendered is not None:
        path = folder / f"{stem}.png"
        path.write_bytes(rendered.png)
        return path, _png_height(rendered.png) > _PHOTO_MAX_HEIGHT, html_path
    path = folder / f"{stem}.diff.txt"
    path.write_text(_text_diff(changes), encoding="utf-8")
    return path, True, html_path
