"""Draw a file diff the way a GitHub pull request shows it, for a phone: a static page, screenshotted
by headless Chromium.

The locked-skill approval request (``tools.skill_lock_telegram``) sends the PNG, plus the page
itself when the change is bigger than a glance. :func:`diff_body` builds the rows here, in markup
that uses diff2html's CSS classes, so diff2html's stylesheet gives them GitHub's look (none of its
JavaScript runs). A small edit is one row, the old words struck out and the new ones marked beside
them; lines added, removed or rewritten are full rows. The pairing and word matching are the drawn
picture's (``agent.diff_image``), stricter about prose that only shares its spaces, and nothing is
cut short. A change that would draw nothing (trailing spaces,
``\\r``, a control character, the final newline) gets a visible mark.

Both tools come from pm: ``chromium`` (the browser tools' build, through
``hermes_cli.browser_runtime``) and ``diff2html``. When either is missing, or Chromium fails,
:func:`render` raises :class:`Unavailable` and the caller draws its own picture
(``agent.diff_image``).

One throwaway Chromium per call, driven over ``--remote-debugging-pipe`` (no port, nothing another
local process can attach to), in a fresh profile and a minimal environment (no Hermes secrets). It
loads the page (stylesheet inline, no script) with JavaScript off and screenshots it. The page sent
with the picture is the page the picture shows.
"""

from __future__ import annotations

import base64
import difflib
import html
import itertools
import json
import math
import os
import re
import selectors
import signal
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from agent.diff_image import PAIR_THRESHOLD, Seg, inline_segments, pair_lines, similarity, tokens
from hermes_constants import socket_safe_tmpdir

# CSS px: about a phone's width, so a picture shown full width in a chat reads at the page's own
# 13 px. Rendered at 2.25x: 1080 px wide, the size Telegram keeps for a photo.
VIEWPORT_WIDTH = 480
SCALE = 2.25
MAX_HEIGHT = 16_000         # px at SCALE; past this a phone picture is unreadable
MAX_PNG_BYTES = 10_000_000  # Telegram's photo upload limit
MAX_DIFF_CHARS = 400_000    # the change as unified diff text
# Lines compared, old + new, every section. difflib's matcher grows faster than quadratically on
# lines that repeat just under its junk threshold: 4,000 is under half a second at worst, 10,000
# over half a minute.
MAX_DIFF_LINES = 4_000
TIMEOUT_S = 30.0
CONTEXT = 1                 # unchanged lines around a change: long prose lines are tall on a phone

# Work spent telling edited lines from rewritten ones, whole page and one block (_LineMatcher's
# units, about 0.3 µs each). Past it the lines still show, as full rows.
MAX_MATCH_WORK = 6_000_000
MAX_BLOCK_MATCH_WORK = 2_000_000
_MIN_EDIT_WORK = 200          # the least an edited line costs to confirm

# GitHub's light colours, then the layout. diff2html lays a line out for a desktop: one unwrapped
# row with a horizontal scrollbar, and no strikethrough. On a phone-width picture every changed
# character must be visible, so the code wraps (its own spaces kept), word highlights wrap with it,
# and the two line-number columns shrink to fit beside it. `.mark` is a stand-in for a character
# that draws nothing (inline-block: a strike line would cover it).
_PAGE_CSS = """
:root{--d2h-del-bg-color:#ffebe9;--d2h-ins-bg-color:#e6ffec;--d2h-del-highlight-bg-color:#ffc1c0;--d2h-ins-highlight-bg-color:#abf2bc;--d2h-del-border-color:#ffc1c0;--d2h-ins-border-color:#abf2bc}
html,body{margin:0;background:#fff}
body{padding:10px 8px;font-family:-apple-system,"Segoe UI","DejaVu Sans",Helvetica,Arial,sans-serif;color:#1f2328}
.title{font-weight:600;font-size:15px;margin:2px 2px 10px;overflow-wrap:anywhere}
.d2h-wrapper{text-align:left}
.d2h-file-wrapper{margin-bottom:12px;border-radius:6px}
.d2h-file-header{padding:6px 8px;height:auto}
.d2h-file-name{white-space:normal;overflow-wrap:anywhere}
.d2h-file-diff{overflow:visible}
.d2h-diff-table{font-family:"DejaVu Sans Mono",Menlo,Consolas,monospace;font-size:13px;line-height:1.45}
.d2h-code-linenumber{width:6em;font-size:11px}
.d2h-code-linenumber .line-num1,.d2h-code-linenumber .line-num2{width:2.8em;padding:0 .2em}
.d2h-code-line{display:block;width:auto;padding:1px 6px 1px 6.8em;white-space:normal}
.d2h-code-line-prefix{white-space:pre;padding-right:.35em}
.d2h-code-line-ctn{display:inline;width:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word}
.d2h-code-line del,.d2h-code-line ins{display:inline;margin-top:0;padding:0 1px;-webkit-box-decoration-break:clone;box-decoration-break:clone}
.d2h-code-line del{text-decoration:line-through;text-decoration-color:#cf222e}
.d2h-code-line ins{text-decoration:none}
.mark{display:inline-block;color:#0550ae}
.footer{margin:6px 2px 0;font:12px "DejaVu Sans Mono",monospace;color:#59636e}
"""


