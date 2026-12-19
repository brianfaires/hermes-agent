"""diff2html in pm's headless Chromium draws a diff as a GitHub pull request shows it (card t_0a4eb17a).

The test runner's isolated tool store has no Chromium, so the browser here is a stand-in script
that speaks the same NUL-framed CDP on fds 3/4: it proves the page, the fallbacks and that every
browser and fd is gone afterwards. The real render is ``python -m agent.diff_html OLD NEW OUT`` on a
host with pm's ``chromium`` and ``diff2html``.
"""

import base64
import io
import os
import sys
import tempfile
import time

import pytest

from agent import diff_html

OLD = "# Skill\n\nStep 1: Do the thing quickly and carefully.\nStep 2: Report.\n"
NEW = "# Skill\n\nStep 1: Do the new thing quickly and carefully.\nStep 2: Report.\nStep 3: Clean up.\n"


def test_the_diff_is_git_style_with_one_file_per_changed_section():
    diff = diff_html.unified_diff([("a/SKILL.md", OLD, NEW), ("b/SKILL.md", OLD, OLD), ("c/x.md", "", "tail")])
    assert diff.count("diff --git ") == 2 and "b/SKILL.md" not in diff
    assert "diff --git a/a/SKILL.md b/a/SKILL.md\n--- a/a/SKILL.md\n+++ b/a/SKILL.md\n@@" in diff
    assert "-Step 1: Do the thing quickly and carefully.\n+Step 1: Do the new thing quickly and carefully.\n" in diff
    assert diff.endswith("+tail\n\\ No newline at end of file\n")


def test_only_the_final_newline_changing_is_still_a_change():
    diff = diff_html.unified_diff([("x.md", "one\ntwo", "one\ntwo\n")])
    assert "-two\n\\ No newline at end of file\n+two\n" in diff


def test_line_counts_are_the_added_and_removed_rows():
    assert diff_html.line_counts([("x", OLD, NEW), ("y", "a\nb\n", "")]) == (2, 3)


def test_changed_lines_count_a_dropped_final_newline_as_the_page_draws_it():
    assert diff_html.changed_lines([("x", "one\ntwo", "one\ntwo\n")]) == (["two"], ["two"])


def test_too_many_lines_to_compare_is_unavailable_before_any_diffing(monkeypatch):
    # difflib grows faster than quadratically on lines repeating just under its junk threshold.
    monkeypatch.setattr(diff_html.difflib, "unified_diff", lambda *a, **k: pytest.fail("diffed"))
    old = "".join(f"L{i % 101}\n" for i in range(diff_html.MAX_DIFF_LINES))
    new = "".join(f"L{i * 7 % 103}\n" for i in range(diff_html.MAX_DIFF_LINES))
    for call in (diff_html.changed_lines, diff_html.render):
        with pytest.raises(diff_html.Unavailable, match="lines to compare"):
            call([("x", old, new)])


def test_nothing_changed_draws_nothing_and_starts_nothing(monkeypatch):
    def tools():
        raise AssertionError("no browser for an unchanged file")
    monkeypatch.setattr(diff_html, "_tools", tools)
    assert diff_html.render([("x", OLD, OLD)]) is None


@pytest.mark.platforms("posix")
def test_without_diff2html_the_renderer_is_unavailable(monkeypatch):
    import pm
    from hermes_cli import browser_runtime
    monkeypatch.setattr(browser_runtime, "chromium_executable", lambda: sys.executable)
    monkeypatch.setattr(pm, "installed_package", lambda name: None)
    with pytest.raises(diff_html.Unavailable, match="diff2html"):
        diff_html.render([("x", OLD, NEW)])


def test_an_oversized_diff_is_unavailable_before_any_browser(monkeypatch):
    monkeypatch.setattr(diff_html, "MAX_DIFF_CHARS", 100)
    monkeypatch.setattr(diff_html, "_tools", lambda: pytest.fail("no browser for an oversized diff"))
    with pytest.raises(diff_html.Unavailable, match="characters"):
        diff_html.render([("x", OLD, NEW * 5)])


