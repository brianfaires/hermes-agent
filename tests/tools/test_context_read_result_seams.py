"""Core seams the rook-controller plugin's context_read toolset relies on (fork K11).

A complete named document or a bounded spillover page stays inline whatever the thresholds, and a
host spillover names its result_id so ``read_spillover`` can page it.
"""
import pytest

import tools.results as trs
from tools.results import (
    PERSISTED_OUTPUT_TAG,
    BudgetConfig,
    enforce_turn_budget,
    maybe_persist_tool_result,
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(trs, "_spillover_pruned_homes", set())


@pytest.mark.parametrize("tool", ["read_named_context", "read_spillover"])
def test_context_reads_are_never_spilled(tool):
    content = "d" * 60_000
    assert maybe_persist_tool_result(content, tool, "tc_ctx", env=None, threshold=0) == content


def test_turn_budget_keeps_context_reads_inline_and_spills_others():
    big = "c" * 40_000
    messages = [
        {"role": "tool", "name": "read_named_context", "tool_call_id": "a", "content": big},
        {"role": "tool", "name": "terminal", "tool_call_id": "b", "content": "t" * 30_000},
    ]
    enforce_turn_budget(messages, env=None, config=BudgetConfig(turn_budget=50_000))
    assert messages[0]["content"] == big
    assert PERSISTED_OUTPUT_TAG in messages[1]["content"]


def test_host_spillover_names_its_result_id():
    result = maybe_persist_tool_result("x" * 60_000, "terminal", "tc_spill", env=None, threshold=30_000)
    assert PERSISTED_OUTPUT_TAG in result
    assert 'use result_id="tc_spill.txt"' in result


def test_inline_truncation_names_no_result_id(monkeypatch):
    monkeypatch.setattr(trs, "_write_to_spillover", lambda content, filename: None)
    result = maybe_persist_tool_result("x" * 60_000, "terminal", "tc_none", env=None, threshold=30_000)
    assert "result_id" not in result
