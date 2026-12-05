"""Persist fleet speed defaults without changing any session's explicit overrides.

The native YAML writer is mandatory. Its preview must match a scalar-span edit exactly;
layouts it would normalize are refused before applying any target.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from io import StringIO
from pathlib import Path

from ruamel.yaml.nodes import MappingNode, ScalarNode
from ruamel.yaml.error import YAMLError

from agent.fast_mode import parse_exact_service_tier
from agent.transports.codex_app_server import CodexAppServerClient
from hermes_cli.active_sessions import _FileLock
from hermes_cli.codex_runtime_switch import get_configured_codex_binary
from hermes_cli.config_backend import ConfigBackendUnavailable, get_config_backend, read_config_doc, write_config_key
from hermes_cli.profiles import _iter_named_profile_dirs, get_profile_dir
from hermes_constants import get_real_home, named_profile_is_live
from hermes_platform.resolver import locate_command
from hermes_yaml import roundtrip_yaml
from utils import atomic_json_write


class FastAllError(ValueError):
    """A safe, command-authored explanation; native exception bodies stay private."""


def _error_description(exc: BaseException) -> str:
    if isinstance(exc, FastAllError):
        return str(exc)
    return f"native/config operation failed ({type(exc).__name__}); private details withheld"


class Action(Enum):
    TOGGLE = ""
    ON = "on"
    OFF = "off"
    STATUS = "status"


@dataclass(frozen=True)
class Profile:
    name: str
    path: Path
    original: bytes
    config: dict
    tier: str | None

    @property
    def fast(self) -> bool | None:
        tier = parse_exact_service_tier(self.tier)
        return {"priority": True, "": False}.get(tier)


@dataclass(frozen=True)
class Codex:
    path: Path
    version: str
    tier: str | None
    feature: bool | None

    @property
    def fast(self) -> bool | None:
        if self.tier == "fast" and self.feature is True:
            return True
        if self.tier is None and not self.feature:
            return False
        return None

    def describe(self) -> str:
        return f"service_tier={self.tier!r}, features.fast_mode={self.feature!r}"


def _profiles() -> list[Profile]:
    root = get_profile_dir("default")
    # The general listing tolerates an inaccessible roster for profile-local commands.
    # An all-profile operation must not silently accept that restricted subset.
    roster = root / "profiles"
    if roster.exists():
        tuple(roster.iterdir())
    homes = [("default", root), *((p.name, p) for p in _iter_named_profile_dirs())]
    backend = get_config_backend()
    if not backend.supports_file_tooling():
        raise FastAllError("/fast-all requires the native file config backend")
    return [_read_profile(name, home / "config.yaml") for name, home in homes]


def _read_profile(name: str, path: Path) -> Profile:
    original = path.read_bytes()  # config-reader: ok — native file-tooling gate in _profiles; format proof only
    config = read_config_doc(path)
    if not isinstance(config, dict) or not isinstance(config.get("agent", {}), dict):
        raise FastAllError(f"{name}: config and agent must be mappings")
    tier = config.get("agent", {}).get("service_tier")
    if tier is not None and not isinstance(tier, str):
        raise FastAllError(f"{name}: agent.service_tier must be a string or null")
    parse_exact_service_tier(tier)
    if get_config_backend().locked(path.parent, "agent.service_tier"):
        raise FastAllError(f"{name}: agent.service_tier is locked")
    return Profile(name, path, original, config, tier)


def _last_fast(path: Path) -> bool:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    if not isinstance(raw, dict) or type(raw.get("last_fast")) is not bool:
        raise FastAllError(f"{path.name}: corrupt last_fast record")
    return raw["last_fast"]


def _scalar(root, *keys):
    node = root
    for key in keys:
        if not isinstance(node, MappingNode):
            raise FastAllError("unsupported formatting: expected a mapping")
        node = next((value for field, value in node.value if field.value == key), None)
    if not isinstance(node, ScalarNode) or node.style not in (None, "'", '"') or node.anchor:
        raise FastAllError("unsupported formatting: requires an existing unanchored service_tier scalar")
    return node


def _preview(profile: Profile, tier: str) -> bytes:
    if profile.tier == tier:
        return profile.original
    text = profile.original.decode("utf-8")
    scalar = _scalar(roundtrip_yaml().compose(text), "agent", "service_tier")
    quote = scalar.style or ""
    exact = text[:scalar.start_mark.index] + quote + tier + quote + text[scalar.end_mark.index:]
    serializer = roundtrip_yaml()
    document = serializer.load(text)
    document["agent"]["service_tier"] = tier
    emitted = StringIO()
    serializer.dump(document, emitted)
    if emitted.getvalue() != exact:
        raise FastAllError(f"{profile.name}: unsupported formatting; native writer would change bytes outside agent.service_tier")
    return exact.encode("utf-8")


def _read_codex(client, path: Path) -> Codex:
    path.stat()  # a disappearing file must not become a new config
    response = client.request("config/read", {"includeLayers": True})
    if not isinstance(response, dict):
        raise FastAllError("Codex: invalid config/read response")
    layers = response.get("layers")
    if not isinstance(layers, list) or any(not isinstance(layer, dict) or not isinstance(layer.get("name"), dict)
                                         for layer in layers):
        raise FastAllError("Codex: config/read did not supply versioned layers")
    matches = [layer for layer in layers if layer.get("name", {}).get("type") == "user"
               and layer["name"].get("file") == str(path) and not layer["name"].get("profile")]
    if len(matches) != 1 or matches[0].get("disabledReason"):
        raise FastAllError("Codex: config/read did not supply the exact enabled user file")
    layer = matches[0]
    config, version = layer.get("config"), layer.get("version")
    if not isinstance(config, dict) or not isinstance(version, str) or not version:
        raise FastAllError("Codex: invalid native config/version")
    tier, features = config.get("service_tier"), config.get("features", {})
    if tier is not None and not isinstance(tier, str):
        raise FastAllError("Codex: service_tier must be a string or null")
    if not isinstance(features, dict) or ("fast_mode" in features and type(features["fast_mode"]) is not bool):
        raise FastAllError("Codex: features.fast_mode must be boolean")
    return Codex(path, version, tier, features.get("fast_mode"))


def _desired(action: Action, profiles: list[Profile], codex: Codex, last: bool) -> bool:
    if action in (Action.ON, Action.OFF):
        return action is Action.ON
    states = [p.fast for p in profiles] + [codex.fast]
    if all(state is True for state in states):
        return False
    if all(state is False for state in states):
        return True
    return not last


def _apply(profiles: list[Profile], codex: Codex, client, fast: bool, record: Path) -> str:
    tier = "fast" if fast else "normal"
    for profile in profiles:
        _preview(profile, tier)  # all layouts before ANY config write; never a write payload
    lines = {p.name: f"{p.name}: {p.tier!r} -> {tier!r} (not attempted)" for p in profiles}
    lines["Codex"] = f"Codex: {codex.describe()} -> not attempted"
    target = "preflight"
    try:
        for profile in profiles:
            target = profile.name
            lines[target] = f"{target}: {profile.tier!r} -> {tier!r} (unverified)"
            if profile.name != "default" and not named_profile_is_live(profile.path.parent):
                raise FastAllError("profile was removed")
            # Revalidate current formatting, but pass only the key/value to the native
            # writer. It re-reads the file itself, preserving unrelated edits visible
            # at that read. A hand-edit AFTER that read can still be lost at replace.
            latest = _read_profile(profile.name, profile.path)
            _preview(latest, tier)
            if latest.tier != tier:
                write_config_key(profile.path, "agent.service_tier", tier)
            if _read_profile(profile.name, profile.path).tier != tier:
                raise FastAllError("native writer readback did not confirm requested tier")
            lines[target] = f"{target}: {profile.tier!r} -> {tier!r} (verified)"
        target = "Codex"
        lines[target] = f"Codex: {codex.describe()} -> unverified"
        current_codex = _read_codex(client, codex.path)
        client.request("config/batchWrite", {
            "filePath": str(codex.path), "expectedVersion": current_codex.version,
            "edits": [
                {"keyPath": "service_tier", "value": "fast" if fast else None, "mergeStrategy": "replace"},
                {"keyPath": "features.fast_mode", "value": fast, "mergeStrategy": "replace"},
            ],
        })
        after = _read_codex(client, codex.path)
        if after.tier != ("fast" if fast else None) or after.feature is not fast:
            raise FastAllError("native config readback did not confirm both requested settings")
        lines[target] = f"Codex: {codex.describe()} -> {after.describe()} (verified)"
        target = "final readback"
        if any(_read_profile(p.name, p.path).tier != tier for p in profiles):
            raise FastAllError("profile tier changed during apply")
        final_codex = _read_codex(client, codex.path)
        if final_codex.tier != ("fast" if fast else None) or final_codex.feature is not fast:
            raise FastAllError("Codex settings changed during apply")
        target = record.name
        atomic_json_write(record, {"last_fast": fast})
        if _last_fast(record) is not fast:
            raise FastAllError("last-set record readback failed")
    except (OSError, RuntimeError, ValueError, YAMLError, ConfigBackendUnavailable) as exc:
        record_state = "last-set record state unverified" if target == record.name else "last-set record not advanced"
        return "\n".join([*lines.values(), f"FAILED at {target}: {_error_description(exc)}. Apply may be partial; "
                          f"{record_state}; no rollback. Failed target state is unverified."])
    return "\n".join([f"/fast-all complete: {'on' if fast else 'off'}", *lines.values()])


def dispatch_fast_all(arguments: str) -> str:
    """One command boundary for CLI and gateway; report failures without session side effects."""
    try:
        action = Action(arguments.strip().lower())
    except ValueError:
        return "Usage: /fast-all [on|off|status]"
    result = None
    try:
        root = get_profile_dir("default")
        root.stat()
        record = root / "fast-all.json"
        with _FileLock(root / "fast-all.lock", timeout=10):
            last = _last_fast(record)
            profiles = _profiles()
            codex_home = Path(os.environ.get("CODEX_HOME", "").strip() or Path(get_real_home()) / ".codex").expanduser().resolve()
            path = codex_home / "config.toml"
            path.stat()
            command = locate_command(get_configured_codex_binary(profiles[0].config)).command
            if not command:
                raise FastAllError("Codex executable unavailable")
            with CodexAppServerClient(codex_bin=command[0], codex_home=str(codex_home)) as client:
                client.initialize(client_name="hermes-fast-all")
                codex = _read_codex(client, path)
                if action is Action.STATUS:
                    return "\n".join([*(f"{p.name}: {p.tier!r}" for p in profiles),
                                      f"Codex: {codex.describe()}", f"last_fast: {last}"])
                fast = _desired(action, profiles, codex, last)
                result = _apply(profiles, codex, client, fast, record)
        if result.startswith("/fast-all complete:"):
            return f"fast-mode: {'on' if fast else 'off'}\n(for all profiles and codex)"
        return result + ("\nPersisted defaults only: following sessions use them next turn; existing explicit/frozen "
                         "session overrides (including this CLI) remain. Standalone Codex: new thread.")
    except (OSError, RuntimeError, ValueError, YAMLError, ConfigBackendUnavailable) as exc:
        if result is not None:
            return f"{result}\nTransport/lock cleanup failed: {_error_description(exc)}"
        return f"/fast-all preflight failed: {_error_description(exc)}. No config changed; last-set record not advanced."