class Unavailable(RuntimeError):
    """No picture from this renderer: Chromium or diff2html is missing, or the render failed."""


@dataclass(frozen=True)
class DiffPage:
    html: str            # the self-contained page (stylesheet inline, no script)
    png: bytes | None    # its screenshot; None when it would pass MAX_HEIGHT or MAX_PNG_BYTES
    height: int          # PNG height in px (0 without one)


def unified_diff(sections: list[tuple[str, str, str]], context: int = CONTEXT) -> str:
    """A git-style unified diff of ``(label, old, new)`` sections, one file per changed one."""
    _check_lines(sections)
    out = []
    for label, old, new in sections:
        if old == new:
            continue
        rows = difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{label}", f"b/{label}", n=context)
        # A last line without a newline is marked as git marks it, so adding or dropping only that
        # newline still shows as a change.
        body = "".join(row if row.endswith("\n") else f"{row}\n\\ No newline at end of file\n" for row in rows)
        out.append(f"diff --git a/{label} b/{label}\n{body}")
    return "".join(out)


def changed_lines(sections: list[tuple[str, str, str]]) -> tuple[list[str], list[str]]:
    """``(removed lines, added lines)``, every section: the ``-`` and ``+`` rows of the diff the
    page draws, so a line edited in place counts as one of each (difflib's own matcher, whose junk heuristic keeps repetitive text cheap)."""
    _check_lines(sections)
    removed: list[str] = []
    added: list[str] = []
    for _label, old, new in sections:
        if old == new:
            continue
        rows = difflib.unified_diff(old.splitlines(True), new.splitlines(True), n=0)
        for row in itertools.islice(rows, 2, None):  # past the ---/+++ header
            if row[0] in "+-":
                (added if row[0] == "+" else removed).append(row[1:].rstrip("\r\n"))
    return removed, added


def _check_lines(sections: list[tuple[str, str, str]]) -> None:
    # Counted as the diff splits them: str.splitlines also breaks on \r, \f, \x1c-\x1e, \x85, \u2028...
    lines = sum(len(old.splitlines()) + len(new.splitlines()) + 2 for _label, old, new in sections if old != new)
    if lines > MAX_DIFF_LINES:
        raise Unavailable(f"{lines} lines to compare (limit {MAX_DIFF_LINES})")


def line_counts(sections: list[tuple[str, str, str]]) -> tuple[int, int]:
    """``(lines added, lines removed)``, every section."""
    removed, added = changed_lines(sections)
    return len(added), len(removed)


def diff_body(sections: list[tuple[str, str, str]], context: int = CONTEXT) -> str:
    """The page's body for ``(label, old, new)`` sections: one file block per changed section, every
    changed line in full with *context* unchanged lines around it."""
    _check_lines(sections)
    matcher = _LineMatcher()
    files = "".join(
        f'<div class="d2h-file-wrapper"><div class="d2h-file-header"><span class="d2h-file-name-wrapper">'
        f'<span class="d2h-file-name">{_visible(label)}</span></span></div>'
        f'<div class="d2h-file-diff"><table class="d2h-diff-table"><tbody class="d2h-diff-tbody">'
        f'{"".join(_file_rows(old.splitlines(True), new.splitlines(True), context, matcher))}'
        f"</tbody></table></div></div>"
        for label, old, new in sections if old != new)
    return f'<div class="d2h-wrapper">{files}</div>'


