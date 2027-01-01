"""Recursive deletes inside the scripts an unattended command runs.

The command guard matches the text of a command and never opens a script the command runs, so
``python3 remove.py`` passes whatever ``remove.py`` deletes. In a context where nobody can approve
(cron, ``-q``, an unattended platform or turn, each in deny mode), this module reads the scripts a
terminal command runs, one level deep, plus inline code (``-c``/``-e``, heredocs, ``execute_code``),
and looks for literal recursive deletes. ``approvals.script_delete_scan`` decides what a hit does:

- ``off``: nothing is read.
- ``log`` (default): the hit is appended to ``<HERMES_HOME>/logs/script-delete-scan.jsonl``; the command runs.
- ``block``: logged the same way, and the command is refused.

It catches cooperative mistakes and is not a boundary (SECURITY.md 2.4): computed commands, imports,
build targets (``make``, ``npm run``), scripts behind a launcher it does not know (``npx``, ``xargs``)
and compiled tools are not seen. A record names the session and tool call, not the command or code,
which can hold secrets. A script tracked in git is
skipped. A script that cannot be found or read is logged and never blocked, and an error in the scan
never stops a command. Callers import this module lazily: ``cron`` imports the approval gate.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Self

from agent.redact import redact_approval_display
from approval import context as approval_context
from approval.detection.shell_heredoc import heredoc_body_spans, iter_heredoc_bodies
from approval.floors import _command_matches_permanent_allowlist
from approval.gate import FILE_DELETE_ADVICE, _is_permanently_approved, unattended_denial
from cron.lifecycle_guard import (
    _executable_name, _executed_command_index, _heredoc_write_targets, _read_referenced_script_checked,
    _resolve_lenient, _resolved_or_nothing, _split_segments,
)
from hermes_constants import apply_subprocess_home_env, get_hermes_home

logger = logging.getLogger(__name__)

# ``command_allowlist`` entry that trusts script deletes on a profile.
RULE_KEY = "recursive delete in a script"
LOG_NAME = "script-delete-scan.jsonl"
_MAX_LOG_BYTES = 5 * 1024 * 1024
_MAX_SCRIPTS = 16  # per command
_MAX_SECONDS = 5   # per command; checked between scripts
_MAX_NESTING = 3   # shell text inside shell text (`bash -c "bash -c ..."`), not script files


# --- what counts as a recursive delete --------------------------------------------------------

_RM_FLAG = r"-(?:[dfiIvrR]{0,16}[rR][dfiIvrR]{0,16}|-recursive)"
_QUOTED = r"""(?:"[^"\n]{0,200}"|'[^'\n]{0,200}')"""
# Shell deletes are looked up one simple command at a time (``_shell_deletes``): one pattern spanning
# "rm ... -r" retries from every ``rm`` and takes seconds on a long line.
_SIMPLE_COMMAND_RE = re.compile(r"[^\n;|&]+")
_RM_RE = re.compile(r"(?<![\w-])rm\s")
_RM_FLAG_RE = re.compile(r"\s" + _RM_FLAG + r"(?![\w-])")
_GIT_RE = re.compile(r"\bgit\s")
_FIND_RE = re.compile(r"\bfind\s")
_FIND_DELETE_RE = re.compile(r"\s-delete\b")
# Every repeat in these is bounded, so each attempt is too.
_CODE_RULES = (
    ("rm argument list", re.compile(
        r"""(?P<git>['"]git['"],\s{0,20})?['"](?:/(?:usr/)?bin/)?rm['"]\s{0,20},\s{0,20}(?:""" + _QUOTED
        + r"""\s{0,20},\s{0,20}){0,8}?['"]""" + _RM_FLAG + r"""['"]""")),
    ("find -delete argument list", re.compile(r"""['"]find['"]\s{0,20},[^\]]{0,500}?['"]-delete['"]""")),
    ("shutil.rmtree", re.compile(r"(?<!def )\brmtree\s{0,20}\(|\bshutil\.rmtree\b")),
    ("fs.rm recursive", re.compile(
        r"\brm(?:dir)?(?:Sync)?\s{0,20}\([^;]{0,300}?\brecursive['\"]?\s{0,20}:\s{0,20}(?:true\b|!0)")),
)
_COMMENT_LINE_RE = re.compile(r"^[ \t]*(?:#|//).*$", re.MULTILINE)
_MAX_HITS = 10  # recorded per script
_MAX_EXCERPT = 2000  # a longer delete is not shown: cutting it could split a secret the redactor knows


