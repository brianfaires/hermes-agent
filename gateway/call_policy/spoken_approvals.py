"""What a tool approval sounds like in a call: the line that asks for it, and whether the next
utterance answers it.

Speech is a looser channel than a tapped button, so :func:`spoken_answer` only grants what was plainly
granted: the word "approve" with nothing else in the sentence but filler or the request's own target
("I approve writing to agents.md"). A sentence that names another target, asks something, or hedges is
no answer. A bare "yes" counts only for a request the call heard in full, a bare "approve" also for one
that could only be shown in the chat; before that, only an answer that names the request counts, since
the rest may be meant for something else. Refusing is easier than granting, on purpose.
"""

from __future__ import annotations

import re
from itertools import permutations
from typing import Optional

from speech.synthesis.text_normalize import prepare_spoken_text

# A command longer than this is not read out: the line gives its reason and points at the chat.
_MAX_SPOKEN_COMMAND = 80
_MAX_SPOKEN_FILES = 4
_MAX_REASON = 160
_WRITE_TO = "<write to "  # how the file gates display their request

_APPROVE = frozenset({"approve", "approved"})
_YES = frozenset({"yes", "yeah", "yep", "yup"})
_GO = (("go", "ahead"), ("do", "it"))
# A grant without the word "approve": whole phrases only, so "yeah, it ..." is not one.
_YES_PHRASE = re.compile(
    r"(?:(?:yes|yeah|yep|yup|ok|okay|please|thanks|thank you|go ahead(?: and)?"
    r"|(?:do|run|write) (?:it|that|this|the command|the files?)(?: now)?)(?: |$))+")
# Speech drops paths and file names, so what is being approved is spelled out in words.
_SPELLED = {
    ".": "dot", "/": "slash", "-": "dash", "_": "underscore", "~": "tilde", ":": "colon", "=": "equals",
    "|": "pipe", ">": "greater than", "<": "less than", "&": "ampersand", "*": "star", "@": "at",
    "+": "plus", ",": "comma", ";": "semicolon", '"': "quote", "'": "quote", "$": "dollar",
    "(": "open bracket", ")": "close bracket"}
_NO = frozenset({"no", "nope"})
_DENY = frozenset({"deny", "denied", "reject", "rejected"})
_DENY_OPENINGS = (("do", "not"), ("dont",), ("i", "dont"), ("i", "do", "not"))
_NOT_A_REFUSAL = (("no", "problem"), ("no", "worries"))
# A sentence ending here was cut off by a pause ("Yeah, I ..."): the rest may take it back.
_DANGLING = frozenset({"i", "and", "the", "a", "to", "of", "for", "my", "so", "do", "in", "um", "uh", "well"})
_LEAD_IN = frozenset({"uh", "um", "so", "well", "ok", "okay", "alright", "sorry", "hey"})
# Words that hedge, limit or reverse a grant.
_HEDGES = _NO | _DENY | frozenset({
    "cancel", "not", "dont", "never", "wait", "stop", "hold", "unless", "until", "if", "but", "except", "only",
    "after", "before", "cant", "cannot", "wont", "instead", "or"})
# Words that add nothing to a grant: how people phrase it, and the generic nouns for the request.
_FILLER = _LEAD_IN | _YES | frozenset({
    "i", "it", "that", "this", "the", "a", "to", "for", "of", "my", "and", "go", "ahead", "please",
    "now", "thanks", "thank", "you", "write", "writing", "edit", "editing", "update", "updating",
    "change", "changing", "changes", "file", "files", "command", "run", "running", "request",
    "md", "dot", "in", "folder"})


def _words(text: str) -> tuple[str, ...]:
    return tuple(re.sub(r"[\W_]+", " ", re.sub(r"['\u2019]", "", text.casefold())).split())


def _starts(words: tuple[str, ...], openings) -> bool:
    return any(words[:len(opening)] == opening for opening in openings)


def _drop_lead_in(words: tuple[str, ...]) -> tuple[str, ...]:
    at = 0
    while at < len(words) and words[at] in _LEAD_IN:
        at += 1
    return words[at:]


def _refuses(words: tuple[str, ...], known: bool) -> bool:
    if words[0] in _DENY or words[:2] in {("i", "deny"), ("i", "reject")}:
        return True
    if not known or _starts(words, _NOT_A_REFUSAL):
        return False
    if words[0] in _NO:  # "no, go ahead" is neither
        rest = words[1:]
        return bool(set(rest) & _HEDGES) or not (set(rest) & _APPROVE or _starts(_drop_lead_in(rest), _GO))
    # "Don't", "I don't approve that"; not "don't forget the milk", said to someone else.
    opening = next((o for o in (*_DENY_OPENINGS, ("cancel",)) if words[:len(o)] == o), None)
    return opening is not None and set(words[len(opening):]) <= _FILLER | _APPROVE | {"do"}


