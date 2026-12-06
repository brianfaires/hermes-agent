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
from hermes_cli.config import atomic_config_write
from hermes_cli.config_backend import ConfigBackendUnavailable, get_config_backend, read_config_doc
from hermes_cli.profiles import _iter_named_profile_dirs, get_profile_dir
from hermes_constants import get_real_home, named_profile_is_live
from hermes_platform.resolver import locate_command
from hermes_yaml import roundtrip_yaml
from utils import atomic_json_write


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
        raise ValueError("/fast-all requires the native file config backend")
    result = []
    for name, home in homes:
        path = home / "config.yaml"
        original = path.read_bytes()  # config-reader: ok — file-tooling gate above; bytes only for exact-format proof
        config = read_config_doc(path)
        if not isinstance(config, dict) or not isinstance(config.get("agent", {}), dict):
            raise ValueError(f"{name}: config and agent must be mappings")
        tier = config.get("agent", {}).get("service_tier")
        if tier is not None and not isinstance(tier, str):
            raise ValueError(f"{name}: agent.service_tier must be a string or null")
        parse_exact_service_tier(tier)
        if locked := backend.locked(home, "agent.service_tier"):
            raise ValueError(f"{name}: agent.service_tier locked by {locked}")
        result.append(Profile(name, path, original, config, tier))
    return result


def _last_fast(path: Path) -> bool:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    if not isinstance(raw, dict) or type(raw.get("last_fast")) is not bool:
        raise ValueError(f"{path.name}: corrupt last_fast record")
    return raw["last_fast"]


def _scalar(root, *keys):
    node = root
    for key in keys:
        if not isinstance(node, MappingNode):
            raise ValueError("unsupported formatting: expected a mapping")
        node = next((value for field, value in node.value if field.value == key), None)
    if not isinstance(node, ScalarNode) or node.style not in (None, "'", '"') or node.anchor:
        raise ValueError("unsupported formatting: requires an existing unanchored service_tier scalar")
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
        raise ValueError(f"{profile.name}: unsupported formatting; native writer would change bytes outside agent.service_tier")
    return exact.encode("utf-8")


def _read_codex(client, path: Path) -> Codex:
    path.stat()  # a disappearing file must not become a new config
    response = client.request("config/read", {"includeLayers": True})
    if not isinstance(response, dict):
        raise ValueError("Codex: invalid config/read response")
    layers = response.get("layers")
    if not isinstance(layers, list) or any(not isinstance(layer, dict) or not isinstance(layer.get("name"), dict)
                                         for layer in layers):
        raise ValueError("Codex: config/read did not supply versioned layers")
    matches = [layer for layer in layers if layer.get("name", {}).get("type") == "user"
               and layer["name"].get("file") == str(path) and not layer["name"].get("profile")]
    if len(matches) != 1 or matches[0].get("disabledReason"):
        raise ValueError("Codex: config/read did not supply the exact enabled user file")
    layer = matches[0]
    config, version = layer.get("config"), layer.get("version")
    if not isinstance(config, dict) or not isinstance(version, str) or not version:
        raise ValueError("Codex: invalid native config/version")
    tier, features = config.get("service_tier"), config.get("features", {})
    if tier is not None and not isinstance(tier, str):
        raise ValueError("Codex: service_tier must be a string or null")
    if not isinstance(features, dict) or ("fast_mode" in features and type(features["fast_mode"]) is not bool):
        raise ValueError("Codex: features.fast_mode must be boolean")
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
    candidates = [_preview(p, tier) for p in profiles]  # all layouts before ANY config write
    lines = {p.name: f"{p.name}: {p.tier!r} -> not attempted" for p in profiles}
    lines["Codex"] = f"Codex: {codex.describe()} -> not attempted"
    target = "preflight"
    try:
        for profile, candidate in zip(profiles, candidates):
            target = profile.name
            lines[target] = f"{target}: {profile.tier!r} -> unverified"
            if profile.name != "default" and not named_profile_is_live(profile.path.parent):
                raise ValueError("profile was removed")
            if profile.path.read_bytes() != profile.original:
                raise ValueError("config changed concurrently; retry")
            if candidate != profile.original:
                profile.config["agent"]["service_tier"] = tier
                atomic_config_write(profile.path, profile.config)
            if profile.path.read_bytes() != candidate:
                raise ValueError("native writer readback differs from the approved scalar edit")
            lines[target] = f"{target}: {profile.tier!r} -> {tier!r} (verified)"
        target = "Codex"
        lines[target] = f"Codex: {codex.describe()} -> unverified"
        codex.path.stat()
        client.request("config/batchWrite", {
            "filePath": str(codex.path), "expectedVersion": codex.version,
            "edits": [
                {"keyPath": "service_tier", "value": "fast" if fast else None, "mergeStrategy": "replace"},
                {"keyPath": "features.fast_mode", "value": fast, "mergeStrategy": "replace"},
            ],
        })
        after = _read_codex(client, codex.path)
        if after.tier != ("fast" if fast else None) or after.feature is not fast:
            raise ValueError("native config readback did not confirm both requested settings")
        lines[target] = f"Codex: {codex.describe()} -> {after.describe()} (verified)"
        target = "final readback"
        if any(p.path.read_bytes() != candidate for p, candidate in zip(profiles, candidates)):
            raise ValueError("profile config changed during apply")
        target = record.name
        atomic_json_write(record, {"last_fast": fast})
    except (OSError, RuntimeError, ValueError, YAMLError, ConfigBackendUnavailable) as exc:
        return "\n".join([*lines.values(), f"FAILED at {target}: {exc}. Apply may be partial; "
                          "last-set record not advanced; no rollback. Failed target state is unverified."])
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
                raise ValueError("Codex executable unavailable")
            with CodexAppServerClient(codex_bin=command[0], codex_home=str(codex_home)) as client:
                client.initialize(client_name="hermes-fast-all")
                codex = _read_codex(client, path)
                if action is Action.STATUS:
                    return "\n".join([*(f"{p.name}: {p.tier!r}" for p in profiles),
                                      f"Codex: {codex.describe()}", f"last_fast: {last}"])
                result = _apply(profiles, codex, client, _desired(action, profiles, codex, last), record)
        return result + ("\nPersisted defaults only: following sessions use them next turn; existing explicit/frozen "
                         "session overrides (including this CLI) remain. Standalone Codex: new thread.")
    except (OSError, RuntimeError, ValueError, YAMLError, ConfigBackendUnavailable) as exc:
        if result is not None:
            return f"{result}\nTransport/lock cleanup failed: {exc}"
        return f"/fast-all preflight failed: {exc}. No config changed; last-set record not advanced."
