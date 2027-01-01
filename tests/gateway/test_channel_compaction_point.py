"""A channel's ``compression_threshold_tokens`` (``platforms.<name>.channel_overrides.<id>``) is the prompt
size its chats compact at. The gateway pins it on the turn's agent every turn
(``gateway/session_execution.py``); every other chat keeps the profile's ``compression`` trigger."""

from types import SimpleNamespace

import pytest

from agent.context_compressor import ContextCompressor
from agent.conversation_compression import _lower_threshold_to_aux_context
from agent.conversation_compression_feasibility import pin_compaction_point
from gateway.config import ChannelOverride, GatewayConfig, Platform
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from tests.gateway.test_agent_cache import _make_runner

PROFILE_POINT = 500_000


def _compressor(window=1_000_000):
    return ContextCompressor(model="some/model", threshold_percent=0.50, threshold_tokens_cap=PROFILE_POINT,
                             config_context_length=window, quiet_mode=True)


def _bind(runner, platform, overrides):
    runner.config = GatewayConfig.from_dict({"platforms": {platform: {"enabled": True, "channel_overrides": overrides}}})


def _source(platform, chat_id, **kw):
    return SessionSource(platform=platform, chat_id=chat_id, user_id="u1", chat_type="group", **kw)


def _turn_trigger(runner, agent, source):
    """One turn on the session's cached agent; the trigger that turn compacts at."""
    ctx = SimpleNamespace(session_key="chat", session_id="sid", source=source, _interrupt_depth=0, user_config={},
                          enabled_toolsets=[])
    runtime = {"api_mode": "chat_completions", "provider": "custom", "base_url": "https://example.invalid"}
    sig = runner._agent_config_signature(agent.model, runtime, [], "", cache_keys=runner._extract_cache_busting_config({}),
                                         user_id="u1")
    runner._agent_cache["chat"] = (agent, sig, None, "sid")
    resolved, reused = TurnRunner(runner, ctx)._resolve_turn_agent(
        {"model": agent.model, "runtime": runtime}, "discord", "", 10, None, {})
    assert reused and resolved is agent
    return agent.context_compressor.threshold_tokens


@pytest.fixture
def runner():
    runner = _make_runner()
    runner._refresh_fallback_model = lambda: None
    return runner


def _agent():
    return SimpleNamespace(model="some/model", api_mode="chat_completions", context_compressor=_compressor())


def test_a_channel_and_its_threads_compact_at_the_channels_point_and_other_chats_at_the_profiles(runner):
    _bind(runner, "discord", {"chan": {"compression_threshold_tokens": 200_000}, "other": {"model": "a/b"}})
    thread = _source(Platform.DISCORD, "thread", thread_id="thread", parent_chat_id="chan")
    assert _turn_trigger(runner, _agent(), _source(Platform.DISCORD, "chan")) == 200_000
    assert _turn_trigger(runner, _agent(), thread) == 200_000
    assert _turn_trigger(runner, _agent(), _source(Platform.DISCORD, "other")) == PROFILE_POINT
    assert _turn_trigger(runner, _agent(), _source(Platform.DISCORD, "unlisted")) == PROFILE_POINT
    assert _turn_trigger(runner, _agent(), _source(Platform.TELEGRAM, "chan")) == PROFILE_POINT


def test_a_telegram_topic_inherits_its_chats_point(runner):
    _bind(runner, "telegram", {"-100": {"compression_threshold_tokens": "300000"}})
    assert _turn_trigger(runner, _agent(), _source(Platform.TELEGRAM, "-100", thread_id="7")) == 300_000


def test_a_cached_agent_follows_an_edit_and_its_removal(runner):
    agent, source = _agent(), _source(Platform.DISCORD, "chan")
    for value, expected in ((200_000, 200_000), (700_000, 700_000), ("lots", PROFILE_POINT), (None, PROFILE_POINT)):
        _bind(runner, "discord", {"chan": {"compression_threshold_tokens": value}})
        assert _turn_trigger(runner, agent, source) == expected


@pytest.mark.parametrize("raw", [True, False, 0, -1, 300, "200k", float("inf"), [200_000], {}])
def test_an_invalid_value_leaves_the_profiles_point(raw):
    assert ChannelOverride.from_dict({"compression_threshold_tokens": raw}).compression_threshold_tokens is None


def test_the_point_survives_a_model_switch_and_stays_inside_the_window():
    compressor = _compressor()
    compressor.pin_trigger_tokens(700_000)
    compressor.update_model("other/model", 1_000_000)
    assert compressor.threshold_tokens == 700_000
    compressor.update_model("small/model", 200_000)
    assert compressor.threshold_tokens == 170_000  # 85% of the window: a later point could never fire
    compressor.pin_trigger_tokens(None)
    assert compressor.threshold_tokens == _compressor(200_000).threshold_tokens


def test_removing_the_point_restores_the_profiles_after_a_small_summariser_clamped_it():
    agent = _agent()
    agent.provider, agent._emit_warning = "custom", lambda *_: None
    compressor = agent.context_compressor = ContextCompressor(
        model="some/model", threshold_percent=0.20, config_context_length=1_000_000, quiet_mode=True)
    pin_compaction_point(agent, 600_000)
    _lower_threshold_to_aux_context(agent, aux_model="aux", aux_context=400_000, aux_provider="custom", aux_base_url="")
    assert compressor.threshold_tokens == 400_000
    pin_compaction_point(agent, None)
    assert compressor.threshold_tokens == 200_000


def test_a_moved_point_probes_the_summariser_again_and_an_unchanged_one_does_not():
    agent = _agent()
    pin_compaction_point(agent, 700_000)
    agent._compression_feasibility_checked = True
    pin_compaction_point(agent, 700_000)
    assert agent._compression_feasibility_checked is True
    pin_compaction_point(agent, 200_000)
    assert agent._compression_feasibility_checked is False