@dataclass(frozen=True)
class Hit:
    """One recursive delete: its rule, 1-based line and redacted text."""
    rule: str
    line: int
    excerpt: str


def _shell_deletes(code: str) -> Iterator[tuple[int, str]]:
    """``(offset, rule)`` of each simple shell command in *code* that deletes recursively."""
    for command in _SIMPLE_COMMAND_RE.finditer(code):
        text = command[0]
        rm = _RM_RE.search(text)
        # `git rm -r` only removes tracked, recoverable files.
        if rm and _RM_FLAG_RE.search(text, rm.end() - 1) and not _GIT_RE.search(text, 0, rm.start()):
            yield command.start() + rm.start(), "rm -r"
        find = _FIND_RE.search(text)
        if find and _FIND_DELETE_RE.search(text, find.end() - 1):
            yield command.start() + find.start(), "find -delete"


def _code_deletes(code: str, rule: str, pattern: re.Pattern) -> Iterator[tuple[int, str]]:
    return ((match.start(), rule) for match in pattern.finditer(code) if not match.groupdict().get("git"))


def find_deletes(text: str) -> list[Hit]:
    """The first literal recursive deletes in *text*, in order. Whole-line comments are ignored."""
    code = _COMMENT_LINE_RE.sub("", text)
    joined = code.replace("\\\n", "  ")  # continued lines; offsets stay the same
    found = list(islice(_shell_deletes(joined), _MAX_HITS))
    for rule, pattern in _CODE_RULES:
        found += islice(_code_deletes(code, rule, pattern), _MAX_HITS)
    return [Hit(rule, code.count("\n", 0, offset) + 1, _excerpt(code, offset))
            for offset, rule in sorted(found)[:_MAX_HITS]]


def _excerpt(code: str, offset: int) -> str:
    """The delete at *offset* without the rest of its line, which can hold a password. Redacted
    whatever ``security.redact_secrets`` says."""
    match = _SIMPLE_COMMAND_RE.match(code, offset)
    text = match[0].strip() if match else ""
    return redact_approval_display(text, force=True)[:200] if len(text) <= _MAX_EXCERPT else "(too long to show)"


# --- which scripts a command runs -------------------------------------------------------------

@dataclass(frozen=True)
class Script:
    """Code a command runs. ``text`` is None for a file still to be read; ``problem`` says why a
    file cannot be named (an unknown variable in its path)."""
    kind: str  # file | module | direct | inline | heredoc
    path: Path | None = None
    text: str | None = None
    problem: str | None = None


@dataclass(frozen=True)
class _Interpreter:
    name: re.Pattern
    code_flag: re.Pattern
    module_flag: re.Pattern | None = None
    value_options: frozenset[str] = frozenset()
    subcommand: str | None = None
    is_shell: bool = False


_INTERPRETERS = (
    _Interpreter(re.compile(r"(?:ba|da|k|z)?sh"), re.compile(r"-[a-zA-Z]*c"),
                 value_options=frozenset({"--rcfile", "--init-file"}), is_shell=True),
    _Interpreter(re.compile(r"(?:python|pypy)[\d.]*"), re.compile(r"-[a-zA-Z]*c"), re.compile(r"-[a-zA-Z]*m"),
                 value_options=frozenset({"-W", "-X", "--check-hash-based-pycs"})),
    _Interpreter(re.compile(r"node(?:js)?|deno|bun|tsx|ts-node"), re.compile(r"-e|-p|-pe|--eval|--print"),
                 value_options=frozenset({"-r", "--require", "--import", "--loader", "-C", "--conditions"}),
                 subcommand="run"),
)
_UV_VALUE_OPTIONS = frozenset({
    "--with", "--with-requirements", "--with-editable", "-p", "--python", "--project", "--directory",
    "--extra", "--group", "--env-file", "--index-url", "--package",
})
_SHELL_VALUE_CLUSTER_RE = re.compile(r"[-+][a-zA-Z]*[oO]")  # `-o pipefail`, `-euo pipefail`
_DECLARATIONS = frozenset({"export", "declare", "typeset", "local", "readonly"})
_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"})
_APPEND_RE = re.compile(r">>|\btee\s+(?:-\w*a|--append)")
_PUNCTUATION_RE = re.compile(r"[;()]+|[^;()]+")
# Quoted or escaped shell punctuation is text (`grep '>' file`): kept apart from operators until tokenized.
_QUOTED_PUNCTUATION = {ord(char): 0xF700 + ord(char) for char in ";&|()<>"}
_UNQUOTED_PUNCTUATION = {quoted: char for char, quoted in _QUOTED_PUNCTUATION.items()}
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_VARIABLE_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts")


