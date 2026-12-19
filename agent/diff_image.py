#!/usr/bin/env python3
"""Render a compact, deterministic PNG of a text diff for phone approval requests.

Vendored from Sunny's ``~/.hermes/scripts/diff-image.py`` (hermes-profile-sunny 9ff4dbb), output
style unchanged; the locked-skill approval request (``tools.skill_lock_telegram``) renders through
:func:`render_png`. The same script still runs from a shell::

    python -m agent.diff_image OLD NEW -o OUT.png [--title "release-execution/SKILL.md"] [--context 1]
    python -m agent.diff_image --stdin-pair -o OUT.png   (reads JSON {"old": str, "new": str, "title": str})

Design:
- Changed lines that are similar are shown ONCE, with deleted words in red strikethrough and
  inserted words highlighted green (no full "-line / +line" pairs).
- Lines that are genuinely different (similarity < --pair-threshold) fall back to a red
  removed line plus a green added line.
- Long unchanged stretches inside a changed line collapse to "…" with a few words on each side;
  long context lines are clipped. Unchanged regions between hunks collapse to "⋯".
- Several files render as sections of one image, each under its own bold header row.
- Deterministic: same input bytes + same font file -> byte-identical PNG (no timestamps or
  metadata; fixed font, sizes and layout). The font's SHA-256 is printed so callers can pin it.

Exit codes: 0 rendered, 1 no differences (nothing written), 2 usage/input error.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import io
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"

WIDTH = 1080            # phone-friendly
PAD = 28
GUTTER = 70             # line-number column
SIZE = 27
LINE_H = 40
BG = (255, 255, 255)
FG = (33, 37, 41)
DIM = (120, 124, 130)
DEL_FG = (176, 0, 32)
DEL_BG = (255, 220, 224)
ADD_FG = (10, 90, 30)
ADD_BG = (196, 240, 200)
ROW_DEL = (255, 242, 244)
ROW_ADD = (238, 251, 240)
ROW_MOD = (255, 251, 235)
SEP = (225, 228, 232)

PAIR_THRESHOLD = 0.4    # similarity from which a removed and an added line are one changed line

TOKEN_RE = re.compile(r"\s+|\w+(?:[.'’\-]\w+)*|[^\w\s]")


def merge_ops(ops, ta):
    """Fold change ops separated only by whitespace into one replace, so a phrase edit reads as
    one struck phrase then one highlighted phrase instead of interleaved word salad."""
    out = []
    for op in ops:
        tag, _i1, i2, _j1, j2 = op
        if (tag != "equal" and len(out) >= 2 and out[-1][0] == "equal" and out[-2][0] != "equal"
                and "".join(ta[out[-1][1]:out[-1][2]]).isspace()):
            out.pop()
            prev = out.pop()
            out.append(("replace", prev[1], i2, prev[3], j2))
            continue
        if tag != "equal" and out and out[-1][0] != "equal":
            prev = out.pop()
            out.append(("replace", prev[1], i2, prev[3], j2))
            continue
        out.append(op)
    return out


@dataclass
class Seg:
    text: str
    kind: str  # "same" | "del" | "add" | "gap"


@dataclass
class Row:
    kind: str       # "ctx" | "mod" | "del" | "add" | "skip" | "hdr"
    lineno: str
    segs: list


def tokens(s: str) -> list[str]:
    return TOKEN_RE.findall(s)


def inline_segments(a: str, b: str, keep_words: int | None) -> list[Seg]:
    """*b* as edited from *a*. A long unchanged stretch keeps *keep_words* words beside each change
    (None: all of them)."""
    ta, tb = tokens(a), tokens(b)
    sm = difflib.SequenceMatcher(None, ta, tb, autojunk=False)
    segs: list[Seg] = []
    ops = merge_ops(sm.get_opcodes(), ta)
    for i, (op, i1, i2, j1, j2) in enumerate(ops):
        if op == "equal":
            run = ta[i1:i2]
            words = [k for k, t in enumerate(run) if not t.isspace()]
            first, last = i == 0, i == len(ops) - 1
            head = 0 if first else keep_words or 0
            tail = 0 if last else keep_words or 0
            if keep_words is not None and len(words) > head + tail + 2:
                cut_a = words[head - 1] + 1 if head else 0
                cut_b = words[len(words) - tail] if tail else len(run)
                if cut_a:
                    segs.append(Seg("".join(run[:cut_a]), "same"))
                segs.append(Seg(" … ", "gap"))
                if cut_b < len(run):
                    segs.append(Seg("".join(run[cut_b:]), "same"))
            else:
                segs.append(Seg("".join(run), "same"))
        else:
            if op in ("delete", "replace"):
                segs.append(Seg("".join(ta[i1:i2]), "del"))
            if op in ("insert", "replace"):
                segs.append(Seg("".join(tb[j1:j2]), "add"))
    return [s for s in segs if s.text]


def clip(s: str, limit: int) -> str:
    s = s.rstrip("\n")
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, tokens(a), tokens(b), autojunk=False).ratio()


def pair_lines(a: list[str], b: list[str], alike: Callable[[str, str], bool],
               in_step: bool = True, give_up: Callable[[], bool] | None = None,
               ) -> Iterator[tuple[int | None, int | None]]:
    """The removed lines *a* and added lines *b* of one block, in reading order: ``(i, j)`` for a
    changed line, ``(i, None)`` for a removed one, ``(None, j)`` for an added one. Greedy: a removed
    line pairs with the first added line left that is *alike*. *in_step*, one that finds none takes
    the next added line with it; else that line stays free to pair with a later removed one. Once
    *give_up* says so, the lines left are removed, then added, with no more comparing."""
    j = 0
    for i, line in enumerate(a):
        if give_up is not None and give_up():
            yield from ((k, None) for k in range(i, len(a)))
            break
        match = next((k for k in range(j, len(b)) if alike(line, b[k])), None)
        if match is None:
            yield i, None
            if in_step and j < len(b):
                yield None, j
                j += 1
        else:
            yield from ((None, k) for k in range(j, match))
            yield i, match
            j = match + 1
    yield from ((None, k) for k in range(j, len(b)))


def build_rows(old: list[str], new: list[str], context: int, threshold: float,
               keep_words: int, ctx_chars: int) -> list[Row]:
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    groups = list(sm.get_grouped_opcodes(context))
    rows: list[Row] = []
    for group in groups:
        if rows:
            rows.append(Row("skip", "", [Seg("⋯", "gap")]))
        elif group[0][1] > 0:
            rows.append(Row("skip", "", [Seg(f"⋯ {group[0][1]} unchanged line(s) above", "gap")]))
        for op, i1, i2, j1, j2 in group:
            if op == "equal":
                for k in range(i2 - i1):
                    rows.append(Row("ctx", str(j1 + k + 1), [Seg(clip(new[j1 + k], ctx_chars), "same")]))
                continue
            a, b = old[i1:i2], new[j1:j2]
            for ai, bi in pair_lines(a, b, lambda x, y: similarity(x, y) >= threshold):
                if ai is None:
                    rows.append(Row("add", str(j1 + bi + 1), [Seg(b[bi].rstrip("\n"), "add")]))
                elif bi is None:
                    rows.append(Row("del", "−", [Seg(a[ai].rstrip("\n"), "del")]))
                else:
                    rows.append(Row("mod", str(j1 + bi + 1),
                                    inline_segments(a[ai].rstrip("\n"), b[bi].rstrip("\n"), keep_words)))
    trailing = len(new) - groups[-1][-1][4] if groups else 0
    if rows and trailing > 0:
        rows.append(Row("skip", "", [Seg(f"⋯ {trailing} unchanged line(s) below", "gap")]))
    return rows


def missing_glyphs(text: str) -> str:
    """The characters of *text* the picture's fonts cannot draw (they would show as empty boxes),
    in first-seen order. Compares each non-ASCII character's glyph with the font's missing-glyph
    box."""
    from PIL import ImageFont
    fonts = [ImageFont.truetype(path, SIZE) for path in (FONT_PATH, FONT_BOLD)]

    def shape(font, ch):
        mask = font.getmask(ch)
        return mask.size, bytes(mask)

    notdef = [shape(font, "\U0010fffd") for font in fonts]
    seen: dict[str, None] = {}
    for ch in text:
        if ord(ch) < 128 or ch in seen or ch.isspace():
            continue
        if any(shape(font, ch) == box for font, box in zip(fonts, notdef)):
            seen[ch] = None
    return "".join(seen)


class TooTall(ValueError):
    """The picture would exceed ``render_png``'s ``max_height``; nothing was drawn."""


