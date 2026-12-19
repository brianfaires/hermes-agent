"""diff2html in pm's headless Chromium draws a diff as a GitHub pull request shows it (card t_0a4eb17a).

These cover the diff text and the fallback contract (``Unavailable``) without a browser: the test
runner's isolated tool store has no Chromium to drive. The real render is exercised by
``python -m agent.diff_html OLD NEW OUT`` on a host with pm's ``chromium`` and ``diff2html``.
"""

import sys

import pytest

from agent import diff_html

OLD = "# Skill\n\nStep 1: Do the thing quickly and carefully.\nStep 2: Report.\n"
NEW = "# Skill\n\nStep 1: Do the new thing quickly and carefully.\nStep 2: Report.\nStep 3: Clean up.\n"


def test_the_diff_is_git_style_with_one_file_per_changed_section():
    diff = diff_html.unified_diff([("a/SKILL.md", OLD, NEW), ("b/SKILL.md", OLD, OLD), ("c/x.md", "", "tail")])
    assert diff.count("diff --git ") == 2 and "b/SKILL.md" not in diff
    assert "diff --git a/a/SKILL.md b/a/SKILL.md\n--- a/a/SKILL.md\n+++ b/a/SKILL.md\n@@" in diff
    assert "-Step 1: Do the thing quickly and carefully.\n+Step 1: Do the new thing quickly and carefully.\n" in diff
    assert diff.endswith("+tail\n")  # a last line without a newline still ends its diff line


def test_line_counts_are_the_added_and_removed_rows():
    assert diff_html.line_counts([("x", OLD, NEW), ("y", "a\nb\n", "")]) == (2, 3)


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
