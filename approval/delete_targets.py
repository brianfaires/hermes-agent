"""What a command flagged as a delete would delete, for the person asked to approve it (fork).

Display only: nothing here decides whether a command is flagged, approved or blocked. The command is read,
never run. A path is given in full only when the command's text settles it; a variable, a pattern or
anything else known only at run time is shown as written and marked unresolved. A delete handed to another
program (``ssh``, ``xargs``, code in another language) is shown as that whole command, unresolved.

Not seen: what an existing script file deletes, and what a sourced file changes.
"""
from __future__ import annotations

import logging
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Self

from agent.redact import redact_approval_display, redact_sensitive_text
from agent.redact_approval_display import reveal_hidden
from approval.script_scan import (
    _ASSIGNMENT_RE, _DECLARATIONS, _MAX_NESTING, _SHELL_KEYWORDS, _UNQUOTED_PUNCTUATION, _VARIABLE_RE,
    Script, _command_env, _Interpreter, _logical_lines, _placeholder, _tokens, _Walk, find_deletes)
from cron.lifecycle_guard import _executable_name, _executed_command_index, _split_segments

logger = logging.getLogger(__name__)

_FILE_DELETE_RE = re.compile(
    r"recursive delete|destructive delete|delete in root path|xargs with rm|\bfind (?:-|dynamic)|untracked files",
    re.IGNORECASE)
_MAYBE_DELETE_RE = re.compile(r"delete/move/wipe", re.IGNORECASE)  # also flags a move
# Text that could be a delete. The loose form is for a command that may well run what it is given.
_LOOSE_RE = re.compile(r"(?<![-\w.])(?:rm|rmdir|unlink|shred)\s+\S", re.IGNORECASE)
_CODE_DELETE_RE = re.compile(
    r"\bos\.(?:remove|unlink|rmdir|removedirs)\b|\.unlink(?:Sync)?\s*\(|\.rmdir(?:Sync)?\s*\(|\bfs\.(?:promises\.)?rm(?:Sync)?\b"
    r"|\)\.rm(?:Sync)?\s*\(|\brmSync\b|\bFile\.delete\b|\bFileUtils\.(?:rm|remove)|\bunlink\s*\("
    r"|(?:system|popen|run|call|output|exec\w*|spawn\w*)\s*\(.{0,200}?[\"'`](?:sudo\s+)?(?:rm|rmdir|unlink|shred)[\s\"'`]",
    re.IGNORECASE)
_MENTION_RE = re.compile(
    r"(?<![-\w.])(?:rm|rmdir|unlink|shred|del|erase|rd|ri)(?:\.exe)?\s+[-/\\~$*.\"'`{]|\bremove-item\b|\brmtree\b|\s-delete\b"
    r"|\bgit\s[^\n;|&]{0,300}\bclean\b", re.IGNORECASE)
_REMOVERS = frozenset({"rm", "rmdir", "unlink", "shred"})
_SHRED_VALUES = frozenset({"-n", "-s", "--iterations", "--size", "--random-source"})
# Programs that only search, print or record text.
_SEARCHERS = frozenset({
    "grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack", "journalctl", "head", "tail", "less", "sort", "uniq",
    "wc", "cut", "tr", "nl", "column", "jq", "gh", "test", "[", "[[", "tac", "fold", "diff"})
_PRINTERS = frozenset({"echo", "printf", "cat", "tee"})
_FILTERS = _SEARCHERS | {"echo", "printf", "cat", "sed", "awk"}  # may read what another command prints
# Git commands that only read, or record their text. Others (``submodule foreach``, ``rebase -x``) can run it.
_GIT_RECORDS = frozenset({
    "log", "show", "diff", "grep", "blame", "commit", "tag", "notes", "status", "add", "branch", "push", "fetch"})
# Wrappers that leave the folder and the file system as they are.
_PLAIN_WRAPPERS = frozenset({
    "sudo", "doas", "env", "nohup", "setsid", "nice", "ionice", "stdbuf", "timeout", "exec", "command", "builtin",
    "eatmydata"})
# Somewhere the command runs what another part of it prints.
_RUNS_PRINTED_RE = re.compile(
    r"\|&?\s*(?:\w+=\S*\s+)*(?:\S*/|\$|sudo|doas|su|env|exec|nohup|timeout|(?:ba|da|k|z)?sh|xargs|parallel|ssh|docker|podman"
    r"|kubectl|at|nc|tmux|screen|source|\.|eval|python|perl|ruby|node|deno|bun|php|while|\()"
    r"|<\(|<<<")
