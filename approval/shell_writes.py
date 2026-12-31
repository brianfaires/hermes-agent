"""Files a shell command writes, removes or replaces, read from its text.

The ordinary forms: redirections, ``tee``, ``cp``/``mv``/``ln``/``install``/``rsync``, in-place ``sed``/``perl``/``ruby``,
``touch``/``truncate``/``rm``, ``dd of=``, ``sort -o``, and ``curl``/``wget`` downloads, followed through ``cd``, plain
variables, ``for`` lists, globs, wrappers (``sudo``), subshells, ``eval`` and ``bash -c``/heredoc shell text.

It is not a sandbox (SECURITY.md 2.4). Not seen: code in another language (``python -c``), a script file's own
writes, git, archives, recursive copies of a tree, ``patch < diff``, a command run by another one (``xargs``,
``find -exec``, ``flock``), here-strings, brace expansion, and names only known when the command runs.
"""
from __future__ import annotations

import glob
import os
import re
from collections.abc import Iterable, Iterator
from itertools import islice, pairwise

from approval.script_scan import _SHELL_KEYWORDS, Script, _strip_redirects, _Walk
from cron.lifecycle_guard import _executable_name, _executed_command_index
from tools.skill_lock import _operands, _target_directory

_EVERY_OPERAND = frozenset({
    "tee", "touch", "truncate", "shred", "rm", "unlink", "sponge", "patch", "dos2unix", "unix2dos",
    "ed", "ex", "vi", "vim", "nvim", "nano"})
_COPIES = frozenset({"cp", "mv", "ln", "install", "rsync", "scp"})
_SCRIPT_FLAG_RE = {  # the option whose value is the edit script
    "sed": re.compile(r"-[A-Za-z]*[ef]|--expression|--file"),
    "perl": re.compile(r"-[A-Za-z0]*[eE]"),
    "ruby": re.compile(r"-[A-Za-z0]*e"),
}
_IN_PLACE_RE = re.compile(r"--in-place|-(?![MI])[A-Za-z0]*i")
# Options followed by a value that names no written file.
_VALUE_OPTIONS = {
    "touch": frozenset({"-r", "-d", "-t"}),
    "truncate": frozenset({"-r", "-s"}),
    "rsync": frozenset({"--exclude", "--include", "--filter", "-f", "--exclude-from", "--include-from",
                        "--files-from", "-e", "--rsh"}),
}
_REMOTE_RE = re.compile(r"[^/]+:")  # rsync/scp host:path
_MAX_EXPANSION = 1000  # files one word may stand for


def _without_values(name: str, args: list[str]) -> list[str]:
    options = _VALUE_OPTIONS.get(name, frozenset())
    return [word for before, word in pairwise(["", *args]) if before not in options]


def _edited(args: list[str], script_flag: re.Pattern) -> list[str]:
    """The files of an in-place edit: its operands without the edit script."""
    files: list[str] = []
    has_script = False
    words = iter(args)
    for word in words:
        if script_flag.fullmatch(word):
            has_script = True
            next(words, None)
        elif word.startswith(("--expression=", "--file=")):
            has_script = True
        elif word and not word.startswith("-"):
            files.append(word)
    return files if has_script else files[1:]


def _downloaded(name: str, args: list[str]) -> list[str]:
    """Where ``curl``/``wget`` saves: the named file, else the URL's own file name."""
    short, long = ("o", "--output") if name == "curl" else ("O", "--output-document")
    flag = re.compile(rf"-[A-Za-z]*{short}(.*)|{long}(?:=(.*))?", re.DOTALL)
    named = [match[1] or match[2] or following for word, following in pairwise([*args, ""])
             if (match := flag.fullmatch(word))]
    by_url = name == "wget" or any(re.fullmatch(r"-[A-Za-z]*O|--remote-name(?:-all)?", word) for word in args)
    if named or not by_url or "--spider" in args:
        return named
    return [re.split(r"[?#]", word)[0].rsplit("/", 1)[-1] for word in _operands(args)]


