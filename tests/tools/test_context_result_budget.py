"""Narrow context results remain complete through the production budget pipeline."""
import json
from pathlib import Path

import pytest

from agent.tool_dispatch_helpers import make_tool_result_message
from hermes_cli.config import save_config
from tools.budget_config import BudgetConfig
from tools.registry import discover_builtin_tools, registry
from tools.tool_result_storage import (
    enforce_turn_budget, extract_persisted_path, get_spillover_dir, maybe_persist_tool_result,
)

pytestmark = pytest.mark.platforms("posix")


@pytest.mark.parametrize("tool", ["read_named_context", "read_spillover"])
@pytest.mark.parametrize("policy", ["registered", "override", "explicit"])
def test_context_results_survive_both_budget_stages(tmp_path, monkeypatch, tool, policy):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    discover_builtin_tools()
    if tool == "read_named_context":
        document = tmp_path / "guide.md"
        document.write_text("n" * 65536)
        save_config({"context_read": {"documents": {"guide": str(document)}}})
        requests = [{"name": "guide"}]
        expected = "n" * 65536
    else:
        root = get_spillover_dir()
        root.mkdir(parents=True)
        (root / "archive.txt").write_text("r" * 24000)
        requests = [{"result_id": "archive.txt", "offset_bytes": offset, "max_bytes": 8000}
                    for offset in (0, 8000, 16000)]
        expected = "r" * 8000
    config = BudgetConfig(turn_budget=16000,
                          tool_overrides={} if policy == "registered" else {tool: 1})
    thresholds = {"threshold": 0} if policy == "explicit" else {}
    messages, originals = [], []
    for index, args in enumerate(requests):
        result = registry.dispatch(tool, args)
        assert json.loads(result).get("content") == expected, result
        call_id = f"context-{index}"
        persisted = maybe_persist_tool_result(result, tool, call_id, config=config, **thresholds)
        assert persisted == result
        messages.append(make_tool_result_message(tool, persisted, call_id))
        originals.append(result)
    # Payload text cannot grant an ordinary result the trusted tool-name exemption.
    ordinary = json.dumps({"tool_name": "read_named_context", "content": "x" * 20000})
    ordinary = maybe_persist_tool_result(ordinary, "fixture", "ordinary", config=config)
    messages.append(make_tool_result_message("fixture", ordinary, "ordinary"))
    delivered = enforce_turn_budget(messages, config=config)
    assert [msg["content"] for msg in delivered[:-1]] == originals
    archive = extract_persisted_path(delivered[-1]["content"])
    assert archive is not None
    assert Path(archive).read_text() == ordinary
