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
build targets (``make``, ``npm run``) and compiled tools are not seen. A script tracked in git is
skipped. A script that cannot be found or read is logged and never blocked, and an error in the scan
never stops a command. Callers import this module lazily: ``cron`` imports the approval gate.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from agent.redact import redact_approval_display
from approval import context as approval_context
from approval.detection.shell_heredoc import heredoc_body_spans, iter_heredoc_bodies
from approval.floors import _command_matches_permanent_allowlist
from approval.gate import DELETE_ADVICE, _is_permanently_approved, unattended_denial
from cron.lifecycle_guard import (
    _executable_name, _executed_command_index, _heredoc_write_targets, _read_referenced_script_checked,
    _resolve_lenient, _resolved_or_nothing, _shlex_tokens, _split_logical_lines, _split_segments,
)
from hermes_constants import apply_subprocess_home_env, get_hermes_home

logger = logging.getLogger(__name__)

# ``command_allowlist`` entry that trusts script deletes on a profile.
RULE_KEY = "recursive delete in a script"
LOG_NAME = "script-delete-scan.jsonl"
_MAX_LOG_BYTES = 5 * 1024 * 1024
_MAX_SCRIPTS = 16  # per command
_MAX_NESTING = 3   # shell text inside shell text (`bash -c "bash -c ..."`), not script files


# --- what counts as a recursive delete --------------------------------------------------------

_RM_FLAG = r"-(?:[dfiIvrR]*[rR][dfiIvrR]*|-recursive)"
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
_MAX_EXCERPT_LINE = 2000  # a longer line is not shown: cutting it could split a secret the redactor knows


@dataclass(frozen=True)
class Hit:
    """One recursive delete: its rule, 1-based line and the redacted line text."""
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
    hits = []
    for offset, rule in sorted(found)[:_MAX_HITS]:
        end = code.find("\n", offset)
        line = code[code.rfind("\n", 0, offset) + 1:end if end != -1 else len(code)].strip()
        shown = redact_approval_display(line)[:200] if len(line) <= _MAX_EXCERPT_LINE else "(line too long to show)"
        hits.append(Hit(rule, code.count("\n", 0, offset) + 1, shown))
    return hits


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
                 value_options=frozenset({"-O", "+O", "-o", "+o", "--rcfile", "--init-file"}), is_shell=True),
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
_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"})
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_]\w*)=(.*)", re.DOTALL)
_VARIABLE_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_SCRIPT_SUFFIXES = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts")


def _command_env() -> dict[str, str]:
    """This process's environment with the HOME, HERMES_HOME and temp dir a terminal command gets,
    which differ from the gateway's own when it serves several profiles."""
    env = {**os.environ, "HERMES_HOME": str(get_hermes_home())}
    apply_subprocess_home_env(env)
    return env


