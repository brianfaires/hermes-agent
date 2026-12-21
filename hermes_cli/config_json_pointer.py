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
_INDEX = re.compile(r"0|[1-9][0-9]*")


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
        if "\\" in segment:  # the dotted form's escape character: a key holding one stays dotted-only
            raise ValueError(f"Invalid JSON Pointer {pointer!r}: a backslash in a key is not supported.")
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
    ``allow_append``. Anything else (``-1``, ``01``, ``x``, past the end) raises ``ValueError``."""
    if not _INDEX.fullmatch(segment):
        raise ValueError(f"List index {segment!r} in {dotted_key!r} is not a non-negative integer.")
    index = int(segment)
    if index < len(items) or (allow_append and index == len(items)):
        return index
    raise ValueError(f"List index {index} in {dotted_key!r} is out of range (length {len(items)}).")


def resolve_list_append(key: str, value: Any, user_config: dict) -> tuple[str, Any]:
    """Turn a trailing ``-`` segment into a concrete write.

    The list at the parent path gets its next index (``fallback_providers.2``), so every later
    guard, the echo and the stored key name a real slot. An absent parent becomes a one-item list
    (``fallback_providers = [value]``) unless the schema gives it a non-list value. A mapping parent
    keeps ``-`` as a literal member name, as RFC 6901 does. Any other parent (a string, a number)
    cannot take an append: exits.

    ``set_config_value`` routed and lock-checked the key as typed (``x.-``), so the parent is
    checked again here: an environment-variable name, a managed key or an invalid key exits."""
    from hermes_cli import config as cfg

    parts = cfg._split_key_path(key)
    if len(parts) < 2 or parts[-1] != APPEND_SEGMENT:
        return key, value
    parent_key = key[: -(len(APPEND_SEGMENT) + 1)]
    parent = cfg._get_nested(user_config, parent_key)
    if isinstance(parent, dict):
        return key, value
    _check_append_parent(parent_key)
    if isinstance(parent, list):
        return f"{parent_key}.{len(parent)}", value
    if parent is not cfg._MISSING:
        _exit_invalid(f"Cannot append to '{parent_key}': it holds a {type(parent).__name__}, not a list.")
    default = cfg.cfg_get(cfg.DEFAULT_CONFIG, *cfg._split_key_path(parent_key))
    if default is not None and not isinstance(default, list):
        kind = "mapping" if isinstance(default, dict) else type(default).__name__
        _exit_invalid(f"Cannot append to '{parent_key}': it takes a {kind}, not a list.")
    return parent_key, [value]


def _check_append_parent(parent_key: str) -> None:
    from hermes_cli import config as cfg
    from hermes_cli.config_env_routing import is_env_setting_key
    from hermes_cli.config_store import invalid_config_key_reason

    if cfg._is_env_config_key(parent_key) or is_env_setting_key(parent_key):
        _exit_invalid(f"Cannot append to '{parent_key}': it is an environment variable, not a list.")
    if reason := invalid_config_key_reason(parent_key):
        _exit_invalid(reason)
    cfg._exit_if_key_managed(parent_key, "set")