def _file_rows(old: list[str], new: list[str], context: int, matcher: _LineMatcher) -> Iterator[str]:
    end = None  # the old line the previous hunk stopped at
    for group in difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(context):  # as changed_lines compares
        if end is not None:
            hidden = group[0][1] - end
            yield _row("d2h-info", "", "", "", f"⋯ {hidden} unchanged line{'' if hidden == 1 else 's'}")
        end = group[-1][2]
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for i, j in zip(range(i1, i2), range(j1, j2)):
                    yield _row("d2h-cntx", i + 1, j + 1, " ", _visible(new[j].removesuffix("\n")))
                    yield _no_final_newline(old, new, i, j)
            else:
                yield from _block_rows(old, new, (i1, i2, j1, j2), matcher)


def _block_rows(old: list[str], new: list[str], block: tuple[int, int, int, int],
                matcher: _LineMatcher) -> Iterator[str]:
    """A changed block: an edited line as one row; between those, removed rows, then added ones."""
    i1, i2, j1, j2 = block
    removed: list[str] = []
    added: list[str] = []
    matcher.start_block()
    for a, b in pair_lines(old[i1:i2], new[j1:j2], matcher.edited, in_step=False,
                           give_up=matcher.spent):
        i, j = None if a is None else i1 + a, None if b is None else j1 + b
        if j is None:
            removed += [_row("d2h-del", i + 1, "", "-", _whole_line(old[i])), _no_final_newline(old, new, i, None)]
        elif i is None:
            added += [_row("d2h-ins", "", j + 1, "+", _whole_line(new[j])), _no_final_newline(old, new, None, j)]
        else:
            yield from removed + added
            removed, added = [], []
            yield _row("d2h-change", i + 1, j + 1, "±", _edited_line(old[i], new[j]))
            yield _no_final_newline(old, new, i, j)
    yield from removed + added


class _LineMatcher:
    """Tells an edited line from a rewritten one: alike enough for the drawn picture's pairing, and
    in its words alone. The picture counts spaces and the newline as matches, so there two lines of
    prose with no word in common can pass as one edited line. A replaced one-word line is an edit."""

    def __init__(self):
        self._page_left, self._block_left = MAX_MATCH_WORK, 0
        self._parsed: dict[str, tuple[int, list[str], Counter[str]]] = {}

    def start_block(self) -> None:
        self._block_left = min(self._page_left, MAX_BLOCK_MATCH_WORK)

    def spent(self) -> bool:
        """Too little left to find another edited line (that costs over _MIN_EDIT_WORK) in this
        block: its other lines show as full rows."""
        return self._block_left <= _MIN_EDIT_WORK

    def _spend(self, units: int) -> bool:
        if units > self._block_left:
            return False
        self._block_left -= units
        self._page_left -= units
        return True

    def _parse(self, line: str) -> tuple[int, list[str], Counter[str]]:
        if line not in self._parsed:
            found = tokens(line)
            words = [token for token in found if not token.isspace()]
            self._parsed[line] = len(found), words, Counter(words)
        return self._parsed[line]

    def edited(self, old: str, new: str) -> bool:
        if self._block_left <= 0:
            return False
        old_size, old_words, old_counts = self._parse(old)
        new_size, new_words, new_counts = self._parse(new)
        if not len(old_words) == len(new_words) == 1:
            total = len(old_words) + len(new_words)
            if not self._spend(20 + total):
                self._block_left = 0  # nothing more fits: the rest of a big block costs one test a pair
                return False
            # Words in common in any order: no alignment can match more, and most lines stop here.
            if 2 * (old_counts & new_counts).total() < PAIR_THRESHOLD * total:
                return False
        if not self._spend(_MIN_EDIT_WORK + old_size * new_size):
            return False
        return (similarity(old, new) >= PAIR_THRESHOLD
                and (len(old_words) == len(new_words) == 1
                     or difflib.SequenceMatcher(None, old_words, new_words, autojunk=False).ratio() >= PAIR_THRESHOLD))


