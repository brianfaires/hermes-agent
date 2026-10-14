"""Real executor/dispatcher regression for capability-scoped deferred calls."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from run_agent import AIAgent
from tools.registry import registry
from tools import tool_search


@pytest.mark.parametrize("mode", ["quiet", "verbose", "concurrent"])
@pytest.mark.parametrize("call_kind", ["allowed", "forged_direct", "disabled_bridge", "outside_scope"])
def test_deferred_capability_dispatch(mode, call_kind, monkeypatch):
    name = "broker_dispatch_probe"
    toolset = "broker_dispatch_probe_set"
    seen = []
    registry.register(name=name, toolset=toolset, schema={
        "name": name, "description": "Synthetic broker capability",
        "parameters": {"type": "object", "properties": {}}
    }, handler=lambda args, **kw: seen.append(args) or json.dumps({"ok": True}))
    monkeypatch.setattr(tool_search, "load_config", lambda: tool_search.ToolSearchConfig.from_raw({"enabled": "on"}))
    bridge_names = ["tool_search", "tool_describe", "tool_call"]
    names = bridge_names if call_kind != "disabled_bridge" else ["tool_search", "tool_describe"]
    defs = [{"type": "function", "function": {"name": n, "description": n,
            "parameters": {"type": "object", "properties": {}}}} for n in names]
    try:
        with (patch("run_agent.get_tool_definitions", return_value=defs),
              patch("run_agent.check_toolset_requirements", return_value={}),
              patch("hermes_cli.config.load_config", return_value={}),
              patch("hermes_cli.config.load_config_readonly", return_value={}),
              patch("run_agent.OpenAI")):
            agent = AIAgent(api_key="fake-test-key", base_url="https://example.invalid/v1",
                            quiet_mode=mode != "verbose", skip_context_files=True, skip_memory=True,
                            enabled_toolsets=[toolset] if call_kind != "outside_scope" else ["file"])
        agent.save_trajectories = False
        tool_name = name if call_kind == "forged_direct" else "tool_call"
        args = {} if call_kind == "forged_direct" else {"name": name, "arguments": {}}
        tc = SimpleNamespace(id="synthetic-broker-call", type="function",
                             function=SimpleNamespace(name=tool_name, arguments=json.dumps(args)))
        msg = SimpleNamespace(content="", tool_calls=[tc])
        messages = []
        if mode == "concurrent":
            agent._execute_tool_calls_concurrent(msg, messages, "synthetic-task")
        else:
            agent._execute_tool_calls_sequential(msg, messages, "synthetic-task")
        if call_kind == "allowed":
            assert seen == [{}], messages
            assert json.loads(messages[-1]["content"]) == {"ok": True}
        else:
            assert seen == [], messages
            assert "not available" in messages[-1]["content"]
    finally:
        registry.deregister(name)
