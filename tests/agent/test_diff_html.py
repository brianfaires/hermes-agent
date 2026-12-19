"""The approval diff page: small edits inline, rewritten lines as full rows, on diff2html's stylesheet,
pictured by pm's headless Chromium (cards t_0a4eb17a, t_b06a20a8).

The test runner's isolated tool store has no Chromium, so the browser here is a stand-in script
that speaks the same NUL-framed CDP on fds 3/4: it proves the page, the fallbacks and that every
browser and fd is gone afterwards. The real render is ``python -m agent.diff_html OLD NEW OUT`` on a
host with pm's ``chromium`` and ``diff2html``.
"""

import base64
import difflib
import io
import os
import sys
import tempfile
import time
from html.parser import HTMLParser

import pytest

from hypothesis import example, given
from hypothesis import strategies as st

from agent import diff_html

OLD = "# Skill\n\nStep 1: Do the thing quickly and carefully.\nStep 2: Report.\n"
NEW = "# Skill\n\nStep 1: Do the new thing quickly and carefully.\nStep 2: Report.\nStep 3: Clean up.\n"


class _Rows(HTMLParser):
    """The page body's table rows: ``(kind, old line number, new line number, parts)``, a part being
    ``(tag, text)`` with tag "" for unmarked text. kind is "del", "ins", "info", "edit" or "same"."""

    def __init__(self, body: str):
        super().__init__()
        self.rows, self.names, self._open = [], [], []
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        classes = (dict(attrs).get("class") or "").split()
        if tag == "tr":
            self.rows.append({"classes": set(), "line-num1": "", "line-num2": "", "parts": []})
        elif tag == "td":
            self.rows[-1]["classes"].update(classes)
        if tag not in ("br", "meta"):
            self._open.append((tag, classes))

    def handle_endtag(self, tag):
        opened, _classes = self._open.pop()
        assert opened == tag, f"<{opened}> closed by </{tag}>"

    def handle_data(self, data):
        classes = [c for _tag, cs in self._open for c in cs]
        if "d2h-file-name" in classes:
            self.names.append(data)
        for number in ("line-num1", "line-num2"):
            if number in classes:
                self.rows[-1][number] += data
        if "d2h-code-line-ctn" in classes:
            tag = next((t for t, _c in self._open if t in ("del", "ins")), "")
            parts = self.rows[-1]["parts"]
            if parts and parts[-1][0] == tag:
                parts[-1] = (tag, parts[-1][1] + data)
            else:
                parts.append((tag, data))


def _rows(old: str, new: str, **kwargs) -> list[tuple]:
    kinds = {"d2h-del": "del", "d2h-ins": "ins", "d2h-info": "info", "d2h-change": "edit"}
    return [(next((kind for cls, kind in kinds.items() if cls in row["classes"]), "same"),
             row["line-num1"], row["line-num2"], row["parts"])
            for row in _Rows(diff_html.diff_body([("x.md", old, new)], **kwargs)).rows]


def _text(row: tuple) -> str:
    return "".join(text for _tag, text in row[3])


def _changed(old: str, new: str) -> list[tuple]:
    return [row for row in _rows(old, new) if row[0] != "same"]


def test_a_one_word_edit_is_one_row_with_the_old_word_struck_and_the_new_one_marked():
    assert _rows("- Item 01: blue\n", "- Item 01: green\n") == [
        ("edit", "1", "1", [("", "- Item 01: "), ("del", "blue"), ("ins", "green")])]


def test_a_phrase_edit_in_a_long_line_reads_as_one_struck_and_one_added_phrase():
    words = " ".join(f"word{i}" for i in range(200))
    assert _rows(f"{words} run the old script now. {words}\n", f"{words} call our new tool now. {words}\n") == [
        ("edit", "1", "1", [("", f"{words} "), ("del", "run the old script"), ("ins", "call our new tool"),
                            ("", f" now. {words}")])]


def test_a_block_of_one_word_edits_is_one_row_each_in_order():
    old = "".join(f"- Item {i:02}: blue\n" for i in range(1, 15))
    assert _rows(f"gone\nkeep\n{old}", f"keep\n{old.replace('blue', 'green')}")[2:] == [
        ("edit", str(i + 2), str(i + 1), [("", f"- Item {i:02}: "), ("del", "blue"), ("ins", "green")])
        for i in range(1, 15)]


