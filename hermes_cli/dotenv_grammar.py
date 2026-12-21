"""python-dotenv 1.x's ``.env`` grammar on the standard library alone.

``export`` prefix, single- and double-quoted keys/values with their escapes, ``#`` comments,
multi-line quoted values, bare keys, ``${VAR}`` / ``${VAR:-default}``. ``hermes_cli.dotenv_parser``
reads through this so any Python can read a settings file: a profile secret helper run under the
system interpreter, and PM's isolated runtime, have no python-dotenv.
``tests/hermes_cli/test_dotenv_parser_parity.py`` holds it byte-for-byte to python-dotenv.
"""

from __future__ import annotations

import codecs
import logging
import re
from collections.abc import Iterator, Mapping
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


def bindings(text: str) -> Iterator[DotenvBinding]:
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


def assignments(text: str) -> list[tuple[str, str | None]]:
    """``(key, raw value)`` of every assignment; an unparsable statement is logged by line only."""
    found: list[tuple[str, str | None]] = []
    for binding in bindings(text):
        if binding.error:
            logger.warning("dotenv could not parse statement starting at line %s", binding.original.line)
        elif binding.key is not None:
            found.append((binding.key, binding.value))
    return found


def expand(value: str, lookup: Mapping[str, str | None]) -> str:
    """Substitute every ``${NAME}`` / ``${NAME:-default}``; a name mapped to ``None`` reads as ``""``."""

    def substitute(match: re.Match[str]) -> str:
        default = match["default"] if match["default"] is not None else ""
        result = lookup.get(match["name"], default)
        return result if result is not None else ""

    return _VARIABLE.sub(substitute, value)


def variable_names(value: str) -> set[str]:
    """The names *value* reads through ``${NAME}`` / ``${NAME:-default}``."""
    return {match["name"] for match in _VARIABLE.finditer(value)}