_XARGS_VALUES = frozenset({"-n", "-I", "-P", "-L", "-d", "-E", "-s", "-a", "--max-args", "--max-procs", "--delimiter"})
_LINE_OPERATOR_RE = re.compile(r"&&|\|\||\|&|;;|.")
_MOVING_OPTION_RE = re.compile(r"-[CDR].*|-i|--login|--chdir(?:=.*)?|--chroot(?:=.*)?")
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_SILENT = frozenset({"-delete", "-print", "-print0", "-depth"})
_FIND_DYNAMIC_RE = re.compile(r"-(?:\{.*(?:delete|exec).*|(?:del|exec).*[*?\[].*)")
_PATTERN_RE = re.compile(r"[*?\[{]")
_LOOP_RE = re.compile(r"\b(?:for|while|until|trap|function)\b|\(\s*\)")
_MOVE_RE = re.compile(r"(?<![\w-])(?:cd|pushd|popd)\b")
_BOUND_ELSEWHERE_RE = re.compile(
    r"\b(?:read|unset|mapfile|readarray|getopts|let|printf\s+-v)\b([^\n;|&]*)|\b(?:for|select)\s+(\w+)"
    r"|\b(\w+)(?:\+=|=\(|\[[^\]\n]{0,200}\]=)|\$\{(\w+):?=|\(\((.*?)(?:\)\)|$)", re.DOTALL)  # to the end when unclosed, so that no text is read twice
# Quoted text, or an escaped character: what may hold a ``$name`` the shell leaves as it is.
_QUOTED_RE = re.compile(r"""\\(?P<escaped>\$\{?\w+)|'(?P<single>[^']*)'|"(?P<double>(?:\\.|[^"\\])*)"|\\.""", re.DOTALL)
_EXPORT_RE = re.compile(r'declare -x (\w+)="(.*)"\n?')
_PLAIN_PATH_RE = re.compile(r"/[\w./+@:,=~-]*")
_MAX_COMMAND = 100_000
_MAX_LOOP = 200
_MAX_EXCERPT = 300
_MAX_LINES = 10
_MAX_OPEN = 50
_MAX_SUBSTITUTIONS = 500


@dataclass(frozen=True)
class Target:
    """One thing the command deletes. ``text`` is a full path when ``resolved``, else as written.
    ``note`` says what narrows or explains it, ``detail`` is the command text the note refers to."""
    text: str
    resolved: bool
    note: str = ""
    detail: str = ""


@dataclass(frozen=True)
class DeleteSummary:
    """``targets`` is empty when none was found: ``only_text_of`` then names what merely holds the
    flagged text, and is empty too when the command could not be worked out."""
    targets: tuple[Target, ...] = ()
    only_text_of: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Where:
    command: str
    cwd: str | None
    local: bool
    exports: tuple[str, ...] = ()  # files the shell reads its exported variables from; the first that exists


_where: ContextVar[_Where | None] = ContextVar("delete_targets_where", default=None)


@contextmanager
def running_in(command: str, cwd: str | None, env_type: str, exports: Iterable[str] = ()) -> Iterator[None]:
    """Say where *command* will run while its guards, and any approval request, run. *exports*: the terminal
    session's files of ``declare -x NAME="value"`` lines."""
    token = _where.set(_Where(command, cwd, env_type == "local", tuple(exports)))
    try:
        yield
    finally:
        _where.reset(token)


def delete_summary(command: str, description: str) -> DeleteSummary | None:
    """What *command* deletes, credentials masked; None when *description* (the findings) names no file delete."""
    certain = _FILE_DELETE_RE.search(description)
    if not certain and not _MAYBE_DELETE_RE.search(description):
        return None
    where = _where.get()
    if where is None or where.command != command or description.startswith("[machine:"):
        where = _Where(command, None, False)
    try:
        readable = len(command) <= _MAX_COMMAND and command.count("$(") + command.count("`") <= _MAX_SUBSTITUTIONS
        found = _read(where) if readable else DeleteSummary()
        found = _masked(found, command)
    except Exception:
        # The request must still reach the person, who can read the command.
        logger.warning("could not work out what a flagged command deletes", exc_info=True)
        found = DeleteSummary()
    return found if certain or found.targets else None


def _read(where: _Where) -> DeleteSummary:
    walk = _Deletes(where)
    for _script in walk.scripts(where.command):
        pass
    found = walk.found
    targets = [*found.targets, *(target for name, target in found.in_variables.items() if name not in found.ran)]
    if targets:
        return DeleteSummary(tuple(dict.fromkeys(targets)))
    if found.only_text:
        return DeleteSummary(only_text_of=tuple(dict.fromkeys(found.only_text)))
    only_comment = not found.mentioned and "<<" not in where.command and _mentions(where.command)
    return DeleteSummary(only_text_of=("a comment",) if only_comment else ())