def _command_env() -> dict[str, str]:
    """This process's environment with the HOME, HERMES_HOME and temp dir a terminal command gets,
    which differ from the gateway's own when it serves several profiles."""
    env = {**os.environ, "HERMES_HOME": str(get_hermes_home())}
    apply_subprocess_home_env(env)
    return env


def _logical_lines(text: str, *, unquoted: bool = False) -> Iterator[tuple[str, list[str]]]:
    """``(line, substitutions)`` per shell line: comments dropped, continued lines joined, newlines in
    quotes kept. *substitutions* holds the commands inside ``"$(...)"`` and backticks, which the
    tokenizer sees as one word; the line names each by an unset variable, its output being unknown.
    *unquoted* takes a bare ``$(...)`` the same way, so ``$(pwd)/x`` stays one word."""
    line: list[str] = []
    substitutions: list[str] = []
    quote, index = "", 0
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            if text[index + 1:index + 2] != "\n":
                line.append(text[index:index + 2].translate(_QUOTED_PUNCTUATION))
            index += 2
            continue
        if char == "#" and not quote and (not line or line[-1] in " \t;&|()"):
            end = text.find("\n", index)
            index = len(text) if end == -1 else end
            continue
        if char == "\n" and not quote:
            yield "".join(line), substitutions
            line, substitutions = [], []
            index += 1
            continue
        if char == quote:
            quote = ""
        elif char in "'\"" and not quote:
            quote = char
        elif quote != "'" and (char == "`" or ((quote or unquoted) and text.startswith("$(", index))):
            end = text.find("`", index + 1) if char == "`" else _closing_paren(text, index + 2)
            if end != -1:
                line.append(_placeholder(len(substitutions)))
                substitutions.append(text[index + (1 if char == "`" else 2):end])
                index = end + 1
                continue
        line.append(char.translate(_QUOTED_PUNCTUATION) if quote else char)
        index += 1
    yield "".join(line), substitutions


def _placeholder(number: int) -> str:
    return f"${{__hermes_substitution_{number}}}"


def _closing_paren(text: str, start: int) -> int:
    depth = 1
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return index
    return -1