class _Walk:
    """Finds the scripts one command runs, following its ``cd`` and plain variable assignments."""

    def __init__(self, cwd: str) -> None:
        self.cwd: str | None = cwd
        self.variables = _command_env()
        self.written: dict[Path, list[str]] = {}  # files this command's heredocs write before running them

    def scripts(self, command: str, depth: int = 0) -> Iterator[Script]:
        """Scripts *command* runs, in order."""
        spans = heredoc_body_spans(command) or []
        heredocs = list(iter_heredoc_bodies(command)) if spans else []
        visible, end = [], 0
        for start, stop in spans:
            visible.append(command[end:start])
            end = stop
        visible.append(command[end:])
        for line in _split_logical_lines("".join(visible).replace("\\\n", "")):
            try:
                tokens = _shlex_tokens(line, ";&|()<>")
            except ValueError:
                continue
            opens_heredoc = "<<" in tokens or "<<-" in tokens
            body = None
            if opens_heredoc and heredocs:
                unit, body = heredocs.pop(0)
                self._note_written(unit, body)
            yield from self._line(tokens, body, depth)

    def _note_written(self, unit: str, body: str) -> None:
        for target in _heredoc_write_targets(unit):
            path = self._path(target)
            if path is not None:
                self.written.setdefault(_resolve_lenient(path), []).append(body)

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
            words, stdin, has_heredoc = _strip_redirects(segment)
            while words and words[0] in _SHELL_KEYWORDS:
                words = words[1:]
            previous = words
            if words:
                feeds = body if has_heredoc or (piped and piped[0] == "cat") else None
                yield from self._segment(words, stdin, piped, feeds, depth)

    def _segment(self, words: list[str], stdin: str | None, piped: list[str] | None,
                 body: str | None, depth: int) -> Iterator[Script]:
        assigned = words[1:] if words[0] == "export" else words
        pairs = [_ASSIGNMENT_RE.fullmatch(word) for word in assigned]
        if pairs and all(pairs):
            for match in pairs:
                value = self._expand(match[2]) if match else None
                if match and value is not None:
                    self.variables[match[1]] = value
            return
        index = _executed_command_index(words)
        if index is None:
            return
        words = words[index:]
        name = _executable_name(words[0])
        if name in ("cd", "pushd"):
            target = next((word for word in words[1:] if not word.startswith("-")), "~")
            path = self._path(target)
            self.cwd = None if path is None else str(path)
            return
        if name == "uv" and words[1:2] == ["run"]:
            words = _drop_options(words[2:], _UV_VALUE_OPTIONS)
            if not words:
                return
            name = _executable_name(words[0])
            if name.endswith(".py"):
                yield self._file(words[0], "file")
                return
        interpreter = next((spec for spec in _INTERPRETERS if spec.name.fullmatch(name)), None)
        if interpreter is not None:
            yield from self._interpreted(interpreter, words[1:], stdin, piped, body, depth)
        elif name in (".", "source") and len(words) > 1:
            yield self._file(words[1], "file")
        elif words[0].strip("/") and ("/" in words[0] or name.endswith(_SCRIPT_SUFFIXES)):
            yield self._file(words[0], "direct")

    def _interpreted(self, spec: _Interpreter, args: list[str], stdin: str | None, piped: list[str] | None,
                     body: str | None, depth: int) -> Iterator[Script]:
        if spec.subcommand and args[:1] == [spec.subcommand]:
            args = args[1:]
        for position, arg in enumerate(args):
            operand = args[position + 1] if position + 1 < len(args) else None
            if spec.code_flag.fullmatch(arg) and operand is not None:
                yield from self._inline(operand, "inline", spec, depth)
                return
            if spec.module_flag and spec.module_flag.fullmatch(arg) and operand is not None:
                yield from self._module(operand)
                return
            if arg == "-" or not arg.startswith(("-", "+")):
                break
        rest = _drop_options(args, spec.value_options)
        if rest and rest[0] != "-":
            yield self._file(rest[0], "file")
        elif body is not None:
            yield from self._inline(body, "heredoc", spec, depth)
        elif stdin is not None:
            yield self._file(stdin, "file")
        elif piped and piped[0] == "cat":
            yield from (self._file(word, "file") for word in piped[1:] if not word.startswith("-"))

    def _inline(self, text: str, kind: str, spec: _Interpreter, depth: int) -> Iterator[Script]:
        yield Script(kind, text=text)
        if spec.is_shell and depth < _MAX_NESTING:
            # A child shell's `cd` and assignments end with it.
            child = _Walk("")
            child.cwd, child.variables, child.written = self.cwd, dict(self.variables), self.written
            yield from child.scripts(text, depth + 1)

    def _module(self, name: str) -> Iterator[Script]:
        base = self._path(name.replace(".", "/"))
        if base is None:
            return
        for path in (base.with_name(base.name + ".py"), base / "__main__.py"):
            if path.is_file():  # an installed module is not a script of this command
                yield Script("module", path=path)
                return

    def _file(self, word: str, kind: str) -> Script:
        path = self._path(word)
        if path is None:
            return Script(kind, problem=f"cannot tell which file {word!r} is")
        bodies = self.written.get(_resolve_lenient(path))
        return Script(kind, path=path, text="\n".join(bodies) if bodies else None)

    def _expand(self, word: str) -> str | None:
        """*word* with its variables filled in, or None when one is unknown here."""
        def value(match: re.Match) -> str:
            return self.variables[match[1] or match[2]]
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


def _judge(tool: str, shown: str, scripts: Iterator[Script], context, mode: str) -> str | None:
    """Log what *scripts* contain; the refusal text when *mode* blocks a hit."""
    findings, seen = [], set()
    for script in scripts:
        if script in seen:
            continue
        if len(seen) >= _MAX_SCRIPTS:
            findings.append(_Finding("limit", problem=f"only the first {_MAX_SCRIPTS} scripts were read"))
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
        "card": os.environ.get("HERMES_KANBAN_TASK", ""), "command": redact_approval_display(shown)[:500],
    }
    _append([
        {**shared, "result": "unread" if not finding.hits else "blocked" if blocked else "would_block",
         **asdict(finding)} for finding in findings])
    if not blocked or hit is None:
        return None
    where = hit.path or ("the script" if tool == "execute_code" else "the inline script")
    return context.block_message(
        f"{where} contains a recursive delete ({hit.hits[0].rule}, line {hit.hits[0].line})",
        noun="deletes inside scripts", advice=DELETE_ADVICE)


def _guarded(tool: str, shown: str, env_type: str, scripts) -> str | None:
    if env_type != "local":  # a remote backend's scripts are not on this host
        return None
    try:
        mode = approval_context._get_script_delete_scan_mode()
        if mode == "off" or _is_permanently_approved(RULE_KEY):
            return None
        context = unattended_denial(env_type)
        return None if context is None else _judge(tool, shown, scripts(), context, mode)
    except Exception:
        # Advisory check on a command every other guard already allowed: never the reason it fails.
        logger.warning("script delete scan failed; the %s call runs unscanned", tool, exc_info=True)
        return None


def command_block(command: str, env_type: str, cwd: str) -> str | None:
    """Scan the scripts terminal *command* runs from *cwd*; refusal text, or None to run it."""
    if _command_matches_permanent_allowlist(command):
        return None
    return _guarded("terminal", command, env_type, lambda: _Walk(cwd).scripts(command))


def code_block(code: str, env_type: str) -> str | None:
    """Scan an ``execute_code`` script; refusal text, or None to run it."""
    return _guarded("execute_code", code, env_type, lambda: iter([Script("inline", text=code)]))