def test_an_inserted_and_a_deleted_block_show_every_line_in_full():
    long = "word " * 400 + "end"
    block = [long, "", "  indented", "last"]
    with_block = "a\n" + "".join(f"{line}\n" for line in block) + "b\n"
    added, removed = _rows("a\nb\n", with_block), _rows(with_block, "a\nb\n")
    assert [(row[0], row[1], row[2], _text(row)) for row in added] == [
        ("same", "1", "1", "a"), *(("ins", "", str(n), line) for n, line in enumerate(block, 2)), ("same", "2", "6", "b")]
    assert [(row[0], row[1], row[2], _text(row)) for row in removed] == [
        ("same", "1", "1", "a"), *(("del", str(n), "", line) for n, line in enumerate(block, 2)), ("same", "6", "2", "b")]


def test_rewritten_lines_are_full_removed_rows_then_full_added_rows():
    """Also when only spaces and the final period line up, which alone pass the pairing's threshold."""
    old = ["The cat sat on a mat.", "alpha beta gamma delta"]
    new = ["Never push the main branch without approval.", "one two three four"]
    rows = _changed("\n".join(["k", *old, "k", ""]), "\n".join(["k", *new, "k", ""]))
    assert [(row[0], _text(row)) for row in rows] == [*(("del", line) for line in old), *(("ins", line) for line in new)]


def test_a_mixed_block_keeps_the_reading_order():
    rows = _changed("Step 1: run the old script\nalpha beta gamma\nStep 9: report to ang\n",
                    "Step 1: run the new script\nFresh, unrelated: text!\nStep 9: report to brian\n")
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("edit", "1", "1"), ("del", "2", ""), ("ins", "", "2"), ("edit", "3", "3")]


@pytest.mark.parametrize("old, new, rows", [
    ("Step 9: report to ang\n", "Fresh, unrelated: text!\nStep 9: report to brian\n", [("ins", "", "1"), ("edit", "1", "2")]),
    ("Stale, unrelated: text!\nStep 9: report to ang\n", "Step 9: report to brian\n", [("del", "1", ""), ("edit", "2", "1")]),
], ids=["added", "removed"])
def test_a_line_added_or_removed_before_an_edited_one_leaves_the_edit_inline(old, new, rows):
    assert [(row[0], row[1], row[2]) for row in _changed(old, new)] == rows


def test_no_line_is_cut_short():
    context = "context " * 500 + "end"
    tail = "tail " * 500
    rows = _rows(f"{context}\n{tail}old\n{context}\n", f"{context}\n{tail}new\n{context}\n")
    assert [_text(row) for row in rows] == [context, f"{tail}oldnew", context]


@pytest.mark.parametrize("old, new, parts", [
    ("a  b c\n", "a b c\n", [("", "a"), ("del", "··"), ("ins", "·"), ("", "b c")]),
    ("a b c  \n", "a b c\n", [("", "a b c"), ("del", "··")]),
    ("a b c\n", "a b d \n", [("", "a b "), ("del", "c"), ("ins", "d·")]),
    ("\ta b\n", "    a b\n", [("del", "→\t"), ("ins", "····"), ("", "a b")]),
    ("a b\r\n", "a b\n", [("", "a b"), ("del", "␍")]),
    ("a b\n", "a b\r\n", [("", "a b"), ("ins", "␍")]),
    ("a b\n", "a\x07 b\n", [("", "a"), ("ins", "␇"), ("", " b")]),
    ("a b\n", "a b\x7f\n", [("", "a b"), ("ins", "␡")]),
    ("a b\n", "a\u00a0b\n", [("", "a"), ("del", "·"), ("ins", "U+00A0"), ("", "b")]),
    ("a b\n", "a b\u200b\n", [("", "a b"), ("ins", "U+200B")]),
    ("a b\n", "a b\ufe0f\n", [("", "a b"), ("ins", "U+FE0F")]),
    ("a b\r", "a b\r\n", [("", "a b␍"), ("ins", "↵")]),
], ids=["spaces", "trailing-dropped", "trailing-with-word", "tab-to-spaces", "crlf-to-lf", "lf-to-crlf", "bell",
        "delete", "nbsp", "zero-width", "variation-selector", "cr-to-crlf"])
def test_a_change_with_nothing_to_see_is_drawn_visibly(old, new, parts):
    row, *marker = _rows(old, new)
    assert row == ("edit", "1", "1", parts)
    assert all("No newline" in _text(extra) for extra in marker)


def test_whitespace_on_fully_added_and_removed_rows_is_visible():
    rows = _changed("k\n \t\nk\n", "k\n  \nk\n")  # a blank line whose spaces changed
    assert [(row[0], _text(row)) for row in rows] == [("del", "·→\t"), ("ins", "··")]


