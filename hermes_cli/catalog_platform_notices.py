"""What the gateway start says about a selected catalog platform that is not there (fork; ``catalog_platforms``)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable


def runnable_entries(home: Path, entries: list, report: Callable[[str], None]) -> list:
    """Use the install gate's OS/version verdicts, without its retry/update advice."""
    from hermes_cli.left_core_migration.homes import _plugins_listed
    from hermes_cli.plugin_identity import plugin_identity
    from hermes_cli.plugins_cmd import PluginOperationError
    from hermes_cli.plugins_cmd_catalog import _refuse_unsupported_catalog_platform, catalog_hermes_error
    runnable = []
    for entry in entries:
        try:
            _refuse_unsupported_catalog_platform(entry)
            reason = catalog_hermes_error(entry)
        except PluginOperationError as exc:
            reason = str(exc)
        if not reason:
            runnable.append(entry)
        elif _plugins_listed(home, plugin_identity(entry.name))[0]:
            report(f"⚠ This profile enabled '{entry.name}', but it is not installed and cannot run here: {reason}")
    return runnable


def missing_notice(home: Path, entry, *, default: bool, allowed: bool) -> str:
    """Describe explicit selection or default recovery without claiming absent credentials exist."""
    from hermes_cli.left_core_migration.homes import _plugins_listed
    from hermes_cli.memory_provider_migration import _install_command
    from hermes_cli.plugin_identity import plugin_identity
    env = ", ".join(entry.capabilities.requires_env)
    selected = _plugins_listed(home, plugin_identity(entry.name))[0]
    trigger = f"enabled '{entry.name}'" if selected else f"sets {env}"
    if default:
        why = ("it is not eligible for credential-based startup recovery" if allowed
               else "security.allow_lazy_installs is off, so Hermes did not fetch it")
    else:
        why = f"Hermes installs {entry.tier}-tier plugins only when you ask"
    label = f" for {entry.title}" if entry.title else ""
    return (f"⚠ This profile {trigger}, but the '{entry.name}' platform plugin{label} is not installed, so "
            f"the gateway does not serve it ({why}). Run `{_install_command(entry.name, home)}`.")