def _tokens(line: str) -> list[str] | None:
    """Shell tokens of a line whose comments are gone, so ``#`` is an ordinary character (``$#``).
    None when its quotes do not balance. A word of nothing but quoted punctuation keeps its stand-ins, so
    no caller takes it for an operator."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        # shlex glues adjacent punctuation: `(…)>out` ends a subshell, then redirects.
        tokens = [part for token in lexer
                  for part in (_PUNCTUATION_RE.findall(token) if set(token) <= set(";&|()<>") else [token])]
    except ValueError:
        return None
    return [token if set(map(ord, token)) <= _UNQUOTED_PUNCTUATION.keys() else token.translate(_UNQUOTED_PUNCTUATION)
            for token in tokens]


class _Walk:
    """Finds the scripts one command runs, following its ``cd`` and plain variable assignments."""

    def __init__(self, cwd: str) -> None:
        self.cwd: str | None = cwd
        self.variables = _command_env()
        for name in ("PWD", "OLDPWD"):  # this process's, not the command's
            self.variables.pop(name, None)
        self.substitutions: list[str] = []  # of the line being walked
        # Files this command's heredocs write before running them: their text, and whether the old text stays.
        self.written: dict[Path, tuple[str, bool]] = {}

    def scripts(self, command: str, depth: int = 0) -> Iterator[Script]:
        """Scripts *command* runs, in order."""
        spans = heredoc_body_spans(command) or []
        heredocs = list(iter_heredoc_bodies(command)) if spans else []
        visible, end = [], 0
        for start, stop in spans:
            visible.append(command[end:start])
            end = stop
        visible.append(command[end:])
        for line, substitutions in self._lines("".join(visible)):
            self.substitutions = substitutions
            tokens = _tokens(line)
            # A quote misread in `_logical_lines` must not hide the lines after it.
            for words in [tokens] if tokens is not None else map(_tokens, line.split("\n")):
                if words is None:
                    self._unread(line)
                    continue
                body = None
                if ("<<" in words or "<<-" in words) and heredocs:
                    unit, body = heredocs.pop(0)
                    self._note_written(unit, body)
                yield from self._line(words, body, depth)

    def _lines(self, text: str) -> Iterator[tuple[str, list[str]]]:
        return _logical_lines(text)

    def _unread(self, line: str) -> None:
        """Hook: part of *line* has unbalanced quotes and is not walked."""

    def _note_written(self, unit: str, body: str) -> None:
        appends = _APPEND_RE.search(unit) is not None
        for target in _heredoc_write_targets(unit):
            path = self._path(target)
            if path is not None:
                key = _resolve_lenient(path)
                before, keeps_old = self.written.get(key, ("", True)) if appends else ("", False)
                self.written[key] = (before + body + "\n", keeps_old)

    def _child(self) -> Self:
        """A subshell: it starts from this state, and its ``cd`` and assignments end with it."""
        child = copy.copy(self)
        child.variables = dict(self.variables)
        return child

    def _line(self, tokens: list[str], body: str | None, depth: int) -> Iterator[Script]:
        outer: list[str | None] = []
        piped: list[str] | None = None
        previous: list[str] = []
        for segment in _split_segments(tokens, keep_controls=True):
            if set(segment[0]) <= set(";&|()"):
                for char in segment[0]:
                    if char == "(":
                        outer.append(self.cwd)
                    elif char == ")" and outer:
                        self.cwd = outer.pop()
                piped = previous if segment[0] in ("|", "|&") else None
                continue
            joined = " ".join(segment)
            for number, inner in enumerate(self.substitutions):
                if _placeholder(number) in joined and depth < _MAX_NESTING:
                    yield from self._child().scripts(inner, depth + 1)
            self._saw(segment)
            words, stdin, has_heredoc = _strip_redirects(segment)
            while words and words[0] in _SHELL_KEYWORDS:
                words = words[1:]
            previous = words
            if words:
                feeds = body if has_heredoc or (piped and piped[0] == "cat") else None
                yield from self._segment(words, stdin, piped, feeds, depth)

    def _saw(self, segment: list[str]) -> None:
        """Hook: one simple command with its redirections, before its own ``cd`` or assignments apply."""

    def _segment(self, words: list[str], stdin: str | None, piped: list[str] | None,
                 body: str | None, depth: int) -> Iterator[Script]:
        assigned = words[1:] if words[0] in _DECLARATIONS else words
        pairs = [_ASSIGNMENT_RE.fullmatch(word) for word in assigned]
        if pairs and all(pairs):
            for match in pairs:
                value = self._expand(match[2]) if match else None
                if match and value is not None:
                    self.variables[match[1]] = value
                elif match:
                    self.variables.pop(match[1], None)
            return
        index = _executed_command_index(words)
        if index is None:
            return
        words = words[index:]
        if "$" in words[0]:  # `P=.venv/bin/python; $P script.py`
            expanded = (self._expand(words[0]) or "").split()
            index = _executed_command_index(expanded)
            if index is None:
                return
            words = expanded[index:] + words[1:]
        name = _executable_name(words[0])
        if name in ("cd", "pushd"):
            target = next((word for word in words[1:] if word == "-" or not word.startswith("-")), "~")
            path = None if target == "-" else self._path(target)
            self.cwd = None if path is None else str(path)
            return
        if name == "popd":
            self.cwd = None
            return
        if name == "uv" and words[1:2] == ["run"]:
            words = _drop_options(words[2:], _UV_VALUE_OPTIONS)
            if not words:
                return
            name = _executable_name(words[0])
            if name.endswith(".py"):
                yield from self._file(words[0], "file")
                return
        interpreter = next((spec for spec in _INTERPRETERS if spec.name.fullmatch(name)), None)
        if interpreter is not None:
            yield from self._interpreted(interpreter, words[1:], stdin, piped, body, depth)
        elif name in (".", "source") and len(words) > 1:
            yield from self._file(words[1], "file")
        elif words[0].strip("/") and ("/" in words[0] or name.endswith(_SCRIPT_SUFFIXES)):
            yield from self._file(words[0], "direct")

    def _interpreted(self, spec: _Interpreter, args: list[str], stdin: str | None, piped: list[str] | None,
                     body: str | None, depth: int) -> Iterator[Script]:
        if spec.subcommand and args[:1] == [spec.subcommand]:
            args = args[1:]
        index = 0
        while index < len(args) and args[index] != "-" and args[index].startswith(("-", "+")):
            arg, operand = args[index], args[index + 1] if index + 1 < len(args) else None
            if arg == "--":
                index += 1
                break
            if spec.code_flag.fullmatch(arg) and operand is not None:
                yield from self._inline(operand, "inline", spec, depth)
                return
            if spec.module_flag and spec.module_flag.fullmatch(arg) and operand is not None:
                yield from self._module(operand)
                return
            takes_value = arg in spec.value_options or (spec.is_shell and _SHELL_VALUE_CLUSTER_RE.fullmatch(arg))
            index += 2 if takes_value else 1
        rest = args[index:]
        if rest and rest[0] != "-":
            yield from self._file(rest[0], "file")
        elif body is not None:
            yield from self._inline(body, "heredoc", spec, depth)
        elif stdin is not None:
            yield from self._file(stdin, "file")
        elif piped and piped[0] == "cat":
            for word in piped[1:]:
                if not word.startswith("-"):
                    yield from self._file(word, "file")

    def _inline(self, text: str, kind: str, spec: _Interpreter, depth: int) -> Iterator[Script]:
        for number, inner in enumerate(self.substitutions):
            text = text.replace(_placeholder(number), f"$({inner})")
        yield Script(kind, text=text)
        if spec.is_shell and depth < _MAX_NESTING:
            yield from self._child().scripts(text, depth + 1)

    def _module(self, name: str) -> Iterator[Script]:
        base = self._path(name.replace(".", "/"))
        if base is None:
            return
        for path in (base.with_name(base.name + ".py"), base / "__main__.py"):
            if path.is_file():  # an installed module is not a script of this command
                yield Script("module", path=path)
                return

    def _file(self, word: str, kind: str) -> Iterator[Script]:
        path = self._path(word)
        if path is None:
            yield Script(kind, problem="its path is only known when the command runs")
            return
        if (path / "__main__.py").is_file():  # `python3 package_dir`
            path /= "__main__.py"
        text, keeps_old = self.written.get(_resolve_lenient(path), (None, True))
        if keeps_old and (text is None or path.exists()):
            yield Script(kind, path=path)
        if text is not None:
            yield Script(kind, path=path, text=text)

    def _expand(self, word: str) -> str | None:
        """*word* with its variables filled in, or None when one is unknown here."""
        def value(match: re.Match) -> str:
            name = match[1] or match[2]
            return self.cwd if name == "PWD" and self.cwd else self.variables[name]
        try:
            expanded = _VARIABLE_RE.sub(value, word)
        except KeyError:
            return None
        return None if "$" in expanded or "`" in expanded else expanded

    def _path(self, word: str) -> Path | None:
        expanded = self._expand(word)
        if expanded and (expanded == "~" or expanded.startswith("~/")) and "HOME" in self.variables:
            expanded = self.variables["HOME"] + expanded[1:]
        if expanded is None or (self.cwd is None and not expanded.startswith(("/", "~"))):
            return None
        return next(_resolved_or_nothing(expanded, self.cwd), None)


def _drop_options(args: list[str], value_options: frozenset[str]) -> list[str]:
    """*args* from the first operand on (``-`` counts as one)."""
    index = 0
    while index < len(args) and args[index] != "-" and args[index].startswith(("-", "+")):
        if args[index] == "--":
            return args[index + 1:]
        index += 2 if args[index] in value_options else 1
    return args[index:]


def _strip_redirects(segment: list[str]) -> tuple[list[str], str | None, bool]:
    """``(words, stdin_file, has_heredoc)`` of one simple command."""
    words: list[str] = []
    stdin, has_heredoc = None, False
    tokens = iter(segment)
    for token in tokens:
        if not (set(token) <= set("<>|&") and set(token) & set("<>")):
            words.append(token)
            continue
        if words and words[-1].isdigit() and token != "<<":
            words.pop()  # the `2` of `2>file`
        target = next(tokens, None)
        if token == "<":
            stdin = target
        has_heredoc = has_heredoc or token in ("<<", "<<-")
    return words, stdin, has_heredoc


# --- the scan ---------------------------------------------------------------------------------

@dataclass
class _Finding:
    """One log record, less the fields every record of the call shares."""
    kind: str
    path: str | None = None
    problem: str | None = None
    sha256: str | None = None
    hits: list[Hit] = field(default_factory=list)


def _tracked_in_git(path: Path) -> bool:
    real = Path(os.path.realpath(path))
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(real.parent), "ls-files", "--error-unmatch", "--", real.name],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _examine(script: Script) -> _Finding | None:
    """What to record about *script*: its deletes, or why it could not be read. None when clean."""
    path = str(script.path) if script.path else None
    text, problem = script.text, script.problem
    if text is None and script.path is not None:
        if script.path.exists():
            text, _unsafe, problem = _read_referenced_script_checked(script.path)
            if text is None:
                problem = problem or "could not be read"
        else:
            problem = "not found"
    if problem is not None:
        # A program run by its path is usually a binary: too large or absent says nothing.
        return None if script.kind == "direct" else _Finding(script.kind, path, problem)
    hits = find_deletes(text or "")
    if not hits or (script.path is not None and script.text is None and _tracked_in_git(script.path)):
        return None
    digest = hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()
    return _Finding(script.kind, path, None, digest, hits)


def _append(records: list[dict]) -> None:
    log = get_hermes_home() / "logs" / LOG_NAME
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > _MAX_LOG_BYTES:
        log.replace(log.with_name(LOG_NAME + ".1"))
    data = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, data.encode("utf-8", "replace"))
    finally:
        os.close(fd)


def _judge(tool: str, scripts: Iterator[Script], context, mode: str) -> str | None:
    """Log what *scripts* contain; the refusal text when *mode* blocks a hit."""
    findings, seen = [], set()
    deadline = time.monotonic() + _MAX_SECONDS
    for script in scripts:
        if script in seen:
            continue
        if len(seen) >= _MAX_SCRIPTS:
            findings.append(_Finding("limit", problem=f"only the first {_MAX_SCRIPTS} scripts were read"))
            break
        if time.monotonic() > deadline:
            findings.append(_Finding("limit", problem=f"the scan stopped after {_MAX_SECONDS} s"))
            break
        seen.add(script)
        if (finding := _examine(script)) is not None:
            findings.append(finding)
    if not findings:
        return None
    hit = next((finding for finding in findings if finding.hits), None)
    blocked = mode == "block" and hit is not None
    shared = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"), "mode": mode, "tool": tool,
        "context": context.name, "session": approval_context._approval_session_id.get(),
        "tool_call": approval_context._approval_tool_call_id.get(), "card": os.environ.get("HERMES_KANBAN_TASK", ""),
    }
    try:
        _append([
            {**shared, "result": "unread" if not finding.hits else "blocked" if blocked else "would_block",
             **asdict(finding)} for finding in findings])
    except OSError:  # a refusal does not depend on its record
        logger.warning("script delete scan could not write %s", LOG_NAME, exc_info=True)
    if not blocked or hit is None:
        return None
    where = hit.path or ("the script" if tool == "execute_code" else "the inline script")
    return context.block_message(
        f"{where} contains a recursive delete ({hit.hits[0].rule}, line {hit.hits[0].line})",
        noun="deletes inside scripts", advice=FILE_DELETE_ADVICE)


def _guarded(tool: str, env_type: str, scripts) -> str | None:
    if env_type != "local":  # a remote backend's scripts are not on this host
        return None
    try:
        mode = approval_context._get_script_delete_scan_mode()
        if mode == "off" or _is_permanently_approved(RULE_KEY):
            return None
        context = unattended_denial(env_type)
        return None if context is None else _judge(tool, scripts(), context, mode)
    except Exception:
        # Advisory check on a command every other guard already allowed: never the reason it fails.
        logger.warning("script delete scan failed; the %s call runs unscanned", tool, exc_info=True)
        return None


def command_block(command: str, env_type: str, cwd: str) -> str | None:
    """Scan the scripts terminal *command* runs from *cwd*; refusal text, or None to run it."""
    if _command_matches_permanent_allowlist(command):
        return None
    return _guarded("terminal", env_type, lambda: _Walk(cwd).scripts(command))


def code_block(code: str, env_type: str) -> str | None:
    """Scan an ``execute_code`` script; refusal text, or None to run it."""
    return _guarded("execute_code", env_type, lambda: iter([Script("inline", text=code)]))
