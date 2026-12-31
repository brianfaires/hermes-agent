"""What a tool approval sounds like in a call: the line that asks for it, and whether the next
utterance answers it or asks about it.

Speech is a looser channel than a tapped button, so :func:`spoken_answer` only grants what was plainly
granted: the word "approve" with nothing else in the sentence but filler or the request's own target
("I approve writing to agents.md"). A sentence that names another target, asks something, or hedges is
no answer. A bare "yes" (or "agreed", "sure") counts once the request was read out to its end, also when that
had to leave the command itself to the chat; a bare "approve" also when the call has no voice to ask with.
Before that, only an answer that names the request counts, since the rest may be meant for something else.
Refusing is easier than granting, on purpose: "no" counts as soon as the call heard the request begin.
"""

from __future__ import annotations

import re
from itertools import permutations
from typing import Optional

from speech.synthesis.text_normalize import prepare_spoken_text

# A command longer than this is not read out: the line gives its reason and points at the chat.
_MAX_SPOKEN_COMMAND = 80
_MAX_SPOKEN_FILES = 4
_MAX_REASON = 70
_WRITE_TO = "<write to "  # how the file gates display their request
# Why a request was stopped, for the gates whose text is made for the chat; the others say it in a few words.
_INSTRUCTION_FILES = re.compile(r"(?:Shell command: )?Write to protected agent-instruction file\(s\): (.+?)\. These files ")
_SHORT_REASONS = {
    "execute_code script execution": "running a Python script",
    "browser_exec script execution": "running a browser script",
    "locked skill edit": "editing a locked skill"}

_APPROVE = frozenset({"approve", "approved"})
_YES = frozenset({"yes", "yeah", "yep", "yup"})
# As good as a yes, but not filler: a command with one of these words is still named by it.
_AGREE = frozenset({"agree", "agreed", "sure", "absolutely", "definitely", "course", "accept", "accepted", "allow",
                    "confirm", "confirmed"})
_GO = (("go", "ahead"), ("go", "for", "it"), ("do", "it"))
# A grant without the word "approve": whole phrases only, so "yeah, it ..." is not one.
_YES_PHRASE = re.compile(
    r"(?:(?:yes|yeah|yep|yup|ok|okay|please|thanks|thank you|go ahead(?: and)?|go for it"
    r"|sure|absolutely|definitely|of course|agreed|accepted|confirmed"
    r"|(?:i )?(?:agree|accept|allow|confirm)(?: to)?(?: (?:it|that|this))?"
    r"|(?:do|run|write) (?:it|that|this|the command|the files?)(?: now)?)(?: |$))+")
# Speech drops paths and file names, so what is being approved is spelled out in words.
_SPELLED = {
    ".": "dot", "/": "slash", "-": "dash", "_": "underscore", "~": "tilde", ":": "colon", "=": "equals",
    "|": "pipe", ">": "greater than", "<": "less than", "&": "ampersand", "*": "star", "@": "at",
    "+": "plus", ",": "comma", ";": "semicolon", '"': "quote", "'": "quote", "$": "dollar",
    "(": "open bracket", ")": "close bracket"}
_NO = frozenset({"no", "nope", "nah"})
_DENY = frozenset({"deny", "denied", "reject", "rejected", "decline", "declined"})
_DENY_OPENINGS = (("do", "not"), ("dont",), ("i", "dont"), ("i", "do", "not"), ("disagree",), ("i", "disagree"),
                  ("refuse",), ("i", "refuse"), ("never", "mind"), ("nevermind",))
_NOT_A_REFUSAL = (("no", "problem"), ("no", "worries"))
# A sentence ending here was cut off by a pause ("Yeah, I ..."): the rest may take it back.
_DANGLING = frozenset({"i", "and", "the", "a", "to", "of", "for", "my", "so", "do", "in", "um", "uh", "well"})
_LEAD_IN = frozenset({"uh", "um", "so", "well", "ok", "okay", "alright", "sorry", "hey"})
# What opens a question even when the transcript has no question mark, and what does only with one.
_ASKS = frozenset({"what", "whats", "which", "who", "whos", "why", "how", "hows", "where", "wheres", "is", "are",
                   "does", "did"})