class Painter:
    def __init__(self):
        from PIL import ImageFont
        self.font = ImageFont.truetype(FONT_PATH, SIZE)
        self.bold = ImageFont.truetype(FONT_BOLD, SIZE)
        self.mono = ImageFont.truetype(FONT_MONO, SIZE - 5)
        self.text_x = PAD + GUTTER
        self.max_x = WIDTH - PAD

    def layout(self, segs: list[Seg], indent: float = 0, font=None) -> list[list[tuple[str, str, float]]]:
        """Wrap segments into visual lines of (text, kind, x), measured in *font* (the body font
        by default): the font they are drawn in, so bold titles and headers never overlap."""
        font = font or self.font
        lines: list[list[tuple[str, str, float]]] = [[]]
        start = self.text_x - indent
        x = start
        prev_kind = None
        for seg in segs:
            if prev_kind == "del" and seg.kind == "add":
                x += 8  # visual break between struck and inserted text
            prev_kind = seg.kind
            for tok in tokens(seg.text) if seg.kind != "gap" else [seg.text]:
                if tok.isspace() and "\t" in tok:
                    tok = tok.replace("\t", "    ")
                w = font.getlength(tok)
                if x + w > self.max_x and x > start:
                    lines.append([])
                    x = start
                    if tok.isspace():
                        continue
                while w > self.max_x - start:  # hard-break very long tokens
                    n = len(tok)
                    while n > 1 and font.getlength(tok[:n]) > self.max_x - x:
                        n -= 1
                    lines[-1].append((tok[:n], seg.kind, x))
                    lines.append([])
                    x = start
                    tok = tok[n:]
                    w = font.getlength(tok)
                lines[-1].append((tok, seg.kind, x))
                x += w
        return lines

    def render(self, title: str, rows: list[Row], footer: str, max_height: int | None = None):
        from PIL import Image, ImageDraw
        laid = [(r, self.layout(r.segs, GUTTER, self.bold) if r.kind == "hdr" else self.layout(r.segs))
                for r in rows]
        title_lines = self.layout([Seg(title, "same")], font=self.bold) if title else []
        h = PAD + len(title_lines) * LINE_H + (16 if title else 0)
        h += sum(len(ls) * LINE_H + 6 for _, ls in laid) + 16 + LINE_H + PAD
        if max_height is not None and h > max_height:
            raise TooTall(f"the picture would be {h} px tall (limit {max_height})")
        img = Image.new("RGB", (WIDTH, h), BG)
        d = ImageDraw.Draw(img)
        y = PAD
        for line in title_lines:
            for text, _, x in line:
                d.text((x - GUTTER, y), text, font=self.bold, fill=FG)
            y += LINE_H
        if title:
            d.line([(PAD, y + 6), (WIDTH - PAD, y + 6)], fill=SEP, width=2)
            y += 16
        for row, lines in laid:
            block_h = len(lines) * LINE_H
            if row.kind == "hdr":
                for i, line in enumerate(lines):
                    for text, _, x in line:
                        d.text((x, y + i * LINE_H + 4), text, font=self.bold, fill=FG)
                d.line([(PAD, y + block_h + 2), (WIDTH - PAD, y + block_h + 2)], fill=SEP, width=1)
                y += block_h + 6
                continue
            row_bg = {"del": ROW_DEL, "add": ROW_ADD, "mod": ROW_MOD}.get(row.kind)
            if row_bg:
                d.rectangle([PAD - 8, y, WIDTH - PAD + 8, y + block_h + 2], fill=row_bg)
            if row.lineno:
                d.text((PAD, y + 4), row.lineno, font=self.mono, fill=DIM)
            for i, line in enumerate(lines):
                ly = y + i * LINE_H
                for text, kind, x in line:
                    w = self.font.getlength(text)
                    full = row.kind in ("add", "del")  # whole-line rows: row tint only, no word boxes
                    if kind == "del":
                        if not full:
                            d.rectangle([x, ly + 3, x + w, ly + LINE_H - 5], fill=DEL_BG)
                        d.text((x, ly + 4), text, font=self.font, fill=DEL_FG)
                        if text.strip():
                            mid = ly + 4 + SIZE * 0.58
                            d.line([(x, mid), (x + w, mid)], fill=DEL_FG, width=2)
                    elif kind == "add":
                        if not full:
                            d.rectangle([x, ly + 3, x + w, ly + LINE_H - 5], fill=ADD_BG)
                        d.text((x, ly + 4), text, font=self.font, fill=ADD_FG)
                    elif kind == "gap":
                        d.text((x, ly + 4), text, font=self.font, fill=DIM)
                    else:
                        d.text((x, ly + 4), text, font=self.font,
                               fill=DIM if row.kind == "ctx" else FG)
            y += block_h + 6
        y += 10
        d.text((PAD, y), footer, font=self.mono, fill=DIM)
        return img


