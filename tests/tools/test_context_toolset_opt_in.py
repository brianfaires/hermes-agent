"""Saved per-surface selection provides controller tools without general I/O."""
from pathlib import Path

import pytest


@pytest.mark.parametrize("platform", ["telegram", "discord", "cli", "cron"])
def test_saved_narrow_selection_is_opt_in_and_conversation_stable(platform, tmp_path, monkeypatch):
    from hermes_cli.config import load_config, save_config
    from hermes_cli.tools_config import _get_platform_tools
    from model_tools import get_tool_definitions
    from agent.delegation_context import delegated_child_context

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    narrow = {"read_named_context", "read_spillover"}
    operations = {"kanban_edit", "kanban_assign", "kanban_promote", "kanban_archive",
                  "kanban_notify_subscribe", "kanban_specify", "kanban_diagnostics"}

    def schemas(disabled=None):
        selected = sorted(_get_platform_tools(load_config(), platform,
                                              include_default_mcp_servers=False))
        return get_tool_definitions(selected, disabled_toolsets=disabled, quiet_mode=True,
                                    skip_tool_search_assembly=True)

    def names(rows):
        return {r["function"]["name"] for r in rows}

    assert "context_read" not in _get_platform_tools({}, platform, include_default_mcp_servers=False)
    save_config({"platform_toolsets": {platform: ["memory"]}})
    assert not (narrow | operations) & names(schemas())
    save_config({"platform_toolsets": {platform: ["kanban", "context_read"]}})
    current = schemas()
    assert narrow | operations <= names(current)
    assert not {"terminal", "read_file", "write_file", "execute_code"} & names(current)
    assert not (narrow | operations) & names(schemas(["kanban", "context_read"]))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    assert not operations & names(schemas())
    with delegated_child_context():
        assert not operations & names(schemas())
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    save_config({"platform_toolsets": {platform: ["memory"]}})
    assert not (narrow | operations) & names(schemas())
    assert narrow | operations <= names(current)
