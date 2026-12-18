"""Pure, stateless, side-effect-free ``.env`` tokenizer and ``${VAR}`` resolver.

This module is the single owner of ``.env`` parsing in Hermes:

* **Standard library only.** The grammar is python-dotenv 1.x's (``export`` prefix, single- and
  double-quoted keys/values with their escapes, ``#`` comments, multi-line quoted values, bare
  keys, ``${VAR}`` / ``${VAR:-default}``), implemented here so any Python can read a settings
  file: a profile secret helper run under the system interpreter has no python-dotenv.
  ``tests/hermes_cli/test_dotenv_parser_parity.py`` holds it byte-for-byte to python-dotenv.
* **Zero ``os.environ`` reads or writes.** Every variable-expansion API takes an explicit
  *lookup_env* mapping so launch-profile secrets can never leak into a routed profile.
* **Raw vs. resolved separation.** Raw parsing returns ``list[tuple[str, str | None]]``
  (never a ``dict``); resolved expansion returns ``dict[str, str]`` so callers cannot
  accidentally compare a runtime value against an unexpanded ``${VAR}`` template.
"""

from __future__ import annotations

import codecs
import io
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)


class DotenvSpan(NamedTuple):
    """The source text one binding consumed and the line it starts on."""

    string: str
    line: int


class DotenvBinding(NamedTuple):
    """One statement: an assignment (*key* set), a comment/blank (*key* None) or an unparsable line (*error*)."""

    key: str | None
    value: str | None
    original: DotenvSpan
    error: bool


# Token grammar of python-dotenv 1.2.4 (the pinned version; bumping it re-runs the parity tests).
# Patterns match at an explicit offset, so ``$`` means end of text.
_NEWLINE = re.compile(r"(\r\n|\n|\r)")
_LEADING_SPACE = re.compile(r"\s*", re.MULTILINE)
_INLINE_SPACE = re.compile(r"[^\S\r\n]*")
_EXPORT = re.compile(r"(?:export[^\S\r\n]+)?")
_SINGLE_QUOTED_KEY = re.compile(r"'([^']+)'")
_UNQUOTED_KEY = re.compile(r"([^=\#\s]+)")
_EQUALS = re.compile(r"(=[^\S\r\n]*)")
# A backslash escapes the next character, so an escaped backslash never starts an escaped quote.
_SINGLE_QUOTED_VALUE = re.compile(r"'((?:\\.|[^'\\])*)'", re.DOTALL)
_DOUBLE_QUOTED_VALUE = re.compile(r'"((?:\\.|[^"\\])*)"', re.DOTALL)
_UNQUOTED_VALUE = re.compile(r"([^\r\n]*)")
_INLINE_COMMENT = re.compile(r"\s+#.*")
_COMMENT = re.compile(r"(?:[^\S\r\n]*#[^\r\n]*)?")
_END_OF_LINE = re.compile(r"[^\S\r\n]*(?:\r\n|\n|\r|$)")
_REST_OF_LINE = re.compile(r"[^\r\n]*(?:\r|\n|\r\n)?")
_DOUBLE_QUOTE_ESCAPES = re.compile(r"\\[\\'\"abfnrtv]")
_SINGLE_QUOTE_ESCAPES = re.compile(r"\\[\\']")
_VARIABLE = re.compile(r"\$\{(?P<name>[^}:]*)(?::-(?P<default>[^}]*))?\}")


class _NoMatch(Exception):
    """The statement does not fit the grammar; the scanner skips the rest of its line."""


class _Scanner:
    """Cursor over one document: a character offset plus the 1-based line it sits on."""

    def __init__(self, text: str) -> None:
        self.text = text.removeprefix("\ufeff")
        self.pos = 0
        self.line = 1

    def peek(self) -> str:
        return self.text[self.pos : self.pos + 1]

    def take(self, pattern: re.Pattern[str]) -> tuple[str | None, ...]:
        match = pattern.match(self.text, self.pos)
        if match is None:
            raise _NoMatch
        consumed = match.group(0)
        self.pos = match.end()
        self.line += len(_NEWLINE.findall(consumed))
        return match.groups()


def _unescape(pattern: re.Pattern[str], text: str) -> str:
    return pattern.sub(lambda m: codecs.decode(m.group(0), "unicode-escape"), text)