# A stand-in Chromium: answers the CDP calls diff_html makes, in the mode its file names.

_FAKE = """#!{python}
import base64, json, os, socket, sys, tempfile
MODE, PNG = {mode!r}, base64.b64decode({png!r})
buf = b""

if MODE == "fatal":  # how Chromium dies: the cause on one line, then a long stack trace
    sys.stderr.write("[9:9:1219/054933.413467:FATAL:chrome/browser/x.cc:315] the cause\\n")
    sys.stderr.write("".join(f"#{{i}} 0x{{i:012x}} (chrome+0x{{i:x}})\\n" for i in range(40)))
    sys.exit(1)
# Chromium's process singleton: a socket in a fresh dir under TMPDIR, or a fatal exit.
singleton = tempfile.mkdtemp(prefix="org.chromium.Chromium.", dir=os.environ["TMPDIR"])
try:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(os.path.join(singleton, "SingletonSocket"))
    os.unlink(os.path.join(singleton, "SingletonSocket"))
except OSError:
    sys.stderr.write(f"[9:9:FATAL:process_singleton_posix.cc:315] Socket path too long: {{singleton}}\\n")
    sys.exit(1)
finally:
    os.rmdir(singleton)

def send(msg):
    os.write(4, json.dumps(msg).encode() + b"\\0")

while True:
    chunk = os.read(3, 1 << 16)
    if not chunk:
        sys.exit(0)
    buf += chunk
    while b"\\0" in buf:
        raw, buf = buf.split(b"\\0", 1)
        msg = json.loads(raw)
        method, sid, result = msg["method"], msg.get("sessionId"), {{}}
        if MODE == "hang":
            continue
        if method == "Browser.close" and MODE == "helper":  # a helper in the group outlives the browser
            helper = os.posix_spawn("/bin/sleep", ["sleep", "60"], {{}})
            open(os.path.join(os.path.dirname(sys.argv[0]), "helper.pid"), "w").write(str(helper))
            sys.exit(0)
        if method == "Browser.close":
            sys.exit(0)
        if method == "Target.createTarget":
            result = {{"targetId": "T"}}
        elif method == "Target.attachToTarget":
            result = {{"sessionId": "S"}}
        elif method == "Runtime.evaluate":
            result = {{"result": {{"value": '<div class="d2h-file-wrapper">the diff</div>'}}}}
        elif method == "Page.navigate" and MODE == "crash":
            send({{"method": "Inspector.targetCrashed", "params": {{}}, "sessionId": sid}})
            continue
        elif method == "Page.navigate" and MODE == "navigate-error":
            result = {{"errorText": "net::ERR_ACCESS_DENIED"}}
        elif method == "Page.navigate":  # the load event can beat the answer
            send({{"method": "Page.loadEventFired", "params": {{}}, "sessionId": sid}})
        elif method == "Page.getLayoutMetrics":
            result = {{"cssContentSize": {{"width": 900 if MODE == "wide" else 480, "height": 100_000 if MODE == "tall" else 444.4}}}}
        elif method == "Page.captureScreenshot":
            result = {{"data": base64.b64encode(PNG).decode()}}
        send({{"id": msg["id"], "result": result, **({{"sessionId": sid}} if sid else {{}})}})
"""


