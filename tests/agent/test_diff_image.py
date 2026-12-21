"""Diff pictures for approval requests (``agent.diff_image``, fork card t_94c60fed)."""

import os
from itertools import pairwise

import pytest

from agent.diff_image import FONT_PATH, build_rows, main, render_png

pytestmark = pytest.mark.skipif(not os.path.exists(FONT_PATH), reason="DejaVu fonts not installed")

OLD = "intro\nStep 1: Do the thing quickly and carefully.\nkeep\n" + "".join(f"filler {i}\n" for i in range(40))
NEW = OLD.replace("Do the thing", "Do the new thing").replace("filler 30\n", "filler 30\nbrand new line\n")


def test_same_input_renders_byte_identical_pngs_and_the_cli_matches_the_api(tmp_path):
    first = render_png([("x/SKILL.md", OLD, NEW)], title="ang · x/SKILL.md")
    second = render_png([("x/SKILL.md", OLD, NEW)], title="ang · x/SKILL.md")
    assert first is not None and second is not None and first.png == second.png
    old, new, out = tmp_path / "old", tmp_path / "new", tmp_path / "out.png"
    old.write_text(OLD)
    new.write_text(NEW)
    assert main([str(old), str(new), "-o", str(out), "--title", "ang · x/SKILL.md"]) == 0
    assert out.read_bytes() == first.png
    assert (first.changed, first.added, first.removed) == (1, 1, 0)


def test_a_small_change_is_one_row_with_only_the_changed_words_marked():
    rows = build_rows(OLD.splitlines(True), NEW.splitlines(True), 1, 0.4, 6, 140)
    mod = [r for r in rows if r.kind == "mod"]
    assert len(mod) == 1 and not [r for r in rows if r.kind == "del"]
    assert [(s.kind, s.text) for s in mod[0].segs if s.kind != "same"] == [("add", "new ")]


def test_no_change_renders_nothing_and_rows_are_capped():
    assert render_png([("x/SKILL.md", OLD, OLD)]) is None
    big = "".join(f"line {i}\n" for i in range(400))
    full = render_png([("x/new.md", "", big)])
    capped = render_png([("x/new.md", "", big)], max_rows=20)
    assert full is not None and capped is not None and full.added == capped.added == 400
    assert len(capped.png) < len(full.png)


def test_several_files_render_in_one_picture():
    both = render_png([("a/SKILL.md", OLD, NEW), ("b/notes.md", "x\n", "y\n")], title="ang · a, b")
    assert both is not None and both.png.startswith(b"\x89PNG") and (both.changed, both.added) == (2, 1)


def test_bold_title_and_header_text_never_overlaps(monkeypatch):
    """Bold runs are laid out in the bold font they are drawn in (a regular-font layout drew
    ``probe/SKILL.md`` with the ``/`` over the ``e``)."""
    from PIL import ImageDraw

    drawn = []
    real_text = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *args, font=None, **kwargs):
        drawn.append((xy, text, font))
        return real_text(self, xy, text, *args, font=font, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    title = "ang · t94-lock-probe/SKILL.md, other-skill/references/notes.md"
    assert render_png([("t94-lock-probe/SKILL.md", OLD, NEW), ("b/notes.md", "x\n", "y\n")], title=title)
    bold = [(xy, text, font) for xy, text, font in drawn if font is not None and "Bold" in font.path]
    assert len({xy[1] for xy, _t, _f in bold}) >= 3  # the title and both file headers
    for (xy, text, font), (nxy, _ntext, _nfont) in pairwise(bold):
        if nxy[1] == xy[1]:
            assert nxy[0] >= xy[0] + font.getlength(text) - 0.5, (text, xy, nxy)