@dataclass(frozen=True)
class Rendered:
    png: bytes
    diff: str      # 12-hex digest of the rendered inputs, printed in the footer
    changed: int
    added: int
    removed: int


def _digest(sections: list[tuple[str, str, str]]) -> str:
    if len(sections) == 1:  # the CLI's digest, so a single file matches the original script
        return hashlib.sha256((sections[0][1] + "\0" + sections[0][2]).encode()).hexdigest()[:12]
    body = "\0\0".join(f"{label}\0{old}\0{new}" for label, old, new in sections)
    return hashlib.sha256(body.encode()).hexdigest()[:12]


def render_png(sections: list[tuple[str, str, str]], *, title: str = "", context: int = 1,
               pair_threshold: float = PAIR_THRESHOLD, keep_words: int = 6, ctx_chars: int = 140,
               max_rows: int | None = None, max_height: int | None = None) -> Rendered | None:
    """PNG of ``(label, old, new)`` file sections, or None when no section changes. One section
    renders exactly as the CLI does; several get a bold header row each. ``max_rows`` caps the
    rows drawn, ending with a row that counts the rest; ``max_height`` (px) raises ``TooTall``
    instead of drawing a taller picture."""
    changed_sections = [(label, old, new) for label, old, new in sections if old != new]
    if not changed_sections:
        return None
    rows: list[Row] = []
    for label, old, new in changed_sections:
        if len(changed_sections) > 1:
            rows.append(Row("hdr", "", [Seg(label, "same")]))
        rows += build_rows(old.splitlines(True), new.splitlines(True), context, pair_threshold,
                           keep_words, ctx_chars)
    added = sum(r.kind == "add" for r in rows)
    removed = sum(r.kind == "del" for r in rows)
    changed = sum(r.kind == "mod" for r in rows)
    if max_rows is not None and len(rows) > max_rows:
        hidden = len(rows) - max_rows
        rows = rows[:max_rows] + [Row("skip", "", [Seg(f"⋯ {hidden} more row(s) not shown", "gap")])]
    digest = _digest(changed_sections)
    footer = f"{changed} changed · {added} added · {removed} removed · diff {digest}"
    img = Painter().render(title, rows, footer, max_height)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False, compress_level=9)
    return Rendered(buf.getvalue(), digest, changed, added, removed)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("old", nargs="?")
    p.add_argument("new", nargs="?")
    p.add_argument("-o", "--out", required=True)
    p.add_argument("--title", default="")
    p.add_argument("--stdin-pair", action="store_true")
    p.add_argument("--context", type=int, default=1, help="unchanged lines around each hunk")
    p.add_argument("--pair-threshold", type=float, default=PAIR_THRESHOLD)
    p.add_argument("--keep-words", type=int, default=6, help="words kept around an inline change")
    p.add_argument("--ctx-chars", type=int, default=140, help="clip context lines to N chars")
    a = p.parse_args(argv)

    try:
        if a.stdin_pair:
            data = json.load(sys.stdin)
            old_text, new_text = data["old"], data["new"]
            a.title = a.title or data.get("title", "")
        else:
            if not (a.old and a.new):
                p.error("OLD and NEW are required (or --stdin-pair)")
            old_text = open(a.old, encoding="utf-8-sig").read() if a.old != "/dev/null" else ""
            new_text = open(a.new, encoding="utf-8-sig").read() if a.new != "/dev/null" else ""
    except (OSError, KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    rendered = render_png([(a.title, old_text, new_text)], title=a.title, context=a.context,
                          pair_threshold=a.pair_threshold, keep_words=a.keep_words, ctx_chars=a.ctx_chars)
    if rendered is None:
        print("no differences", file=sys.stderr)
        return 1
    with open(a.out, "wb") as fh:
        fh.write(rendered.png)
    font_sha = hashlib.sha256(open(FONT_PATH, "rb").read()).hexdigest()[:12]
    print(json.dumps({"out": a.out, "diff": rendered.diff, "font": font_sha,
                      "changed": rendered.changed, "added": rendered.added, "removed": rendered.removed}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
