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

# CSS px: about a phone's width, so a picture shown full width in a chat reads at the page's own
# 13 px. Rendered at 2.25x: 1080 px wide, the size Telegram keeps for a photo.
VIEWPORT_WIDTH = 480
SCALE = 2.25
MAX_HEIGHT = 16_000         # px at SCALE; past this a phone picture is unreadable
MAX_PNG_BYTES = 10_000_000  # Telegram's photo upload limit
MAX_DIFF_CHARS = 400_000    # unified diff text handed to the page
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
    out = []
    for label, old, new in sections:
        if old == new:
            continue
        body = "".join(difflib.unified_diff(_lines(old), _lines(new), f"a/{label}", f"b/{label}", n=context))
        out.append(f"diff --git a/{label} b/{label}\n{body}")
    return "".join(out)


def line_counts(sections: list[tuple[str, str, str]]) -> tuple[int, int]:
    """``(lines added, lines removed)``, every section: the ``+`` and ``-`` rows of the diff."""
    added = removed = 0
    for _label, old, new in sections:
        sm = difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag != "equal":
                removed += i2 - i1
                added += j2 - j1
    return added, removed


def _lines(text: str) -> list[str]:
    # A last line without a newline still ends its diff line, as git prints it.
    lines = text.splitlines(True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines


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
    from pm.packages import Diff2html

    try:
        bundle = (installed.path / Diff2html.BUNDLE).read_text(encoding="utf-8")
        css = (installed.path / Diff2html.STYLESHEET).read_text(encoding="utf-8")
    except OSError as exc:
        raise Unavailable(f"diff2html is damaged: {exc}") from exc
    return exe, bundle, css


def _page(title: str, fragment: str, footer: str, css: str) -> str:
    head = f'<div class="title">{html.escape(title)}</div>' if title else ""
    return ('<!doctype html><html><head><meta charset="utf-8">'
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


class _Chromium:
    """A headless Chromium on a CDP pipe, one page attached (flat session)."""

    def __init__(self, exe: str, tmp: Path):
        self._exe, self._tmp = exe, tmp
        self._pid = 0
        self._next_id = 0
        self._buffer = b""
        self._events: list[dict] = []
        self._session = ""
        self._deadline = time.monotonic() + TIMEOUT_S

    def __enter__(self) -> _Chromium:
        from browser.launcher import CHROMIUM_SANDBOX_BYPASS_ARGS, needs_chromium_sandbox_bypass

        args = [self._exe, "--headless", "--remote-debugging-pipe", f"--user-data-dir={self._tmp / 'profile'}",
                "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--hide-scrollbars",
                "--mute-audio", "--disable-extensions", "--disable-background-networking", "--disable-sync",
                "--disable-component-update", "--disable-default-apps", "--disable-features=Translate",
                "--password-store=basic", "--use-mock-keychain",
                *(CHROMIUM_SANDBOX_BYPASS_ARGS if needs_chromium_sandbox_bypass() else ()), "about:blank"]
        to_child, self._write = map(_above_stdio, os.pipe())
        os.set_blocking(self._write, False)  # a stalled browser cannot hold a big message past the deadline
        self._read, from_child = map(_above_stdio, os.pipe())
        log = _above_stdio(os.open(self._tmp / "chromium.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        env = {"HOME": str(self._tmp), "TMPDIR": str(self._tmp), "XDG_CONFIG_HOME": str(self._tmp / "config"),
               "XDG_CACHE_HOME": str(self._tmp / "cache"), "PATH": os.defpath, "LANG": "C.UTF-8"}
        try:
            self._pid = os.posix_spawn(self._exe, args, env, setpgroup=0, file_actions=[
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                (os.POSIX_SPAWN_DUP2, log, 1), (os.POSIX_SPAWN_DUP2, log, 2),
                (os.POSIX_SPAWN_DUP2, to_child, 3), (os.POSIX_SPAWN_DUP2, from_child, 4)])
        except OSError as exc:
            self._close_fds()
            raise Unavailable(f"Chromium did not start: {exc}") from exc
        finally:
            for fd in (to_child, from_child, log):
                os.close(fd)
        try:
            target = self._call("Target.createTarget", {"url": "about:blank"})["targetId"]
            self._session = self._call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
            self._call("Page.enable", session=True)
            self._metrics(1)  # the content sizes the page, never the viewport
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc) -> None:
        if self._pid:
            try:
                self._send("Browser.close", {})
            except OSError:
                pass
            if not self._reaped(2.0):
                try:
                    os.killpg(self._pid, signal.SIGKILL)  # setpgroup=0: the group is this browser alone
                except ProcessLookupError:
                    pass
                self._reaped(5.0)
            self._pid = 0
        self._close_fds()

    def _reaped(self, wait: float) -> bool:
        end = time.monotonic() + wait
        while True:
            try:
                pid, _status = os.waitpid(self._pid, os.WNOHANG)
            except ChildProcessError:
                return True
            if pid:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def _close_fds(self) -> None:
        for name in ("_read", "_write"):
            fd = getattr(self, name, -1)
            if fd >= 0:
                os.close(fd)
                setattr(self, name, -1)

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
            data = data[os.write(self._write, data):]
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
        """Every message Chromium sends, until the deadline; events a call skips are kept for
        :meth:`_event`."""
        while True:
            while b"\0" in self._buffer:
                raw, self._buffer = self._buffer.split(b"\0", 1)
                yield json.loads(raw)
            self._wait(self._read, selectors.EVENT_READ)
            chunk = os.read(self._read, 1 << 20)
            if not chunk:
                raise Unavailable(f"Chromium exited{self._log_tail()}")
            self._buffer += chunk

    def _log_tail(self) -> str:
        try:
            tail = (self._tmp / "chromium.log").read_text(encoding="utf-8", errors="replace").strip()[-300:]
        except OSError:
            return ""
        return f": {tail}" if tail else ""

    def _call(self, method: str, params: dict | None = None, *, session: bool = False) -> dict:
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
        self._call("Page.navigate", {"url": url}, session=True)
        self._event("Page.loadEventFired")
        metrics = self._call("Page.getLayoutMetrics", session=True)
        css_height = math.ceil((metrics.get("cssContentSize") or metrics["contentSize"])["height"])
        if css_height * SCALE > MAX_HEIGHT:
            return None, 0
        for scale in (SCALE, 1.5, 1.0):  # a smaller picture of the same page, under the upload limit
            self._metrics(css_height, scale)
            png = base64.b64decode(self._call("Page.captureScreenshot", {"format": "png"}, session=True)["data"])
            if len(png) <= MAX_PNG_BYTES:
                return png, _png_height(png)
        return None, 0


def _above_stdio(fd: int) -> int:
    """*fd* moved to 10 or above (close-on-exec), so the child's dup2 onto 0-4 never clobbers it."""
    import fcntl  # POSIX only, as is every caller

    if fd >= 10:
        return fd
    moved = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return moved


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
    old, new = Path(a.old).read_text(encoding="utf-8"), Path(a.new).read_text(encoding="utf-8")
    label = a.title or Path(a.new).name
    added, removed = line_counts([(label, old, new)])
    try:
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