def _targets(command: str) -> list[str]:
    """The paths a file gate names (``<write to A, B>``); empty for a shell command."""
    if not (command.startswith(_WRITE_TO) and command.endswith(">")):
        return []
    return command[len(_WRITE_TO):-1].split(", ")


def _names_request(named: set[str], command: str) -> bool:
    """True when the words left over name everything *command* touches and nothing else: one file of
    a two-file patch is not the patch."""
    everything = set(_words(command)) - _FILLER
    files = [set(_words(target.rsplit("/", 1)[-1])) - _FILLER for target in _targets(command)]
    if any(one <= other for one, other in permutations(files, 2)):
        return False  # two AGENTS.md: naming one also names the other
    return named <= everything and all(name and name <= named for name in files or [everything])


def spoken_answer(text: str, command: str, *, heard: bool, shown: bool = False) -> Optional[tuple[str, str]]:
    """``("approve", "")``, ``("deny", <what they said>)`` or None when *text* does not plainly answer
    the request to run *command*. ``heard``: that request was read out in the call to its end;
    ``shown``: it could not be, and only the chat has it."""
    words = _drop_lead_in(_words(text))
    if not words or text.rstrip().endswith("?"):
        return None
    if _refuses(words, heard or shown):
        # "No, put it in notes.md" carries its reason to the agent; a bare "no" has none.
        return "deny", " ".join(text.split()) if len(words) > 2 else ""
    said = set(words)
    if said & _HEDGES or (words[-1] in _DANGLING):
        return None
    if said & _APPROVE:
        named = said - _APPROVE - _FILLER
        return ("approve", "") if (_names_request(named, command) if named else heard or shown) else None
    if heard and _spoken_target(command) and (said & _YES or _starts(words, _GO)) \
            and _YES_PHRASE.fullmatch(" ".join(words)):
        return "approve", ""
    return None


def _spelled(text: str) -> Optional[str]:
    """*text* with its symbols as words, or None when the call would not hear all of it."""
    if not text.isascii() or re.search(r"\s\s|[^\S ]", text) or any(c not in _SPELLED for c in re.findall(r"[^\w\s]|_", text)):
        return None
    text = re.sub(r"(?<=[\W_]) | (?=[\W_])", " space ", text)  # "build /" is not "build/"
    words = " ".join(re.sub(r"[^\w\s]|_", lambda m: f" {_SPELLED[m.group()]} ", text).split())
    return words if words and prepare_spoken_text(words, max_chars=None) == words else None


def _spoken_target(command: str) -> Optional[str]:
    """What the request does, as the call hears it ("write to AGENTS dot md in the folder notes"), or
    None when it cannot be read out in full and only the chat has it."""
    targets = _targets(command)
    if not targets:
        if command.startswith("<") or "***" in command or "..." in command:
            return None  # only a tool's name, or partly masked: the rest is what matters
        spelled = _spelled(command.strip()) if len(command) <= _MAX_SPOKEN_COMMAND else None
        return spelled and f"run {spelled}"
    files = []
    for target in targets:
        *folders, name = target.split("/")
        folder = _spelled(folders[-1]) if folders and folders[-1] else ""
        spelled = _spelled(name)
        if spelled is None or folder is None or len(targets) > _MAX_SPOKEN_FILES:
            return None
        files.append(f"{spelled} in the folder {folder}" if folder else spelled)
    return f"write to {' and '.join(files)}"


def approval_line(command: str, reason: str) -> str:
    """The spoken request. A file is named with its folder (the chat has the whole path); a short
    command is read out, one that is long or hard to say is left to the chat, and both give the reason
    they were stopped."""
    reason = " ".join(reason.split())
    if len(reason) > _MAX_REASON:
        reason = reason[:_MAX_REASON].rsplit(" ", 1)[0]
    target, writes = _spoken_target(command), _targets(command)
    if target is None:
        target = f"{'write to files' if writes else 'run a command'} I can't read out in full; see the chat"
    wants = f"{target}." if writes else f"{target}. Reason: {reason.rstrip('.')}."
    return f"I need your approval to {wants} Say approve or deny."


def question_line(question: str, choices: Optional[list[str]]) -> str:
    """A clarify question as it is spoken, with its choices when it has any."""
    question = " ".join(question.split())
    return f"{question} Your options: {'; '.join(choices)}." if choices else question