def test_a_final_newline_added_or_dropped_names_the_side_without_one():
    marker = "No newline at end of file"
    added, dropped = _rows("one\ntwo", "one\ntwo\n"), _rows("one\ntwo\n", "one\ntwo")
    assert added[1] == ("edit", "2", "2", [("", "two"), ("ins", "↵")])
    assert added[2][0] == "del" and marker in _text(added[2]) and len(added) == 3
    assert dropped[1] == ("edit", "2", "2", [("", "two"), ("del", "↵")])
    assert dropped[2][0] == "ins" and marker in _text(dropped[2]) and len(dropped) == 3


def test_a_missing_final_newline_both_sides_share_is_no_change():
    edit, marker = _rows("Step 1: two", "Step 1: three")
    assert edit[3] == [("", "Step 1: "), ("del", "two"), ("ins", "three")]
    assert marker[0] == "same" and "No newline" in _text(marker)


_PIECES = st.lists(st.sampled_from(["a", "b", "word", " ", "  ", "\t", "\n", "\n", "\r\n", "\r", "\x0c", "\x00",
                                    "\u2028", "\u00a0", "<", "&", ".", "·", "␍"]), max_size=14).map("".join)


@given(old=_PIECES, new=_PIECES)
@example(old="a\n", new="a")
@example(old="", new="\n")
def test_every_line_the_diff_removes_or_adds_is_marked_on_the_page(old, new):
    """Each ``-``/``+`` line of the diff has one marked row with its number, and no row is marked for
    a line that did not change."""
    if old == new:
        assert _rows(old, new) == []
        return
    expected = {"-": [], "+": []}
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(True), new.splitlines(True)).get_opcodes():
        if tag != "equal":
            expected["-"] += [str(i + 1) for i in range(i1, i2)]
            expected["+"] += [str(j + 1) for j in range(j1, j2)]
    rows = [row for row in _rows(old, new) if "No newline" not in _text(row)]
    assert [row[1] for row in rows if row[0] in ("del", "edit")] == expected["-"]
    assert [row[2] for row in rows if row[0] in ("ins", "edit")] == expected["+"]
    for kind, _old_no, _new_no, parts in rows:
        assert kind != "edit" or any(tag and text for tag, text in parts)


def test_content_and_labels_are_escaped():
    hostile = """<script>alert("1")</script> & 'x' <img src=//evil>"""
    body = diff_html.diff_body([(f"{hostile}.md", f"{hostile} one\n", f"{hostile} two\n"),
                                ("y.md", "", f"{hostile}\n"), ("z.md", f"{hostile}\n", "")])
    page = diff_html._page(hostile, body, hostile, "")
    assert "<script" not in page.lower() and "<img" not in page and 'alert("1")' not in page
    parsed = _Rows(body)
    assert parsed.names == [f"{hostile}.md", "y.md", "z.md"]
    assert parsed.rows[0]["parts"] == [("", f"{hostile} "), ("del", "one"), ("ins", "two")]


def test_one_context_line_and_a_separator_counting_the_hidden_lines():
    old = "".join(f"line {i}\n" for i in range(1, 21))
    new = old.replace("line 3\n", "line three\n").replace("line 12\n", "line twelve\n")
    rows = _rows(old, new)
    assert [(row[0], row[1]) for row in rows] == [
        ("same", "2"), ("edit", "3"), ("same", "4"), ("info", ""), ("same", "11"), ("edit", "12"), ("same", "13")]
    assert "6 unchanged lines" in _text(rows[3])


def test_a_separator_follows_a_first_hunk_that_shows_no_old_line():
    rows = _rows("a\nb\nc\n", "new\na\nb\nc\nd\n", context=0)
    assert [row[0] for row in rows] == ["ins", "info", "ins"] and "3 unchanged lines" in _text(rows[1])


def test_each_changed_file_gets_its_own_section_and_unchanged_ones_none():
    body = diff_html.diff_body([("a/SKILL.md", OLD, NEW), ("b/SKILL.md", OLD, OLD), ("c/x.md", "", "tail\n")])
    assert _Rows(body).names == ["a/SKILL.md", "c/x.md"] and body.count('class="d2h-file-wrapper"') == 2


@pytest.mark.parametrize("line", ["gone{i} {i} was: here", "{i} " * 12, "- | - | - | {i}"],
                         ids=["prose", "numbers", "table"])
