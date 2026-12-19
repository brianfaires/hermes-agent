"""Draw a file diff the way a GitHub pull request shows it: diff2html's page, screenshotted by
headless Chromium.

The locked-skill approval request (``tools.skill_lock_telegram``) sends the PNG, plus the page
itself when the change is bigger than a glance. Both tools come from pm: ``chromium`` (the browser
tools' build, through ``hermes_cli.browser_runtime``) and ``diff2html`` (its browser bundle). When
either is missing, or Chromium fails, :func:`render` raises :class:`Unavailable` and the caller
draws its own picture (``agent.diff_image``).

One throwaway Chromium per call, driven over ``--remote-debugging-pipe`` (no port, nothing another
local process can attach to), in a fresh profile and a minimal environment (no Hermes secrets).
diff2html runs once, in a blank page, to turn the unified diff into HTML; that HTML becomes a
static page (stylesheet inline, no script), which Chromium loads with JavaScript off and
screenshots. The page sent with the picture is the page the picture shows.
"""

from __future__ import annotations

import base64
import difflib
import html
import itertools
import json
import math
import os
import selectors
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from hermes_constants import socket_safe_tmpdir

# CSS px: about a phone's width, so a picture shown full width in a chat reads at the page's own
# 13 px. Rendered at 2.25x: 1080 px wide, the size Telegram keeps for a photo.
VIEWPORT_WIDTH = 480
SCALE = 2.25
MAX_HEIGHT = 16_000         # px at SCALE; past this a phone picture is unreadable
MAX_PNG_BYTES = 10_000_000  # Telegram's photo upload limit
MAX_DIFF_CHARS = 400_000    # unified diff text handed to the page
# Lines compared, old + new, every section. difflib's matcher grows faster than quadratically on
# lines that repeat just under its junk threshold: 4,000 is under half a second at worst, 10,000
# over half a minute.
MAX_DIFF_LINES = 4_000
TIMEOUT_S = 30.0
CONTEXT = 1                 # unchanged lines around a change: long prose lines are tall on a phone

_DIFF2HTML_CONFIG = {"drawFileList": False, "matching": "lines", "diffStyle": "word",
                     "outputFormat": "line-by-line", "colorScheme": "light"}

# GitHub's light colours (diff2html marks a paired deletion yellow), then the layout. diff2html
# lays a line out for a desktop: one unwrapped row with a horizontal scrollbar. On a
# phone-width picture every changed character must be visible, so the code wraps (its own spaces
# kept, the template's whitespace between spans collapsed), word highlights wrap with it, and the
# two line-number columns shrink to fit beside it.
_PAGE_CSS = """
:root{--d2h-del-bg-color:#ffebe9;--d2h-ins-bg-color:#e6ffec;--d2h-change-del-color:#ffebe9;--d2h-change-ins-color:#e6ffec;--d2h-del-highlight-bg-color:#ffc1c0;--d2h-ins-highlight-bg-color:#abf2bc;--d2h-del-border-color:#ffc1c0;--d2h-ins-border-color:#abf2bc}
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
.d2h-code-line-prefix{white-space:pre}
.d2h-code-line-ctn{display:inline;width:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word}
.d2h-code-line del,.d2h-code-line ins{display:inline;margin-top:0}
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
    page draws (difflib's own matcher, whose junk heuristic keeps repetitive text cheap)."""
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
    lines = sum(old.count("\n") + new.count("\n") + 2 for _label, old, new in sections if old != new)
    if lines > MAX_DIFF_LINES:
        raise Unavailable(f"{lines} lines to compare (limit {MAX_DIFF_LINES})")


def line_counts(sections: list[tuple[str, str, str]]) -> tuple[int, int]:
    """``(lines added, lines removed)``, every section."""
    removed, added = changed_lines(sections)
    return len(added), len(removed)


def _tools() -> tuple[str, str, str]:
    """``(chromium executable, diff2html bundle source, stylesheet)``; raises Unavailable."""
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
    from pm.browser_packages import Diff2html

    try:
        bundle = (installed.path / Diff2html.BUNDLE).read_text(encoding="utf-8-sig")
        css = (installed.path / Diff2html.STYLESHEET).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise Unavailable(f"diff2html is damaged: {exc}") from exc
    return exe, bundle, css


def _page(title: str, fragment: str, footer: str, css: str) -> str:
    head = f'<div class="title">{html.escape(title)}</div>' if title else ""
    # The page loads nothing and runs nothing, in Chromium or wherever it is opened later.
    return ('<!doctype html><html><head><meta charset="utf-8">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title or 'diff')}</title><style>{css}</style><style>{_PAGE_CSS}</style>"
            f'</head><body>{head}{fragment}<div class="footer">{html.escape(footer)}</div></body></html>')


def render(sections: list[tuple[str, str, str]], *, title: str = "", footer: str = "",
           context: int = CONTEXT) -> DiffPage | None:
    """The diff of ``(label, old, new)`` sections as a page and its PNG, or None when nothing
    changed. Raises :class:`Unavailable` when this renderer cannot draw it."""
    diff = unified_diff(sections, context)
    if not diff:
        return None
    if len(diff) > MAX_DIFF_CHARS:
        raise Unavailable(f"the diff is {len(diff)} characters (limit {MAX_DIFF_CHARS})")
    exe, bundle, css = _tools()
    with tempfile.TemporaryDirectory(prefix="hermes-diff-html-") as tmp:
        with _Chromium(exe, Path(tmp)) as browser:
            fragment = browser.evaluate(
                f"{bundle};\nDiff2Html.html({json.dumps(diff)}, {json.dumps(_DIFF2HTML_CONFIG)})")
            if not isinstance(fragment, str) or "d2h-file-wrapper" not in fragment:
                raise Unavailable("diff2html returned no diff")
            page = _page(title, fragment, footer, css)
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
                    except ProcessLookupError:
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

    def evaluate(self, expression: str):
        result = self._call("Runtime.evaluate", {"expression": expression, "returnByValue": True}, session=True)
        if "exceptionDetails" in result:
            raise Unavailable(f"diff2html failed: {result['exceptionDetails'].get('text', '')}")
        return result.get("result", {}).get("value")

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