def _edited_line(old: str, new: str) -> str:
    """One line, its edit marked in place."""
    segs = inline_segments(old.removesuffix("\n"), new.removesuffix("\n"), None)
    if old.endswith("\n") != new.endswith("\n"):
        segs.append(Seg("\n", "del" if old.endswith("\n") else "add"))
    out = []
    for n, seg in enumerate(segs):
        if seg.kind == "same":
            out.append(_visible(seg.text))
            continue
        tag = "del" if seg.kind == "del" else "ins"
        line_ends = all(later.kind not in ("same", seg.kind) for later in segs[n + 1:])
        out.append(f"<{tag}>{_changed_text(seg.text, line_ends)}</{tag}>")
    return "".join(out)


def _whole_line(line: str) -> str:
    return _changed_text(line.removesuffix("\n"), True)


def _changed_text(text: str, line_ends: bool) -> str:
    """Changed text as HTML, with what would draw nothing made visible: tabs, spaces with no word
    beside them or at the end of the line, and a run of nothing but combining characters."""
    if text and all(unicodedata.category(ch)[0] == "M" for ch in text):
        return "".join(_mark(f"U+{ord(ch):04X}") for ch in text)
    shown = len(text.rstrip()) if line_ends or text.isspace() else len(text)
    return (_visible(text[:shown]).replace("\t", f"{_mark('→')}\t")
            + "".join(_SPACE_MARKS.get(ch) or _visible(ch) for ch in text[shown:]))


def _visible(text: str) -> str:
    """*text* as HTML, a character that draws nothing or redirects text as a mark: ␍ for a control
    character, else its code point."""
    return _NOT_ASCII_TEXT.sub(_visible_character, html.escape(text))


def _visible_character(match: re.Match[str]) -> str:
    ch = match.group()
    if ch < " ":
        return _mark(chr(0x2400 + ord(ch)))
    if ch == "\x7f":
        return _mark("␡")
    if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zs", "Zl", "Zp"):
        return _mark(f"U+{ord(ch):04X}")
    return ch


def _mark(text: str) -> str:
    return f'<span class="mark">{text}</span>'


_NOT_ASCII_TEXT = re.compile(r"[^\t\x20-\x7e]")
_SPACE_MARKS = {" ": _mark("·"), "\t": f"{_mark('→')}\t", "\n": _mark("↵")}


def _no_final_newline(old: list[str], new: list[str], i: int | None, j: int | None) -> str:
    """git's marker row after old line *i* / new line *j* when it ends its file without a newline,
    coloured for the side that lacks it; "" otherwise."""
    before = i is not None and i == len(old) - 1 and not old[i].endswith("\n")
    after = j is not None and j == len(new) - 1 and not new[j].endswith("\n")
    if not before and not after:
        return ""
    cls = "d2h-cntx" if before and after else "d2h-del" if before else "d2h-ins"
    return _row(cls, "", "", "\\", "No newline at end of file")


def _row(cls: str, old_number: int | str, new_number: int | str, prefix: str, content: str) -> str:
    return (f'<tr><td class="d2h-code-linenumber {cls}"><div class="line-num1">{old_number}</div>'
            f'<div class="line-num2">{new_number}</div></td><td class="{cls}"><div class="d2h-code-line">'
            f'<span class="d2h-code-line-prefix">{prefix}</span>'
            f'<span class="d2h-code-line-ctn">{content or "<br>"}</span></div></td></tr>')


def _tools() -> tuple[str, str]:
    """``(chromium executable, diff2html's stylesheet)``; raises Unavailable."""
    if sys.platform == "win32":
        raise Unavailable("--remote-debugging-pipe needs inherited fds 3 and 4: not on Windows")
    import pm
    from hermes_cli.browser_runtime import chromium_executable

    exe = chromium_executable()
    if not exe or not os.path.isfile(exe):
        raise Unavailable("no Chromium (hermes pm install chromium)")
    installed = pm.installed_package("diff2html")
    if installed is None or installed.binary is None:
        raise Unavailable("no diff2html (hermes pm install diff2html)")
    from pm.diff_packages import Diff2html

    try:
        css = (installed.path / Diff2html.STYLESHEET).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise Unavailable(f"diff2html is damaged: {exc}") from exc
    return exe, css