def test_a_full_size_rewrite_is_complete_and_cheap(line):
    n = diff_html.MAX_DIFF_LINES // 2 - 1
    old = "".join(line.format(i=f"o{i}") + "\n" for i in range(n))
    new = "".join(f"added text number n{i}, unlike the other\n" for i in range(n))
    started = time.monotonic()
    body = diff_html.diff_body([("x", old, new)])
    assert time.monotonic() - started < 5
    rows = _Rows(body).rows
    assert [r["line-num1"] for r in rows if r["line-num1"]] == [str(i + 1) for i in range(n)]
    assert [r["line-num2"] for r in rows if r["line-num2"]] == [str(i + 1) for i in range(n)]


def test_huge_lines_are_shown_in_full_without_a_word_by_word_compare():
    old, new = "a b " * 45_000, "b a " * 45_000
    started = time.monotonic()
    rows = _rows(old + "\n", new + "\n")
    assert time.monotonic() - started < 5
    assert [(row[0], len(_text(row))) for row in rows] == [("del", len(old)), ("ins", len(new))]


def test_a_rewritten_block_does_not_cost_a_later_edit_its_inline_row():
    n = 500
    old = "".join(f"o{i} " * 12 + "\n" for i in range(n)) + "keep\n" * 5 + "Step 1: blue\n"
    new = "".join(f"n{i}, " * 12 + "\n" for i in range(n)) + "keep\n" * 5 + "Step 1: green\n"
    assert _rows(old, new)[-1][3] == [("", "Step 1: "), ("del", "blue"), ("ins", "green")]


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


@pytest.mark.parametrize("sep", ["\r", "\x0c", "\x85", "\u2028"])
def test_lines_are_counted_as_they_are_split(monkeypatch, sep):
    # splitlines breaks on more than "\n": those lines count toward the limit too.
    monkeypatch.setattr(diff_html.difflib, "SequenceMatcher", lambda *a, **k: pytest.fail("diffed"))
    old = sep.join(f"o{i} p" for i in range(diff_html.MAX_DIFF_LINES))
    new = sep.join(f"n{i}, q" for i in range(diff_html.MAX_DIFF_LINES))
    for call in (diff_html.changed_lines, diff_html.diff_body, diff_html.render):
        with pytest.raises(diff_html.Unavailable, match="lines to compare"):
            call([("x", old, new)])


@pytest.mark.parametrize(("old_line", "new_line"), [("o{i} p", "n{i}, q"), ("  o{i}   ", "\tn{i}  ")],
                         ids=["words", "one-word"])
def test_a_block_past_its_match_budget_stops_comparing(monkeypatch, old_line, new_line):
    monkeypatch.setattr(diff_html, "MAX_BLOCK_MATCH_WORK", 500)
    calls = 0
    edited = diff_html._LineMatcher.edited

    def counted(self, old, new):
        nonlocal calls
        calls += 1
        return edited(self, old, new)

    monkeypatch.setattr(diff_html._LineMatcher, "edited", counted)
    n = diff_html.MAX_DIFF_LINES // 2 - 1
    old = "".join(old_line.format(i=i) + "\n" for i in range(n))
    new = "".join(new_line.format(i=i) + "\n" for i in range(n))
    rows = _Rows(diff_html.diff_body([("x", old, new)])).rows
    assert calls < 2 * n  # not one compare per (removed, added) pair: n * n / 2
    assert [r["line-num1"] for r in rows if r["line-num1"]] == [str(i + 1) for i in range(n)]
    assert [r["line-num2"] for r in rows if r["line-num2"]] == [str(i + 1) for i in range(n)]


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
        elif method == "Runtime.evaluate":  # the page is built here, never by a script in the browser
            sys.exit(3)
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
        monkeypatch.setattr(diff_html, "_tools", lambda: (str(exe), ".d2h-wrapper{}"))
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
    assert diff_html.diff_body([("x/SKILL.md", OLD, NEW)]) in page.html and "2 added · 1 removed" in page.html
    assert ".d2h-wrapper{}" in page.html
    assert "<script" not in page.html.lower() and "default-src 'none'" in page.html
    (pid,) = spawned
    assert _gone(pid) and set(os.listdir("/dev/fd")) == fds


@pytest.mark.platforms("posix")
def test_a_page_too_tall_to_read_gets_no_picture_but_keeps_its_page(browser):
    make, _spawned = browser
    make("tall")
    page = diff_html.render([("x/SKILL.md", OLD, NEW)])
    assert page.png is None and page.height == 0 and "Clean up." in page.html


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