def _environment(where: _Where) -> dict[str, str]:
    """The variables the shell starts with that the command names and that hold a path. Nothing else is taken
    from it: this process's own environment is not the terminal's, and another value could be a credential."""
    if not where.local:
        return {}
    found = {"HOME": _command_env().get("HOME", "")}
    for file in where.exports:
        try:
            with open(file, encoding="utf-8-sig") as lines:
                for match in map(_EXPORT_RE.fullmatch, lines):
                    if match and re.search(rf"\$\{{?{match[1]}\b", where.command) or match and match[1] == "HOME":
                        found[match[1]] = match[2]
            break
        except OSError:
            continue
    return {name: value for name, value in found.items()
            if _PLAIN_PATH_RE.fullmatch(value) and redact_sensitive_text(f"{name}={value}", force=True) == f"{name}={value}"}


# --- masking ----------------------------------------------------------------------------------

_MIN_SECRET = 4
_PIECE_RE = re.compile(r"([\s\"'`=:@/;,|&<>(){}\[\]$]+)")


def _masked(found: DeleteSummary, command: str) -> DeleteSummary:
    """*found* showing nothing the masked command hides. A credential is often known by what stands before it
    (``--password X``), which a path on its own has lost, so what the command's masking removed goes here too."""
    hidden = set(_PIECE_RE.split(command)) - set(_PIECE_RE.split(redact_sensitive_text(command, force=True)))
    inside = sorted((piece for piece in hidden if len(piece) >= _MIN_SECRET), key=len, reverse=True)

    def safe(text: str, cut: int | None = None) -> str:
        for piece in inside:  # also as part of a longer word: `/tmp/run-$TOKEN`
            text = text.replace(piece, "***")
        text = "".join("***" if piece in hidden else piece for piece in _PIECE_RE.split(text))
        text = redact_approval_display(text, force=True)
        text = reveal_hidden(text).replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
        # Cut last: a cut can take away the `@host` that gives a password away.
        return text if cut is None or len(text) <= cut else text[:cut] + "…"

    return replace(found, targets=tuple(
        replace(target, text=safe(target.text, None if target.resolved else _MAX_EXCERPT), detail=safe(target.detail))
        for target in found.targets))


# --- reading the command ----------------------------------------------------------------------

class _Found:
    """What the walk and its subshells found."""

    def __init__(self) -> None:
        self.targets: list[Target] = []
        self.in_variables: dict[str, Target] = {}  # a delete kept in a variable
        self.ran: set[str] = set()  # the variables run as commands, so read already
        self.only_text: list[str] = []
        self.mentioned = False  # outside comments


@dataclass(frozen=True)
class _Place:
    """Where a simple command stands on its line."""
    before: str  # the operators since the previous command
    after: str
    follower: str  # the next command's name
    readers: tuple[str, ...]  # the commands its output is piped through


@dataclass(frozen=True)
class _Block:
    """An open ``if``/loop/function/subshell. ``chain`` is the ``&&`` list it opened in."""
    kind: str
    chain: object
    branch: object
    cwd_scope: tuple


def _name_of(words: list[str]) -> str:
    while words and words[0] in _SHELL_KEYWORDS:
        words = words[1:]
    index = _executed_command_index(words)
    return "" if index is None else _executable_name(words[index])


def _pipes(operator: str) -> bool:
    return operator.strip("()") in ("|", "|&")


def _places(tokens: list[str]) -> Iterator[_Place]:
    commands: list[list[str]] = []
    operators = [""]
    for segment in _split_segments(tokens, keep_controls=True):
        if set(segment[0]) <= set(";&|()"):
            operators[-1] += segment[0]
        else:
            commands.append(segment)
            operators.append("")
    for index in range(len(commands)):
        last = index
        while last + 1 < len(commands) and _pipes(operators[last + 1]):
            last += 1
        yield _Place(operators[index], operators[index + 1],
                     _name_of(commands[index + 1]) if index + 1 < len(commands) else "",
                     tuple(_name_of(words) for words in commands[index + 1:last + 1]))


def _operands(args: list[str], value_options: frozenset[str] = frozenset()) -> list[str]:
    operands: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            return [*operands, *words]
        if word in value_options:
            next(words, None)
        elif not word.startswith("-") or word == "-":
            operands.append(word)
    return operands