def _page(title: str, body: str, footer: str, css: str) -> str:
    head = f'<div class="title">{html.escape(title)}</div>' if title else ""
    # The page loads nothing and runs nothing, in Chromium or wherever it is opened later.
    return ('<!doctype html><html><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title or 'diff')}</title><style>{css}</style><style>{_PAGE_CSS}</style>"
            f'</head><body>{head}{body}<div class="footer">{html.escape(footer)}</div></body></html>')


def render(sections: list[tuple[str, str, str]], *, title: str = "", footer: str = "",
           context: int = CONTEXT, name_symbols: str = "") -> DiffPage | None:
    """The diff of ``(label, old, new)`` sections as a page and its PNG, or None when nothing
    changed. Each character of *name_symbols* (emoji a font may lack) is followed by its code point,
    so it reads even where it draws as an empty box. Raises :class:`Unavailable` when this renderer
    cannot draw it."""
    diff = unified_diff(sections, context)
    if not diff:
        return None
    if len(diff) > MAX_DIFF_CHARS:
        raise Unavailable(f"the diff is {len(diff)} characters (limit {MAX_DIFF_CHARS})")
    exe, css = _tools()
    names = {ord(ch): f"{ch}{_mark(f'U+{ord(ch):04X}')}" for ch in name_symbols}
    page = _page(title, diff_body(sections, context).translate(names), footer, css)
    with tempfile.TemporaryDirectory(prefix="hermes-diff-html-") as tmp:
        with _Chromium(exe, Path(tmp)) as browser:
            path = Path(tmp) / "diff.html"
            path.write_text(page, encoding="utf-8")
            png, height = browser.screenshot(path.as_uri())
    return DiffPage(page, png, height)


_CRASHED = frozenset({"Inspector.targetCrashed", "Target.targetCrashed", "Target.detachedFromTarget"})


