"""JSON Pointer keys and list appends for ``hermes config set/get/unset``.

A key that starts with ``/`` is an RFC 6901 JSON Pointer (``/model/aliases/fast``,
``/fallback_providers/0``). It is translated to the dotted key the config commands already take,
so a pointer write goes through the same guards, locking and atomic write as a dotted one.
``-`` as the last segment of a ``set`` key appends to the list it names (``/fallback_providers/-``
or ``fallback_providers.-``), creating the list when the key is absent.

Imported by ``hermes_cli.config`` at module load: import ``config`` lazily here, never at the top.
"""

from __future__ import annotations

import re
from typing import Any

APPEND_SEGMENT = "-"
_BAD_ESCAPE = re.compile(r"~(?![01])")


def _exit_invalid(message: str) -> None:
    from hermes_cli.config import _exit_invalid as exit_invalid
    exit_invalid(f"✗ {message}")


def json_pointer_to_config_key(pointer: str) -> str:
    """``/a/b~1c/d.e`` -> ``a.b/c.d\\.e``: decode ``~1``/``~0`` per segment, escape literal dots.

    Raises ``ValueError`` for an invalid ``~`` escape or an empty segment (the root, a doubled or
    trailing ``/``): config keys are never empty, and the root is not a settable value."""
    out = []
    for segment in pointer[1:].split("/"):
        if _BAD_ESCAPE.search(segment):
            raise ValueError(f"Invalid JSON Pointer {pointer!r}: '~' must be followed by 0 or 1.")
        segment = segment.replace("~1", "/").replace("~0", "~")
        if not segment:
            raise ValueError(
                f"Invalid JSON Pointer {pointer!r}: empty path segment (the root, or a doubled or "
                "trailing '/').")
        out.append(segment.replace(".", "\\."))
    return ".".join(out)


def cli_key(args: Any) -> Any:
    """The ``key`` argument of a ``config get/set/unset`` command, a JSON Pointer translated to its
    dotted form. A missing key is returned as is (the caller prints usage); an invalid pointer
    exits with a clean error."""
    key = getattr(args, "key", None)
    if not (isinstance(key, str) and key.startswith("/")):
        return key
    try:
        return json_pointer_to_config_key(key)
    except ValueError as exc:
        _exit_invalid(str(exc))


def list_index(items: list, segment: str, dotted_key: str, *, allow_append: bool) -> int:
    """The list index ``segment`` names: an existing index, or ``len(items)`` (append) when
    ``allow_append``. Anything else (``-1``, ``x``, past the end) raises ``ValueError``."""
    if not segment.isdigit():
        raise ValueError(f"List index {segment!r} in {dotted_key!r} is not a non-negative integer.")
    index = int(segment)
    if index < len(items) or (allow_append and index == len(items)):
        return index
    raise ValueError(f"List index {index} in {dotted_key!r} is out of range (length {len(items)}).")


def resolve_list_append(key: str, value: Any, user_config: dict) -> tuple[str, Any]:
    """Turn a trailing ``-`` segment into a concrete write.

    The list at the parent path gets its next index (``fallback_providers.2``), so every later
    guard, the echo and the stored key name a real slot. An absent parent becomes a one-item list
    (``fallback_providers = [value]``). A mapping parent keeps ``-`` as a literal member name, as
    RFC 6901 does. Any other parent (a string, a number) cannot take an append: exits."""
    from hermes_cli.config import _MISSING, _get_nested, _split_key_path

    parts = _split_key_path(key)
    if len(parts) < 2 or parts[-1] != APPEND_SEGMENT:
        return key, value
    parent_key = key[: -(len(APPEND_SEGMENT) + 1)]
    parent = _get_nested(user_config, parent_key)
    if isinstance(parent, list):
        return f"{parent_key}.{len(parent)}", value
    if parent is _MISSING:
        return parent_key, [value]
    if not isinstance(parent, dict):
        _exit_invalid(f"Cannot append to '{parent_key}': it holds a {type(parent).__name__}, not a list.")
    return key, value