_ASKS_IF_MARKED = _ASKS | {"do", "should", "was", "were", "has", "have", "will", "would", "can", "could", "isnt", "doesnt"}
_BEFORE_ASKING = _LEAD_IN | _YES | _NO | {"and", "but", "then", "please", "just", "wait", "hold", "on", "oh", "hmm", "actually"}
_BEFORE_I_ANSWER = re.compile(r"before i \w+ (?:(?:it|that|this) )?")
# A clause that asks for work ("can you put it in notes.md", "... and push it"), not for an answer:
# whoever answers questions cannot do it.
_CLAUSES = re.compile(r",|\b(?:and|then|but|so)\b")
_ASKS_FOR_WORK = re.compile(
    r"(?:can|could|will|would) (?:you|we) (?!(?:please |just )?(?:tell (?:me|us)|explain|describe|recommend|suggest"
    r"|(?:say|read|repeat) (?:it|that|this))\b)|(?:how about|what about|what if|why not|why dont)\b|.*\binstead\b"
    r"|tell (?!me|us)|do (?:it|that|this)\b|(?:add|append|call|change|check|commit|create|delete|drop|edit|email|find|fix"
    r"|get|give|keep|leave|look|make|message|move|open|post|push|put|remind|remove|rename|replace|rerun|revert|run|save"
    r"|schedule|search|send|set|show|start|switch|take|text|try|update|use|write)\b")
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
    if words[0] in _DENY or words[:2] in {("i", "deny"), ("i", "reject"), ("i", "decline")}:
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


def spoken_answer(text: str, command: str, *, heard: bool, shown: bool = False,
                  begun: bool = False) -> Optional[tuple[str, str]]:
    """``("approve", "")``, ``("deny", <what they said>)`` or None when *text* does not plainly answer
    the request to run *command*. ``heard``: that request was read out in the call to its end;
    ``shown``: it could not be, and only the chat has it; ``begun``: the call heard part of it."""
    words = _drop_lead_in(_words(text))
    if not words or text.rstrip().endswith("?"):
        return None
    if _refuses(words, heard or shown or begun):
        # "No, put it in notes.md" carries its reason to the agent; a bare "no" has none.
        return "deny", " ".join(text.split()) if len(words) > 2 else ""
    said = set(words)
    if said & _HEDGES or (words[-1] in _DANGLING):
        return None
    if said & _APPROVE:
        named = said - _APPROVE - _FILLER
        return ("approve", "") if (_names_request(named, command) if named else heard or shown) else None
    if heard and (said & (_YES | _AGREE) or _starts(words, _GO)) and _YES_PHRASE.fullmatch(" ".join(words)):
        return "approve", ""
    return None


def is_question(text: str) -> bool:
    """True when *text* only asks for an answer, so it need not wait for the approval to be settled. Every
    sentence must: one that may ask for work is no question, or that work would be lost."""
    asked = False
    for sentence in re.split(r"(?<=[.?!])\s+", text.strip()):
        words = _question_words(_BEFORE_I_ANSWER.sub("", " ".join(_question_words(sentence)), count=1))
        if not words:  # "Hold on."
            continue
        asked = words[0] in _ASKS_IF_MARKED if sentence.endswith("?") else \
            words[0] in _ASKS and words[1:2] not in (["i"], ["you"], ["we"])  # "what I want is ..."
        if not asked or any(_ASKS_FOR_WORK.match(" ".join(_question_words(clause)))
                            for clause in _CLAUSES.split(sentence.casefold())):
            return False
    return asked


def _question_words(text: str) -> list[str]:
    words = list(_words(text))
    while words and words[0] in _BEFORE_ASKING:
        words.pop(0)
    return words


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


def _short_reason(reason: str) -> Optional[str]:
    """*reason* in a few words ("writing to an agents dot md file"), or None when only the chat can give it."""
    if match := _INSTRUCTION_FILES.match(reason):
        names = list(dict.fromkeys(_spelled(path.rsplit("/", 1)[-1]) for path in match[1].split(", ")))
        if len(names) > 1 or names[0] is None:
            return "writing to agent instruction files"
        return f"writing to {'an' if names[0][0].lower() in 'aeiou' else 'a'} {names[0]} file"
    # "[machine: x] recursive delete (long flag); SQL DROP": one of the findings, whole, without its asides.
    text = re.sub(r"\s*(?:\([^()]*\)|\[[^\[\]]*\])", "", " ".join(reason.split())).strip()
    if short := next((short for known, short in _SHORT_REASONS.items() if text.startswith(known)), None):
        return short
    findings = [finding.rstrip(".") for finding in text.split("; ")]
    said = next((f for f in findings if 0 < len(f) <= _MAX_REASON and prepare_spoken_text(f, max_chars=None) == f), None)
    return f"{said}, and more in the chat" if said and len(findings) > 1 else said


def approval_line(command: str, reason: str) -> str:
    """The spoken request. A file is named with its folder (the chat has the whole path); a short
    command is read out, one that is long or hard to say is left to the chat, and both give the reason
    they were stopped in a few words (the chat has all of it)."""
    target, writes = _spoken_target(command), _targets(command)
    if target is None:
        target = f"{'write to files' if writes else 'run a command'} I can't read out in full; see the chat"
    if writes:
        return f"I need your approval to {target}."
    short = _short_reason(reason)
    return f"I need your approval to {target}. {f'Reason: {short}' if short else 'The reason is in the chat'}."


def question_line(question: str, choices: Optional[list[str]]) -> str:
    """A clarify question as it is spoken, with its choices when it has any."""
    question = " ".join(question.split())
    return f"{question} Your options: {'; '.join(choices)}." if choices else question
