"""``platform_agent_overrides``: the agent.* keys cron fires and Kanban workers run with.

Contract of ``agent.session_type_overrides.apply_session_type_overrides``: the session type's row
(shipped defaults, the user's valid keys layered over them per key) replaces the matching
``agent.*`` keys of a copy of the config; any other session type, a non-allowlisted key and an
unparseable value are ignored."""
import copy

import pytest

from agent.session_type_overrides import apply_session_type_overrides, override_problems, session_type_compaction_point
from hermes_cli.config_defaults import DEFAULT_CONFIG

BASE = {"agent": {"service_tier": "fast", "reasoning_effort": "high", "max_turns": 40},
        "model": {"default": "gpt-5.5"}}


def _agent(config, session_type, **kwargs):
    return apply_session_type_overrides(config, session_type, **kwargs)["agent"]


def test_shipped_defaults_keep_cron_and_kanban_at_normal_speed_when_the_block_is_absent():
    for session_type in ("cron", "kanban"):
        assert _agent(BASE, session_type) == {"service_tier": "normal", "reasoning_effort": "high", "max_turns": 40}


def test_each_type_takes_its_own_row():
    config = {**BASE, "platform_agent_overrides": {
        "kanban": {"service_tier": "fast", "reasoning_effort": "medium"},
        "cron": {"reasoning_effort": "low"}}}
    assert _agent(config, "kanban") == {"service_tier": "fast", "reasoning_effort": "medium", "max_turns": 40}
    assert _agent(config, "cron") == {"service_tier": "normal", "reasoning_effort": "low", "max_turns": 40}


def test_a_user_row_layers_over_the_shipped_row_per_key():
    config = {**BASE, "platform_agent_overrides": {"kanban": {"reasoning_effort": "low"}}}
    assert _agent(config, "kanban")["service_tier"] == "normal"
    assert _agent(config, "kanban")["reasoning_effort"] == "low"


def test_the_input_config_is_never_mutated():
    config = {**copy.deepcopy(BASE), "platform_agent_overrides": {"kanban": {"reasoning_effort": "low"}}}
    before = copy.deepcopy(config)
    result = apply_session_type_overrides(config, "kanban")
    assert config == before
    result["agent"]["max_turns"] = 1
    assert config == before


@pytest.mark.parametrize("session_type", ["telegram", "cli", "discord", "desktop", "local", "", None])
def test_any_other_session_type_resolves_the_base_agent_section(session_type):
    config = {**BASE, "platform_agent_overrides": {"telegram": {"service_tier": "normal"},
                                                    "cli": {"reasoning_effort": "low"}}}
    assert _agent(config, session_type) == BASE["agent"]


def test_non_allowlisted_keys_are_ignored():
    config = {**BASE, "platform_agent_overrides": {"kanban": {"max_turns": 5, "model": "cheap"}}}
    assert _agent(config, "kanban") == {"service_tier": "normal", "reasoning_effort": "high", "max_turns": 40}
    assert apply_session_type_overrides(config, "kanban")["model"] == BASE["model"]


def test_an_invalid_value_falls_back():
    config = {**BASE, "platform_agent_overrides": {"kanban": {"service_tier": "warp", "reasoning_effort": "hgih"}}}
    # service_tier: the bad key is ignored, so the shipped row's normal stands; reasoning: agent.<key>.
    assert _agent(config, "kanban") == {"service_tier": "normal", "reasoning_effort": "high", "max_turns": 40}


@pytest.mark.parametrize("block", [None, [], "fast", {"kanban": "fast"}, {"kanban": None}])
def test_a_malformed_block_or_row_keeps_the_shipped_defaults(block):
    assert _agent({**BASE, "platform_agent_overrides": block}, "kanban")["service_tier"] == "normal"


def test_a_user_can_opt_a_type_back_into_fast():
    config = {"agent": {"service_tier": "fast"}, "platform_agent_overrides": {"cron": {"service_tier": "fast"}}}
    assert _agent(config, "cron")["service_tier"] == "fast"


def test_keep_leaves_a_session_pick_in_place():
    config = {**BASE, "platform_agent_overrides": {"kanban": {"reasoning_effort": "low"}}}
    assert _agent(config, "kanban", keep={"reasoning_effort"})["reasoning_effort"] == "high"
    assert _agent(config, "kanban", keep={"service_tier"})["service_tier"] == "fast"


def test_a_config_without_an_agent_section_gets_one():
    assert apply_session_type_overrides({}, "cron") == {"agent": {"service_tier": "normal"}}


def test_override_problems_names_each_ignored_entry():
    problems = override_problems({"platform_agent_overrides": {
        "telegram": {"service_tier": "fast"},
        "kanban": {"model": "cheap", "service_tier": "warp", "reasoning_effort": "medium"},
        "cron": "fast"}})
    assert len(problems) == 4
    assert any("platform_agent_overrides.telegram" in p for p in problems)
    assert any("platform_agent_overrides.kanban.model" in p for p in problems)
    assert any("platform_agent_overrides.kanban.service_tier" in p and "'warp'" in p for p in problems)
    assert any("platform_agent_overrides.cron" in p and "mapping" in p for p in problems)
    assert override_problems({"platform_agent_overrides": "kanban"}) != []


def test_override_problems_is_quiet_for_the_shipped_defaults_and_absent_block():
    assert override_problems(DEFAULT_CONFIG) == []
    assert override_problems({}) == []
    assert override_problems({"platform_agent_overrides": {"kanban": {"service_tier": "fast", "reasoning_effort": "none"},
                                                           "cron": {"service_tier": "", "reasoning_effort": "xhigh"}}}) == []


def test_each_type_has_its_own_compaction_point_and_it_never_reaches_the_agent_section():
    config = {**BASE, "compression": {"threshold_tokens": 500_000}, "platform_agent_overrides": {
        "kanban": {"compression_threshold_tokens": 200_000}, "cli": {"compression_threshold_tokens": 100_000}}}
    assert session_type_compaction_point(config, "kanban") == 200_000
    assert session_type_compaction_point(config, "cron") is None
    assert session_type_compaction_point(config, "cli") is None
    assert "compression_threshold_tokens" not in _agent(config, "kanban")
    assert override_problems({"platform_agent_overrides": {"kanban": {"compression_threshold_tokens": 200_000}}}) == []


@pytest.mark.parametrize("raw", [True, 0, 300, -1, "200k", float("inf"), [200_000]])
def test_an_invalid_compaction_point_is_ignored_and_reported(raw):
    config = {"platform_agent_overrides": {"cron": {"compression_threshold_tokens": raw}}}
    assert session_type_compaction_point(config, "cron") is None
    assert len(override_problems(config)) == 1
