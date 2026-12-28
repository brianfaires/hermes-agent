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

# A command longer than this is not read out: the line gives its reason and points at the chat.
_MAX_SPOKEN_COMMAND = 80
_MAX_REASON = 160
_WRITE_TO = "<write to "  # how the file gates display their request

_APPROVE = frozenset({"approve", "approved"})
_YES = frozenset({"yes", "yeah", "yep", "yup"})
_GO = (("go", "ahead"), ("do", "it"))
_NO = frozenset({"no", "nope"})
_DENY = frozenset({"deny", "denied", "reject", "rejected"})
_DENY_OPENINGS = (("do", "not"), ("dont",), ("i", "dont"), ("i", "do", "not"))
_NOT_A_REFUSAL = (("no", "problem"), ("no", "worries"))
# A sentence ending here was cut off by a pause ("Yeah, I ..."): the rest may take it back.
_DANGLING = frozenset({"i", "and", "the", "a", "to", "of", "for", "my", "so", "do", "um", "uh", "well"})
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
    "md", "dot"})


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
    if heard and _read_in_full(command) and (said & _YES or _starts(words, _GO)) and said <= _FILLER | {"do"}:
        return "approve", ""
    return None


def _read_in_full(command: str) -> bool:
    return bool(_targets(command)) or len(" ".join(command.split())) <= _MAX_SPOKEN_COMMAND


def approval_line(command: str, reason: str) -> str:
    """The spoken request. A file is named with its folder (the chat has the whole path); a short
    command is read out, a long one is left to the chat, and both give the reason they were stopped."""
    command, reason = " ".join(command.split()), " ".join(reason.split())
    if len(reason) > _MAX_REASON:
        reason = reason[:_MAX_REASON].rsplit(" ", 1)[0]
    if targets := _targets(command):
        wants = f"write to {' and '.join('/'.join(target.split('/')[-2:]) for target in targets)}."
    elif _read_in_full(command):
        wants = f"run {command}. Reason: {reason.rstrip('.')}."
    else:
        wants = f"run a long command; it's in the chat. Reason: {reason.rstrip('.')}."
    return f"I need your approval to {wants} Say approve or deny."


def question_line(question: str, choices: Optional[list[str]]) -> str:
    """A clarify question as it is spoken, with its choices when it has any."""
    question = " ".join(question.split())
    return f"{question} Your options: {'; '.join(choices)}." if choices else question