class _Writes(_Walk):
    """Collects written files while the walk follows the command's directories and variables."""

    def __init__(self, cwd: str) -> None:
        super().__init__(cwd)
        self.cwd = str(self._path(cwd) or cwd)  # a `~` workdir
        self.files: dict[str, None] = {}  # shared with subshells, in order
        self.loops: dict[str, list[str]] = {}  # `for NAME in WORDS`

    def _saw(self, segment: list[str]) -> None:
        for operator, target in pairwise(segment):
            is_redirect = ">" in operator and set(operator) <= set("<>|&")
            if is_redirect and not (operator.endswith("&") and re.fullmatch(r"\d+|-", target)):
                self._add([target])
        words = _strip_redirects(segment)[0]
        while words and words[0] in _SHELL_KEYWORDS:
            words = words[1:]
        if words[:1] == ["for"] and words[2:3] == ["in"]:
            self.loops[words[1]] = words[3:]
            return
        index = _executed_command_index(words)
        if index is None:
            return
        name, args = _executable_name(words[index]), words[index + 1:]
        if name == "eval":
            self._child()._read(" ".join(args))
        self._add(self._written_by(name, _without_values(name, args)))

    def _read(self, command: str) -> None:
        for _script in self.scripts(command):
            pass

    def _file(self, word: str, kind: str) -> Iterator[Script]:
        """A script file's own writes are not looked for, so it is never opened."""
        yield from ()

    def _module(self, name: str) -> Iterator[Script]:
        yield from ()

    def _written_by(self, name: str, args: list[str]) -> list[str]:
        if name in _EVERY_OPERAND:
            return _operands(args)
        if name in _COPIES:
            return self._copied(name, args)
        if name in _SCRIPT_FLAG_RE:
            return _edited(args, _SCRIPT_FLAG_RE[name]) if any(map(_IN_PLACE_RE.match, args)) else []
        if name in ("curl", "wget"):
            return _downloaded(name, args)
        if name == "sort":
            return [following for word, following in pairwise(args) if word in ("-o", "--output")]
        return [arg[3:] for arg in args if arg.startswith("of=")] if name == "dd" else []

    def _copied(self, name: str, args: list[str]) -> list[str]:
        """Destinations; a directory receives each source under its own name. ``mv`` also removes its sources."""
        directory, rest = _target_directory(args)
        sources = _operands(rest)
        if directory is None:
            if name == "ln" and len(sources) == 1:  # `ln -s ../AGENTS.md`
                directory = "."
            elif sources:
                directory = sources.pop()
        if directory is None or (name in ("rsync", "scp") and _REMOTE_RE.match(directory)):
            return []
        removed = sources if name == "mv" else []
        if directory.endswith("/") or any(map(os.path.isdir, self._paths(directory))):
            names = [os.path.basename(path) for source in sources for path in self._paths(source)]
            return [*removed, *(os.path.join(directory, name) for name in names)]
        return [*removed, directory]

    def _add(self, words: Iterable[str]) -> None:
        for word in words:
            self.files.update(dict.fromkeys(self._paths(word)))

    def _paths(self, word: str) -> Iterator[str]:
        """Every file *word* can stand for. One that needs a value unknown here stays as written: its last
        part may still name the file (``$DIR/AGENTS.md``)."""
        for spelled in self._each_loop_value(word):
            path = str(self._path(spelled) or spelled)
            matches = list(islice(glob.iglob(path), _MAX_EXPANSION)) if glob.has_magic(path) else []
            yield from matches or [path]

    def _each_loop_value(self, word: str) -> list[str]:
        spellings = [word]
        for name, values in self.loops.items():
            variable = re.compile(rf"\$(?:\{{{re.escape(name)}\}}|{re.escape(name)}(?!\w))")
            if variable.search(word):
                spellings = list(islice((variable.sub(lambda _, value=value: value, spelling)
                                         for spelling in spellings for value in values), _MAX_EXPANSION))
        return spellings


def written_files(command: str, cwd: str) -> list[str]:
    """Files *command*, run from *cwd*, visibly writes, removes or replaces."""
    walk = _Writes(cwd)
    walk._read(command)
    return list(walk.files)
