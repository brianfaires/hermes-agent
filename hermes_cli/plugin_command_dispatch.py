"""Compatibility-aware call boundary for plugin slash-command handlers."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from hermes_cli.plugins import get_plugin_commands, registered_plugin_command

_KEYWORD_KINDS = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
# Named explicitly, never through ``**kwargs``: issuing it captures the whole conversation.
SIDE_QUESTION_TOKEN = "side_question_token"


def plugin_command_args(name: str, command: str, fallback: str) -> str:
    """The arguments of plugin command *name* typed as *command*: for an ``argument_mode="text"``
    command everything after the one separator following the command word, byte for byte
    (whitespace, newlines, mentions, dashes); any other command gets *fallback*."""
    registered = registered_plugin_command(name)
    entry = get_plugin_commands().get(registered) if registered else None
    if not entry or entry.get("argument_mode") != "text":
        return fallback
    text = command.lstrip().removeprefix("/")
    head = text.split(maxsplit=1)[0] if text else ""
    typed = head.lower().split("@", 1)[0]
    return text[len(head) + 1:] if registered_plugin_command(typed) == registered else fallback


def invoke_plugin_command(handler: Callable, raw_args: str, *, session_agent: Any = None, **context: Any) -> Any:
    """Call *handler* once with *raw_args* plus the *context* keywords it declares.

    Every surface passes the same context (``source``, ``session_id``, ``session_key``,
    ``platform``); a handler opts in by naming any of them as keyword-capable parameters, or
    takes them all with ``**kwargs``. Legacy ``fn(raw_args)`` handlers and opaque signatures keep
    the one-argument call. Handler exceptions propagate; they are never retried as a legacy call.

    A handler that names ``side_question_token`` gets a lease on *session_agent* (the session's
    live agent, or None) for ``ctx.side_question`` / ``ctx.fork_session``
    (:func:`agent.side_question_lease.issue_command_token`), or None when there is nothing to lease.
    """
    try:
        parameters = list(inspect.signature(handler).parameters.values())
    except (TypeError, ValueError):
        return handler(raw_args)
    # The first positional parameter receives raw_args whatever its name (``def h(source, **kw)``
    # must not get ``source`` twice).
    if parameters and parameters[0].kind is not inspect.Parameter.KEYWORD_ONLY:
        if parameters[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD:
            context = {k: v for k, v in context.items() if k != parameters[0].name}
        parameters = parameters[1:]
    accepted = {p.name for p in parameters if p.kind in _KEYWORD_KINDS}
    if SIDE_QUESTION_TOKEN in accepted:
        from agent.side_question_lease import issue_command_token
        context[SIDE_QUESTION_TOKEN] = None if session_agent is None else issue_command_token(session_agent)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters):
        return handler(raw_args, **context)
    return handler(raw_args, **{k: v for k, v in context.items() if k in accepted})