class _Chromium:
    """A headless Chromium on a CDP pipe, one page attached (flat session). Leaving the ``with``
    always ends the browser and closes every fd, whatever raised and whenever."""

    def __init__(self, exe: str, tmp: Path):
        self._exe, self._tmp = exe, tmp
        self._pid = 0
        self._read = self._write = -1
        self._next_id = 0
        self._buffer = b""
        self._events: list[dict] = []
        self._session = ""
        self._deadline = time.monotonic() + TIMEOUT_S

    def __enter__(self) -> _Chromium:
        try:
            self._spawn()
            target = self._call("Target.createTarget", {"url": "about:blank"})["targetId"]
            self._session = self._call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
            self._call("Page.enable", session=True)
            self._metrics(1)  # the content sizes the page, never the viewport
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _spawn(self) -> None:
        from browser.launcher import CHROMIUM_SANDBOX_BYPASS_ARGS, needs_chromium_sandbox_bypass

        args = [self._exe, "--headless", "--remote-debugging-pipe", f"--user-data-dir={self._tmp / 'profile'}",
                "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
                "--mute-audio", "--disable-extensions", "--disable-background-networking", "--disable-sync",
                "--disable-component-update", "--disable-default-apps", "--disable-features=Translate",
                "--password-store=basic", "--use-mock-keychain",
                *(CHROMIUM_SANDBOX_BYPASS_ARGS if needs_chromium_sandbox_bypass() else ()), "about:blank"]
        # Chromium binds TMPDIR/org.chromium.Chromium.XXXXXX/SingletonSocket at start and dies when
        # that passes the AF_UNIX path cap, as it does under a profile's deep scratch dir.
        env = {"HOME": str(self._tmp), "TMPDIR": socket_safe_tmpdir(), "XDG_CONFIG_HOME": str(self._tmp / "config"),
               "XDG_CACHE_HOME": str(self._tmp / "cache"), "PATH": os.defpath, "LANG": "C.UTF-8"}
        fds: dict[str, int] = {}  # every fd opened here; the child's ends close once it holds them
        try:
            fds["to_child"], fds["write"] = os.pipe()
            fds["read"], fds["from_child"] = os.pipe()
            fds["log"] = os.open(self._tmp / "chromium.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            for name, fd in list(fds.items()):
                fds[name] = -1  # _above_stdio consumes fd, raising or not
                fds[name] = _above_stdio(fd)
            os.set_blocking(fds["write"], False)  # a stalled browser cannot hold a big message past the deadline
            actions = [(os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                       (os.POSIX_SPAWN_DUP2, fds["log"], 1), (os.POSIX_SPAWN_DUP2, fds["log"], 2),
                       (os.POSIX_SPAWN_DUP2, fds["to_child"], 3), (os.POSIX_SPAWN_DUP2, fds["from_child"], 4)]
            if hasattr(os, "POSIX_SPAWN_CLOSEFROM"):  # 3.13+: an inheritable fd some library left open stays here
                actions.append((os.POSIX_SPAWN_CLOSEFROM, 5))
            self._pid = os.posix_spawn(self._exe, args, env, setpgroup=0, file_actions=actions)
            self._read, self._write = fds.pop("read"), fds.pop("write")
        except OSError as exc:
            raise Unavailable(f"Chromium did not start: {exc}") from exc
        finally:
            for fd in fds.values():
                if fd >= 0:
                    os.close(fd)

    def __exit__(self, *_exc) -> None:
        try:
            if self._pid:
                try:  # one try, never waiting: a browser past the deadline is killed below
                    os.write(self._write, json.dumps({"id": 0, "method": "Browser.close"}).encode() + b"\0")
                except OSError:
                    pass
                # Unreaped, the browser's pid still names its group (setpgroup=0), so the kill also
                # takes any helper that outlived it, and can never reach a recycled group.
                if self._exited(2.0) is not None:
                    try:
                        os.killpg(self._pid, signal.SIGKILL)  # windows-footgun: ok -- POSIX only
                    except (ProcessLookupError, PermissionError):  # macOS: EPERM for an exited group
                        pass
                    if self._exited(5.0):
                        os.waitpid(self._pid, os.WNOHANG)
        finally:
            self._pid = 0
            for name in ("_read", "_write"):
                fd = getattr(self, name)
                if fd >= 0:
                    os.close(fd)
                    setattr(self, name, -1)

    def _exited(self, wait: float) -> bool | None:
        """Within *wait*: True once the browser exited (left unreaped), False while it runs,
        None once it is reaped (where waitid cannot peek, an exit is reaped at once)."""
        end = time.monotonic() + wait
        while True:
            try:
                if hasattr(os, "waitid"):
                    if os.waitid(os.P_PID, self._pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                        return True
                elif os.waitpid(self._pid, os.WNOHANG)[0]:
                    return None
            except ChildProcessError:
                return None
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def _metrics(self, height: int, scale: float = SCALE) -> None:
        self._call("Emulation.setDeviceMetricsOverride", {
            "width": VIEWPORT_WIDTH, "height": height, "deviceScaleFactor": scale, "mobile": False}, session=True)

    def _send(self, method: str, params: dict, session: bool = False) -> int:
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params}
        if session:
            message["sessionId"] = self._session
        data = json.dumps(message).encode() + b"\0"
        while data:
            self._wait(self._write, selectors.EVENT_WRITE)
            try:
                data = data[os.write(self._write, data):]
            except BrokenPipeError:  # it died before reading: its log says why
                raise Unavailable(f"Chromium exited{self._log_tail()}") from None
        return self._next_id

    def _wait(self, fd: int, event: int) -> None:
        """Until *fd* is ready (a selector: the gateway's fds pass select()'s 1024), or Unavailable
        at the deadline."""
        left = self._deadline - time.monotonic()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            if left <= 0 or not selector.select(left):
                raise Unavailable(f"Chromium did not answer within {TIMEOUT_S:g}s{self._log_tail()}")

    def _messages(self):
        """Every message Chromium sends, until the deadline. A crashed or lost page ends it: no
        answer would come."""
        while True:
            while b"\0" in self._buffer:
                raw, self._buffer = self._buffer.split(b"\0", 1)
                message = json.loads(raw)
                if message.get("method") in _CRASHED:
                    raise Unavailable(f"Chromium's page went away ({message['method']}){self._log_tail()}")
                yield message
            self._wait(self._read, selectors.EVENT_READ)
            chunk = os.read(self._read, 1 << 20)
            if not chunk:
                raise Unavailable(f"Chromium exited{self._log_tail()}")
            self._buffer += chunk

    def _log_tail(self) -> str:
        try:
            log = (self._tmp / "chromium.log").read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            return ""
        # A fatal error names its cause on one line; the stack trace after it says nothing.
        fatal = [line for line in log.splitlines() if ":FATAL:" in line]
        tail = (fatal[-1] if fatal else log)[-300:]
        return f": {tail}" if tail else ""

    def _call(self, method: str, params: dict | None = None, *, session: bool = False) -> dict:
        """The result of *method*; events that arrive meanwhile are kept for :meth:`_event`."""
        wanted = self._send(method, params or {}, session)
        for message in self._messages():
            if message.get("id") == wanted:
                if "error" in message:
                    raise Unavailable(f"{method}: {message['error'].get('message', message['error'])}")
                return message.get("result", {})
            if "method" in message:
                self._events.append(message)
        raise AssertionError("unreachable")

    def _event(self, method: str) -> dict:
        """The next *method* event of the page session, including one that arrived during a call."""
        for i, message in enumerate(self._events):
            if message.get("method") == method and message.get("sessionId") == self._session:
                del self._events[: i + 1]
                return message
        self._events.clear()
        for message in self._messages():
            if message.get("method") == method and message.get("sessionId") == self._session:
                return message
        raise AssertionError("unreachable")

    def screenshot(self, url: str) -> tuple[bytes | None, int]:
        """The page at *url*, script off, as a PNG as tall as its content: ``(png, height)``, or
        ``(None, 0)`` when it is taller than MAX_HEIGHT at SCALE (unreadable on a phone) or passes
        MAX_PNG_BYTES even drawn at 1x."""
        self._call("Emulation.setScriptExecutionDisabled", {"value": True}, session=True)
        self._events.clear()
        navigated = self._call("Page.navigate", {"url": url}, session=True)
        if navigated.get("errorText"):  # Chromium would load, and fire load for, its error page
            raise Unavailable(f"the page did not load: {navigated['errorText']}")
        self._event("Page.loadEventFired")
        metrics = self._call("Page.getLayoutMetrics", session=True)
        size = metrics.get("cssContentSize") or metrics["contentSize"]
        if size["width"] > VIEWPORT_WIDTH + 0.5:  # the screenshot is the viewport's width: the rest would be cut off
            raise Unavailable(f"the page is {size['width']:g} px wide, past the {VIEWPORT_WIDTH} px picture")
        css_height = math.ceil(size["height"])
        if css_height * SCALE > MAX_HEIGHT:
            return None, 0
        for scale in (SCALE, 1.5, 1.0):  # a smaller picture of the same page, under the upload limit
            self._metrics(css_height, scale)
            png = base64.b64decode(self._call("Page.captureScreenshot", {"format": "png"}, session=True)["data"])
            if len(png) <= MAX_PNG_BYTES:
                return png, _png_height(png)
        return None, 0


def _above_stdio(fd: int) -> int:
    """*fd* moved to 10 or above (close-on-exec), so the child's dup2 onto 0-4 never clobbers it.
    Consumes *fd*: closed once moved, and when the move fails."""
    import fcntl  # POSIX only, as is every caller

    if fd >= 10:
        return fd
    try:
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    finally:
        os.close(fd)


def _png_height(png: bytes) -> int:
    return int.from_bytes(png[20:24], "big") if png[12:16] == b"IHDR" else 0


def main(argv: list[str] | None = None) -> int:
    """``python -m agent.diff_html OLD NEW OUT_PREFIX [--title T]``: writes OUT_PREFIX.png/.html."""
    import argparse

    p = argparse.ArgumentParser(description=main.__doc__)
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("out")
    p.add_argument("--title", default="")
    a = p.parse_args(argv)
    old, new = Path(a.old).read_text(encoding="utf-8-sig"), Path(a.new).read_text(encoding="utf-8-sig")
    label = a.title or Path(a.new).name
    try:
        added, removed = line_counts([(label, old, new)])
        page = render([(label, old, new)], title=a.title, footer=f"{added} added · {removed} removed")
    except Unavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if page is None:
        print("no differences", file=sys.stderr)
        return 1
    Path(f"{a.out}.html").write_text(page.html, encoding="utf-8")
    if page.png is not None:
        Path(f"{a.out}.png").write_bytes(page.png)
    print(json.dumps({"html": f"{a.out}.html", "png": f"{a.out}.png" if page.png else None, "height": page.height}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