def _value(scanner: _Scanner) -> str:
    char = scanner.peek()
    if char == "'":
        return _unescape(_SINGLE_QUOTE_ESCAPES, scanner.take(_SINGLE_QUOTED_VALUE)[0] or "")
    if char == '"':
        return _unescape(_DOUBLE_QUOTE_ESCAPES, scanner.take(_DOUBLE_QUOTED_VALUE)[0] or "")
    if char in ("", "\n", "\r"):
        return ""
    return _INLINE_COMMENT.sub("", scanner.take(_UNQUOTED_VALUE)[0] or "").rstrip()


def _statement(scanner: _Scanner) -> tuple[str | None, str | None] | None:
    """Read one statement: ``(key, value)``, or ``None`` when only whitespace remains."""
    scanner.take(_LEADING_SPACE)
    if scanner.pos >= len(scanner.text):
        return None
    scanner.take(_EXPORT)
    char = scanner.peek()
    key: str | None
    if char == "#":
        key = None
    else:
        key = scanner.take(_SINGLE_QUOTED_KEY if char == "'" else _UNQUOTED_KEY)[0]
    scanner.take(_INLINE_SPACE)
    value: str | None = None
    if scanner.peek() == "=":
        (equals,) = scanner.take(_EQUALS)
        # ``KEY= # note`` is an empty value plus a comment; ``KEY=#value`` keeps the ``#``.
        value = "" if len(equals or "") > 1 and scanner.peek() == "#" else _value(scanner)
    scanner.take(_COMMENT)
    scanner.take(_END_OF_LINE)
    return key, value


def _bindings(text: str) -> Iterator[DotenvBinding]:
    scanner = _Scanner(text)
    text = scanner.text
    while scanner.pos < len(text):
        start, start_line = scanner.pos, scanner.line
        try:
            statement = _statement(scanner)
        except _NoMatch:
            scanner.take(_REST_OF_LINE)
            yield DotenvBinding(None, None, DotenvSpan(text[start : scanner.pos], start_line), True)
            continue
        key, value = statement if statement is not None else (None, None)
        yield DotenvBinding(key, value, DotenvSpan(text[start : scanner.pos], start_line), False)


def _expand(value: str, lookup: Mapping[str, str | None]) -> str:
    """Substitute every ``${NAME}`` / ``${NAME:-default}``; a name mapped to ``None`` reads as ``""``."""

    def substitute(match: re.Match[str]) -> str:
        default = match["default"] if match["default"] is not None else ""
        result = lookup.get(match["name"], default)
        return result if result is not None else ""

    return _VARIABLE.sub(substitute, value)


def decode_dotenv_bytes(raw: bytes, *, decode_utf16: bool = True, strip_nul: bool = True) -> str:
    """Decode raw ``.env`` bytes: handle UTF-16 BOM, strip UTF-8 BOM, fall back to latin-1, strip NULs."""
    if decode_utf16 and (raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE)):
        try:
            with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-16", newline=None) as f:
                text = f.read()
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
    else:
        try:
            # utf-8-sig strips a leading BOM (PowerShell 5.1 / Notepad); plain utf-8 would keep
            # U+FEFF on the first key name and silently drop it under its canonical name.
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.removeprefix(codecs.BOM_UTF8).decode("latin-1")
    if strip_nul:
        text = text.replace("\x00", "")
    return text


def parse_dotenv_text(text: str) -> list[tuple[str, str | None]]:
    """``(name, raw value)`` assignments of one dotenv document, uninterpolated, in file order."""
    assignments: list[tuple[str, str | None]] = []
    for binding in _bindings(text):
        if binding.error:
            logger.warning("dotenv could not parse statement starting at line %s", binding.original.line)
        elif binding.key is not None:
            assignments.append((binding.key, binding.value))
    return assignments


def parse_dotenv_file(
    path: Path, *, decode_utf16: bool = True, strip_nul: bool = True,
) -> list[tuple[str, str | None]]:
    """``(name, raw value)`` assignments of one dotenv file, uninterpolated, in file order.

    Raises ``OSError`` when *path* is missing or unreadable.
    """
    raw = path.read_bytes()
    return parse_dotenv_text(decode_dotenv_bytes(raw, decode_utf16=decode_utf16, strip_nul=strip_nul))