def _literal_names(text: str) -> set[str]:
    """Variables *text* somewhere quotes or escapes. Each line is read on its own as well: an apostrophe in a
    comment or heredoc throws off the quotes after it."""
    names: set[str] = set()
    for part in {text, *text.split("\n")}:
        for match in _QUOTED_RE.finditer(part):
            kept = [match["escaped"] or "", match["single"] or "", *re.findall(r"\\(\$\{?\w+)", match["double"] or "")]
            names.update(name for piece in kept for name in re.findall(r"\$\{?(\w+)", piece))
    return names


def _mentions(text: str) -> bool:
    return _MENTION_RE.search(text) is not None


class _Deletes(_Walk):
    """Collects what the command deletes while following its directories and variables. A value set in one
    branch, or after a command that can fail, counts only where that same branch or ``&&`` list goes on."""

    def __init__(self, where: _Where) -> None:
        super().__init__(where.cwd or "/")
        text = where.command
        self.variables = _environment(where)
        home = self.variables.get("HOME")
        self.command, self.local = text, where.local
        self.cwd = os.path.join(home or "~", where.cwd[2:]) if where.cwd and where.cwd.startswith("~/") else where.cwd
        if self.cwd is not None and not os.path.isabs(self.cwd):
            self.cwd = None
        self.found = _Found()
        self._texts: dict[str, str] = {}  # what each variable was set to, as far as the text says
        self._cwd_text = ""  # the same for the folder
        self._scopes: dict[str, tuple] = {}
        self._loops: dict[str, tuple[list[str], object]] = {}
        self._open: tuple[_Block, ...] = ()
        self._chain: object = object()
        self._cwd_scope: tuple = ()
        self._place = _Place("", "", "", ())
        self._pending: Iterator[_Place] = iter(())
        self._saves_output = False
        self._read_code = False  # the command at hand holds code that was read
        self._wrappers: list[str] = []  # what runs the command at hand: `sudo`, `HOME=/x`
        self._defines = False  # the last command was `name()`
        # An `eval` can set anything; a new link changes where a path leads.
        self._unsettled = re.search(r"(?<![\w-])eval\b", text) is not None
        self._links = re.search(r"(?<![\w-])(?:ln|mount)\s", text) is not None
        self._captured = False  # inside ``$(...)``: what is printed may run
        self._expands_heredocs = re.search(r"<<-?\s*\w", text) is not None
        self._runs_printed = _RUNS_PRINTED_RE.search(text) is not None
        self._stops_on_error = re.search(r"\bset\s+-\w*e", text) is not None
        self._moves = _MOVE_RE.search(text) is not None
        loop = re.search(r"\bdo\b", text)
        self._loop_moves = loop is not None and _MOVE_RE.search(text, loop.end(), max(text.rfind("done"), 0)) is not None
        self._unknown = {name for match in _BOUND_ELSEWHERE_RE.finditer(text)
                         for group in match.groups() if group for name in re.findall(r"[A-Za-z_]\w*", group)}
        self._literal = _literal_names(text)
        self._assigned = Counter(match[1] for match in re.finditer(r"(?<![\w$])([A-Za-z_]\w*)=", text))
        if _LOOP_RE.search(text):  # a later assignment can come first at run time
            self._unknown |= {name for name, times in self._assigned.items() if times > 1 or name in self.variables}

    def _child(self) -> Self:
        child = super()._child()
        child._scopes, child._loops, child._texts = dict(self._scopes), dict(self._loops), dict(self._texts)
        child._enter("(")
        child._captured = True
        return child

    def _shell(self, text: str, depth: int, *, exported_only: bool = False) -> Iterator[Script]:
        """Walk shell text the command runs."""
        if depth >= _MAX_NESTING:
            if _mentions(text):
                self._doubt(text)
            return
        child = self._child()
        child._captured = self._captured
        if self._wrappers:  # another user's or a changed environment
            child.variables, child._texts = {}, {}
            if self._moved_by(self._wrappers):
                child.cwd, child._cwd_text = None, ""
        elif exported_only:
            child.variables = {name: value for name, value in self.variables.items() if name not in self._texts}
            child._texts = {}
        yield from child.scripts(text, depth + 1)

    # --- where a command stands

    def _lines(self, text: str) -> Iterator[tuple[str, list[str]]]:
        for line, substitutions in _logical_lines(text, unquoted=True):
            self.found.mentioned = self.found.mentioned or any(
                _mentions(part) or _LOOSE_RE.search(part) for part in [line, *substitutions])
            yield line, substitutions

    def _unread(self, line: str) -> None:
        for part in line.split("\n"):
            if _mentions(part) and _tokens(part) is None:
                self._doubt(part)

    def _line(self, tokens: list[str], body: str | None, depth: int) -> Iterator[Script]:
        self._pending = _places(tokens)
        yield from super()._line(tokens, body, depth)

    def _path_here(self) -> tuple:
        return (*(part for block in self._open for part in (block.chain, block.branch)), self._chain)

    def _holds(self, scope: tuple) -> bool:
        return self._path_here()[:len(scope)] == scope

    def _scope(self, *, certain: bool) -> tuple:
        """Where what this command sets is known to hold: nowhere after ``||``, in a pipe or in the background."""
        before, after = self._place.before, self._place.after.lstrip(")")
        if before.endswith(("|", "|&")) or re.match(r"\|(?!\|)|&(?!&)", after):
            return (object(),)
        here = self._path_here()
        return here[:-1] if certain else here

    def _enter(self, kind: str) -> None:
        if len(self._open) >= _MAX_OPEN:
            raise ValueError("nested too deeply to read")
        self._open = (*self._open, _Block(kind, self._chain, object(), self._cwd_scope))

    def _leave(self) -> None:
        if self._open:
            self._chain = self._open[-1].chain
            self._open = self._open[:-1]

    def _branch(self) -> None:
        if self._open:
            self._open = (*self._open[:-1], replace(self._open[-1], branch=object()))

    def _saw(self, segment: list[str]) -> None:
        self._place = next(self._pending, _Place("", "", "", ()))
        before = self._place.before
        function = self._defines or "()" in before
        self._defines = "()" in self._place.after
        for operator in _LINE_OPERATOR_RE.findall(before.replace("()", "")) or [";"]:
            if operator == "(":
                self._enter("function (" if function else "(")
            elif operator == ")":
                if self._open and self._open[-1].kind in ("(", "function ("):
                    self._cwd_scope = self._open[-1].cwd_scope
                    self._leave()
                continue
            elif operator == ";;":
                self._branch()
            if operator not in ("&&", "|", "|&"):
                self._chain = object()
        words = segment
        while words:
            word = words[0]
            if word in ("fi", "done", "esac", "}"):
                self._leave()
            elif word in ("else", "elif"):
                self._branch()
            elif word in ("if", "while", "until", "{", "for", "select", "case", "function"):
                self._enter("function" if word == "function" or (word == "{" and function) else word)
                if word in ("for", "select") and words[2:3] == ["in"]:
                    self._loops[words[1]] = words[3:], self._open[-1].branch
                if word in ("for", "select", "case"):
                    break
                if word == "function":  # function NAME {
                    self._defines = "{" not in words
                    words = words[words.index("{"):] if "{" in words else words[:1]
            elif word not in _SHELL_KEYWORDS:
                break
            words = words[1:]
        self._saves_output = any(
            ">" in operator and set(operator) <= set("<>|&") and target != "/dev/null"
            and not (operator.endswith("&") and re.fullmatch(r"\d+|-", target))
            for operator, target in pairwise(segment))

    # --- one simple command

    def _segment(self, words: list[str], stdin: str | None, piped: list[str] | None,
                 body: str | None, depth: int) -> Iterator[Script]:
        if words[0] == "function":
            words = words[words.index("{") + 1:] if "{" in words else []
            if not words:
                return
        before_it = self._known_cwd()
        self._read_code = False
        index = _executed_command_index(words)
        self._wrappers = words[:index or 0]
        assigned = words[1:] if words[0] in _DECLARATIONS else words
        pairs = [_ASSIGNMENT_RE.fullmatch(word) for word in assigned]
        texts = {match[1]: self._settled_text(match[2]) for match in pairs if match}
        for script in super()._segment(words, stdin, piped, body, depth):
            self._code(script.text or "", is_shell=script.path is not None and script.path.suffix in ("", ".sh", ".bash", ".zsh"))
        if pairs and all(pairs):
            self._assign({match[1]: match[2] for match in pairs if match}, texts)
        else:
            if index is not None:
                words = [*words[:index], *self._spelled_out(words[index:])]
                index = _executed_command_index(words)
            if index is not None:
                self._ran(words[:index], words[index:], piped, body, before_it, depth)
            elif _LOOSE_RE.search(" ".join(words)):  # `env -S 'rm x'`
                self._doubt(" ".join(words))
        yield from ()

    def _spelled_out(self, words: list[str]) -> list[str]:
        """*words* with a program named by a variable (``$RM -rf x``) filled in."""
        value = self._expand(words[0]) if "$" in words[0] else None
        if value is None:
            return words
        self.found.ran.update(match[1] or match[2] for match in _VARIABLE_RE.finditer(words[0]))
        return [*value.split(), *words[1:]]

    def _assign(self, values: dict[str, str], texts: dict[str, str]) -> None:
        for name, value in values.items():
            self._texts[name] = texts[name]
            self._scopes[name] = self._scope(certain=not self._place.before.endswith("&&"))
            stored = self.variables.get(name, "")
            if stored.startswith("~"):
                home = self._home_path(stored) if value == stored else None
                if home is None:
                    self.variables.pop(name, None)
                else:
                    self.variables[name] = home
            if _mentions(value + " /x") or _LOOSE_RE.match(value):
                self.found.in_variables[name] = self._doubtful(f"{name}={value}")

    def _ran(self, wrappers: list[str], words: list[str], piped: list[str] | None, body: str | None,
             cwd: str | None, depth: int) -> None:
        name, args = _executable_name(words[0]), words[1:]
        if name in ("cd", "pushd", "popd"):
            self._moved(args)
        elif name in ("eval", "trap"):
            text = " ".join(args) if name == "eval" else "".join(_operands(args)[:1])
            if name == "trap":  # runs later, like a function
                self._enter("function")
            for _script in self._shell(text, depth):
                pass
            if name == "trap":
                self._leave()
        elif name in _REMOVERS or name in ("find", "xargs") or (name == "git" and self._git_deletes(args)):
            before = len(self.found.targets)
            if self._moved_by(wrappers) or (name == "git" and self._elsewhere(wrappers, args)):
                self._doubt(" ".join([*wrappers, *words]))
            elif name == "find":
                self._find(args, cwd)
            elif name == "xargs":
                self._xargs(words, piped)
            elif name == "git":
                self._git(args, cwd)
            elif not {"--help", "--version"} & set(args):
                if name == "shred":
                    args = ["-n" if re.fullmatch(r"-[a-zA-Z]*[ns]", word) else word for word in args]
                self._add(_operands(args, _SHRED_VALUES if name == "shred" else frozenset()), cwd)
            if len(self.found.targets) == before and _mentions(" ".join(words)) and name in ("find", "xargs"):
                self.found.only_text.append(name)
        elif name == "hermes" and args[:1] in (["kanban"], ["send"]) and _mentions(" ".join(args)):
            self.found.only_text.append(f"hermes {args[0]}")
        elif name == "git" and self._git_parts(args)[1][:1] and self._git_parts(args)[1][0] in _GIT_RECORDS:
            if _mentions(" ".join(args)) or _mentions(body or ""):
                self.found.only_text.append(name)
        else:
            self._other(name, " ".join([*wrappers, *words]), body or "")

    def _other(self, name: str, text: str, body: str) -> None:
        """A command that deletes nothing itself, though what it holds may run."""
        is_text = name in _SEARCHERS | _PRINTERS
        said = _mentions(text) or (not is_text and _LOOSE_RE.search(text) is not None)
        held = [line for line in body.split("\n") if _mentions(line) or (not is_text and _LOOSE_RE.search(line))]
        if self._read_code or not (said or held):  # its inline code or shell text was read
            return
        may_run = (self._captured or self._runs_printed or (self._saves_output and said)
                   or (self._expands_heredocs and re.search(r"\$\(|`", body) is not None))
        inert = (name in _SEARCHERS or (name in _PRINTERS and not may_run)
                 or (name == "sed" and re.search(r" -n\b", text) is not None)
                 or (name == "awk" and not re.search(r"system|\||getline", text)))
        readers = _FILTERS | {"tee", "git"} if name in _SEARCHERS else _FILTERS
        if inert and all(reader in readers for reader in self._place.readers):
            self.found.only_text.append(name)
        elif said:
            self._doubt(text)
        else:
            for line in held[:_MAX_LINES]:
                self._doubt(line)

    def _moved_by(self, wrappers: list[str]) -> bool:
        """The wrapper runs the command in another folder or file system."""
        names = [word for word in wrappers if not word.startswith("-") and "=" not in word]
        return bool(names) and (_executable_name(names[0]) not in _PLAIN_WRAPPERS
                                or any(map(_MOVING_OPTION_RE.fullmatch, wrappers)))

    def _moved(self, args: list[str]) -> None:
        """A ``cd`` counts from here on only if it cannot fail, or if a failure ends the command."""
        place = self._place
        self.cwd = self.cwd and os.path.normpath(self.cwd)  # the shell drops `link/..` without following the link
        stays = bool(self.local and self.cwd and os.path.isdir(self.cwd)) \
            or (self._stops_on_error and place.after not in ("&&", "||")) \
            or (place.after == "||" and place.follower in ("exit", "return"))
        self._cwd_scope = self._scope(certain=stays and not place.before.endswith("&&"))
        self._cwd_text = self.cwd or self._settled_text("".join(_operands(args)[:1]))

    def _inline(self, text: str, kind: str, spec: _Interpreter, depth: int) -> Iterator[Script]:
        text = self._as_written(text)
        self._read_code = True
        if spec.is_shell:  # a quoted heredoc sees only exported variables
            yield from self._shell(text, depth, exported_only=kind == "heredoc")
        else:
            self._code(text)

    # --- the delete commands

    def _git_deletes(self, args: list[str]) -> bool:
        return self._git_parts(args)[1][:1] in (["rm"], ["clean"])

    @staticmethod
    def _git_parts(args: list[str]) -> tuple[str | None, list[str]]:
        folder = None
        while args and args[0].startswith("-"):
            if args[0] == "-C":
                folder = args[1] if len(args) > 1 else None
            args = args[2 if args[0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1:]
        return folder, args

    @staticmethod
    def _elsewhere(wrappers: list[str], args: list[str]) -> bool:
        """Git is pointed at a tree other than the folder it runs in."""
        return (args.count("-C") > 1 or any(word.startswith("GIT_") for word in wrappers)
                or any(word.startswith(("--git-dir", "--work-tree")) for word in args))

    def _git(self, args: list[str], cwd: str | None) -> None:
        folder, (command, *rest) = self._git_parts(args)
        if command == "clean":  # `-fdxe keep`, `-fdxekeep`: what follows the `e` is kept, not deleted
            rest = [re.sub(r"^-[a-zA-Z]*?e(?=(.?))", lambda match: "-e" + "=" * bool(match[1]), word)
                    if re.match(r"-[a-zA-Z]", word) else word for word in rest]
        options = [word for word in rest if word.startswith("-")]
        harmless = [word for word in options
                    if word in ("--cached", "--dry-run") or re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", word)]
        if harmless:
            self.found.only_text.append(f"git {command} {harmless[0]}")
            return
        paths = _operands(rest, frozenset({"-e", "--exclude"}) if command == "clean" else frozenset())
        if command == "clean":
            paths = paths or ["."]
        if any(path.startswith(":") for path in paths):  # git's own path syntax: `:/` is the whole repository
            self._doubt(" ".join(["git", *args]))
            return
        if folder is not None:
            paths = [path if path.startswith("/") else folder if path == "." else f"{folder}/{path}" for path in paths]
        self._add(paths, cwd, note="untracked files in it" if command == "clean" else "")

    def _find(self, args: list[str], cwd: str | None) -> None:
        args = [word.translate(_UNQUOTED_PUNCTUATION) for word in args]
        while args and (args[0] in ("-H", "-L", "-P", "-D") or args[0].startswith("-O")):
            args = args[2 if args[0] == "-D" else 1:]
        start = next((i for i, word in enumerate(args) if word.startswith("-") or word in ("(", ")", "!", ",")), len(args))
        paths, rest = args[:start] or ["."], iter(args[start:])
        kept: list[str] = []
        others: list[str] = []
        deletes = False
        for word in rest:
            if word in _FIND_EXEC:
                command = []
                for part in rest:
                    if part == ";" or (part == "+" and command[-1:] == ["{}"]):
                        break
                    command.append(part)
                name = _name_of(command)
                if name in _REMOVERS:
                    deletes = True
                    operands = _operands(command[command.index(next(w for w in command if _executable_name(w) == name)) + 1:])
                    others += [operand for operand in operands if "{}" not in operand]
                    if all(operand == "{}" for operand in operands if "{}" in operand):
                        continue
                elif name not in _SEARCHERS and (_mentions(" ".join(command)) or _LOOSE_RE.search(" ".join(command))):
                    self._doubt(" ".join(["find", *args]))  # a shell can delete more than find matches
                    return
                kept += [word, *command]
            else:
                deletes = deletes or word == "-delete" or _FIND_DYNAMIC_RE.fullmatch(word) is not None
                if word not in _FIND_SILENT:
                    kept.append(word)
        if deletes:
            self._add(paths, cwd, note="only what find matches:" if kept else "", detail=self._as_written(" ".join(kept)))
            self._add(others, cwd)

    def _xargs(self, words: list[str], piped: list[str] | None) -> None:
        text = " ".join(words)
        index = 1
        while index < len(words) and words[index].startswith("-"):
            index += 2 if words[index] in _XARGS_VALUES else 1
        if _name_of(words[index:]) not in _SEARCHERS and _mentions(text + " /x"):
            source = f"{' '.join(piped)} | " if piped else ""
            self._doubt(source + text, note="the paths come from another command")

    def _code(self, text: str, *, is_shell: bool = False) -> None:
        hits = [hit.excerpt for hit in find_deletes(text)]
        pattern = _LOOSE_RE if is_shell else _CODE_DELETE_RE
        lines = [line.strip() for line in text.split("\n") if pattern.search(line) and not line.lstrip().startswith("#")]
        for excerpt in [*hits, *lines[:_MAX_LINES]]:
            self._doubt(excerpt, note="in code it runs")

    # --- paths

    def _doubt(self, text: str, note: str = "can't tell what this deletes") -> None:
        self.found.targets.append(self._doubtful(text, note))

    def _doubtful(self, text: str, note: str = "can't tell what this deletes") -> Target:
        return Target(self._as_written(text).strip(), False, note)

    def _add(self, words: Iterable[str], cwd: str | None, note: str = "", detail: str = "") -> None:
        for word in words:
            for spelled, whole in self._each_loop_value(word):
                path = self._resolve(spelled, cwd) if whole else None
                text = path or self._settled_text(spelled) or '""'
                extra = note, detail
                if path is None and not note and not text.startswith(("/", "~", "$", '"')):
                    extra = ("in", cwd) if cwd else ("after cd", self._cwd_text) if self._cwd_text else extra
                self.found.targets.append(Target(text, path is not None, *extra))

    def _settled_text(self, word: str) -> str:
        """*word* as written, with the variables this command itself settles filled in."""
        def value(match: re.Match) -> str:
            name = match[1] or match[2]
            if self._unsettled or name in self._unknown | self._literal or not self._holds(self._scopes.get(name, ())):
                return match[0]
            return self.variables.get(name) or self._texts.get(name) or match[0]
        return self._as_written(_VARIABLE_RE.sub(value, word))

    def _as_written(self, text: str) -> str:
        for number, inner in enumerate(self.substitutions):
            text = text.replace(_placeholder(number), f"$({inner})")
        return text.translate(_UNQUOTED_PUNCTUATION)

    def _known_cwd(self) -> str | None:
        """The folder a relative path is in, when the text settles it."""
        kinds = {block.kind for block in self._open}
        unsettled = self._unsettled or (self._moves and kinds & {"function", "function ("}) or (self._loop_moves and kinds & {"for", "while", "until"})
        return None if unsettled or not self._holds(self._cwd_scope) else self.cwd

    def _each_loop_value(self, word: str) -> Iterator[tuple[str, bool]]:
        """*word* for each value of the loops it is in, and whether that is surely one path."""
        spellings = [(word, True)]
        for name, (values, branch) in self._loops.items():
            variable = re.compile(rf"\$(?:\{{{name}\}}|{name}(?!\w))")
            if (not variable.search(word) or name in self._assigned or name in self._literal
                    or not any(block.branch is branch for block in self._open)
                    or len(spellings) * len(values) > _MAX_LOOP):
                continue
            spellings = [(variable.sub(lambda _, value=value: value, spelling), whole and not re.search(r"\s", value))
                         for spelling, whole in spellings for value in values]
        yield from spellings

    def _expand(self, word: str) -> str | None:
        for match in _VARIABLE_RE.finditer(word):
            name = match[1] or match[2]
            if name == "PWD":
                if self._known_cwd() is None:
                    return None
            elif self._unsettled or name in self._unknown | self._literal or not self._holds(self._scopes.get(name, ())):
                return None
        return super()._expand(word)

    def _home_path(self, word: str) -> str | None:
        home = self.variables.get("HOME")
        quoted = re.search(r"""["'\\]~""", self.command) is not None
        plain = word == "~" or word.startswith("~/")
        return home + word[1:] if home and plain and not quoted and not self._unsettled and self._holds(self._scopes.get("HOME", ())) else None

    def _resolve(self, word: str, cwd: str | None) -> str | None:
        """The full path *word* names, or None when only the run settles it."""
        path = self._home_path(word) if word.startswith("~") else self._expand(word)
        if path is not None and "$" in path:
            path = self._expand(path)
        values = [self.variables.get(match[1] or match[2], "") for match in _VARIABLE_RE.finditer(word)]
        if not path or _PATTERN_RE.search(path) or path.startswith("~") or any(re.search(r"\s", v) for v in values):
            return None
        if not path.startswith("/"):
            if cwd is None:
                return None
            path = os.path.join(cwd, path)
        if not self.local:
            return None if ".." in path.split("/") else os.path.normpath(path)
        # The entry itself goes, not what a link leads to, but its folder may be reached through one.
        folder, entry = os.path.split(path)
        if self._links and not os.path.isdir(folder):
            return None
        return os.path.realpath(path) if entry in ("", ".", "..") else os.path.join(os.path.realpath(folder), entry)