def _png(height: int) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1080, height), "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def browser(tmp_path, monkeypatch):
    """``(make(mode), spawned pids)``: points the renderer at a stand-in Chromium."""
    spawned = []
    spawn = os.posix_spawn

    def recording_spawn(*args, **kwargs):
        spawned.append(spawn(*args, **kwargs))
        return spawned[-1]

    def make(mode: str):
        exe = tmp_path / f"chrome-{mode}"
        exe.write_text(_FAKE.format(python=sys.executable, mode=mode, png=base64.b64encode(_png(1000)).decode()))
        exe.chmod(0o700)
        monkeypatch.setattr(diff_html, "_tools", lambda: (str(exe), "/* diff2html */", ".d2h-wrapper{}"))
    monkeypatch.setattr(os, "posix_spawn", recording_spawn)
    return make, spawned


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.platforms("posix")
def test_the_page_sent_is_the_page_pictured_and_it_loads_and_runs_nothing(browser):
    make, spawned = browser
    make("ok")
    fds = set(os.listdir("/dev/fd"))
    page = diff_html.render([("x/SKILL.md", OLD, NEW)], title="ang · x", footer="2 added · 1 removed")
    assert page.png == _png(1000) and page.height == 1000
    assert '<div class="d2h-file-wrapper">the diff</div>' in page.html and "2 added · 1 removed" in page.html
    assert "<script" not in page.html.lower() and "default-src 'none'" in page.html
    (pid,) = spawned
    assert _gone(pid) and set(os.listdir("/dev/fd")) == fds


@pytest.mark.platforms("posix")
def test_a_page_too_tall_to_read_gets_no_picture_but_keeps_its_page(browser):
    make, _spawned = browser
    make("tall")
    page = diff_html.render([("x/SKILL.md", OLD, NEW)])
    assert page.png is None and page.height == 0 and "the diff" in page.html


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("mode, why", [("navigate-error", "did not load"), ("crash", "went away"), ("wide", "wide")])
def test_a_page_that_failed_is_never_pictured(browser, mode, why):
    make, spawned = browser
    make(mode)
    started = time.monotonic()
    with pytest.raises(diff_html.Unavailable, match=why):
        diff_html.render([("x/SKILL.md", OLD, NEW)])
    assert time.monotonic() - started < diff_html.TIMEOUT_S / 2  # at once, not at the deadline
    assert all(_gone(pid) for pid in spawned)


@pytest.mark.platforms("posix")
def test_a_deep_temp_dir_still_starts_the_browser(browser, tmp_path, monkeypatch):
    """A profile's scratch dir can be too deep for Chromium's singleton socket (AF_UNIX path cap)."""
    deep = tmp_path / ("scratch-" + "d" * 80)
    deep.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(deep))
    make, _spawned = browser
    make("ok")
    page = diff_html.render([("x/SKILL.md", OLD, NEW)])
    assert page.png == _png(1000)


@pytest.mark.platforms("posix")
def test_a_browser_that_dies_says_why(browser):
    make, _spawned = browser
    make("fatal")
    with pytest.raises(diff_html.Unavailable, match=r"Chromium exited: .*FATAL.* the cause$"):
        diff_html.render([("x/SKILL.md", OLD, NEW)])


@pytest.mark.platforms("linux")  # /proc tells a reaped helper from a zombie one
def test_a_helper_that_outlives_the_browser_is_killed_with_it(browser, tmp_path):
    from tests.waiting import wait_until

    make, spawned = browser
    make("helper")
    diff_html.render([("x/SKILL.md", OLD, NEW)])
    helper = int((tmp_path / "helper.pid").read_text())
    (pid,) = spawned
    assert _gone(pid)
    wait_until(lambda: _gone(helper) or _zombie(helper), what="the helper killed")


def _zombie(pid: int) -> bool:
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


@pytest.mark.platforms("posix")
def test_a_browser_that_stops_answering_is_killed_and_leaves_no_fd(browser, monkeypatch):
    make, spawned = browser
    make("hang")
    monkeypatch.setattr(diff_html, "TIMEOUT_S", 2.0)
    fds = set(os.listdir("/dev/fd"))
    with pytest.raises(diff_html.Unavailable, match="did not answer"):
        diff_html.render([("x/SKILL.md", OLD, NEW)])
    (pid,) = spawned
    assert _gone(pid) and set(os.listdir("/dev/fd")) == fds