def resolve_dotenv_assignments(
    assignments: list[tuple[str, str | None]],
    lookup_env: Mapping[str, str],
    *,
    override: bool = True,
    live_env: dict[str, str] | None = None,
    live_names: Callable[[str], bool] | None = None,
) -> dict[str, str | None]:
    """Expand ``${VAR}`` / ``${VAR:-default}`` against *lookup_env* and earlier lines in the file.

    Under *override*, earlier lines in the file beat *lookup_env*; otherwise *lookup_env* wins.
    Bare key lines (``FOO`` with no ``=``, parsed as ``value=None``) are preserved as ``None`` in
    the returned mapping without masking *lookup_env* during expansion (python-dotenv#728).

    With *live_env* (and *override*), each line is also expanded against *live_env*, a name
    *live_names* marks takes that value (which later lines see), and *live_env* is updated with
    the file's live values.
    """
    resolved: dict[str, str | None] = {}
    resolved_values: dict[str, str] = {}
    live_values: dict[str, str] = {}
    for name, value in assignments:
        if value is None:  # bare key (no '='): keep None only if unset, never erase prior or mask lookup_env
            resolved.setdefault(name, None)
            continue
        live_val: str | None = None
        if live_env is not None:
            live_val = _expand(value, {**live_env, **live_values})
            live_values[name] = live_val
        if live_env is not None and live_names is not None and live_names(name):
            resolved[name] = live_val
            if live_val is not None:
                resolved_values[name] = live_val
        else:
            overlay = {**lookup_env, **resolved_values} if override else {**resolved_values, **lookup_env}
            val = _expand(value, overlay)
            resolved[name] = resolved_values[name] = val
    if live_env is not None:
        live_env.update(live_values)
    return resolved


def load_dotenv_dict(
    path: Path, *, lookup_env: Mapping[str, str], override: bool = True,
) -> dict[str, str]:
    """Read *path* and resolve ``${VAR}`` / ``${VAR:-default}`` against *lookup_env*.

    Returns ``{}`` when *path* is missing or unreadable. Keys without values (bare ``FOO``) are
    omitted from the returned ``dict[str, str]``.
    """
    try:
        assignments = parse_dotenv_file(path)
    except OSError:
        return {}
    resolved = resolve_dotenv_assignments(assignments, lookup_env, override=override)
    return {k: v for k, v in resolved.items() if v is not None}


def outside_env_reads(assignments: list[tuple[str, str | None]]) -> dict[str, set[str]]:
    """For each name *assignments* sets, the external env vars its final value reads under override."""
    outside: dict[str, set[str]] = {}
    for name, value in assignments:
        if value is None:  # bare key (no '='): skipped by resolve_dotenv_assignments, never shadows env
            continue
        reads: set[str] = set()
        for match in _VARIABLE.finditer(value):
            reads |= outside.get(match["name"], {match["name"]})
        outside[name] = reads
    return outside


def parse_dotenv_bindings_text(text: str) -> list[DotenvBinding]:
    """Parse *text* into raw ``DotenvBinding`` records (preserving spans/comments)."""
    return list(_bindings(text))


def dotenv_bindings(raw: bytes) -> list[DotenvBinding]:
    """*raw*'s assignments, comments and errors in file order (latin-1 decoded, UTF-8 BOM stripped)."""
    return parse_dotenv_bindings_text(raw.decode("latin-1").removeprefix("\u00ef\u00bb\u00bf"))


def dotenv_multiline(raw: bytes) -> bool:
    """Whether *raw* holds a quoted value spanning multiple lines."""
    return any(b.key is not None and not b.error and "\n" in b.original.string.strip() for b in dotenv_bindings(raw))


def dotenv_assigned(raw: bytes) -> list[str]:
    """Names python-dotenv reads as assignments in *raw*."""
    return [b.key for b in dotenv_bindings(raw) if b.key is not None and not b.error]


def dotenv_has_quoted_name(raw: bytes, key: str) -> bool:
    """Whether *raw* assigns *key* under a single-quoted name (``'KEY'=value``)."""
    return any(
        b.key == key and not b.error and b.original.string.strip().removeprefix("export").lstrip()[:1] == "'"
        for b in dotenv_bindings(raw)
    )