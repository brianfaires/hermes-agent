"""A channel's ``delegation_model`` (``platforms.<name>.channel_overrides.<id>``) pins the model of the
``delegate_task`` workers spawned from that channel: the gateway sets it on the turn's agent
(``gateway/session_execution.py``) and ``agent/subagents/spawn.py`` reads it on a copy of the
delegation config. Workers spawned from any other channel keep ``delegation.model``."""

import threading
from unittest.mock import MagicMock, patch

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource

GLOBAL_WORKER_MODEL = "global/worker-model"


def _runner():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig.from_dict({"platforms": {"discord": {"enabled": True, "channel_overrides": {
        "voice-chat": {"model": "fast/front-model", "delegation_model": "strong/worker-model"},
        "other": {"model": "some/model"},
    }}}})
    return runner


def _parent_turn_agent(runner, chat_id):
    """The turn's agent, carrying what the gateway sets on it for its channel each turn."""
    parent = MagicMock()
    parent.base_url, parent.api_key, parent.provider = "https://openrouter.ai/api/v1", "parent-key", "openrouter"
    parent.api_mode, parent.model, parent.platform = "chat_completions", "fast/front-model", "discord"
    parent.providers_allowed = parent.providers_ignored = parent.providers_order = parent.provider_sort = None
    parent._session_db, parent._delegate_depth, parent._active_children = None, 0, []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = parent.tool_progress_callback = parent.thinking_callback = None
    source = SessionSource(platform=Platform.DISCORD, chat_id=chat_id, user_id="u1", chat_type="group")
    parent.delegation_model_override = runner._delegation_model_for_source(source)
    return parent


def _spawned_worker_model(parent) -> str:
    from agent.subagents.spawn import delegate_task

    delegation_cfg = {"max_iterations": 5, "model": GLOBAL_WORKER_MODEL}
    with patch("agent.subagents.config._load_config", return_value=delegation_cfg), \
            patch("run_agent.AIAgent") as worker_cls:
        worker_cls.return_value.run_conversation.return_value = {
            "final_response": "done", "completed": True, "api_calls": 1}
        delegate_task(goal="look something up", parent_agent=parent)
    assert delegation_cfg == {"max_iterations": 5, "model": GLOBAL_WORKER_MODEL}  # the shared config is untouched
    return worker_cls.call_args.kwargs["model"]


def test_a_worker_spawned_from_the_overridden_channel_runs_on_its_delegation_model():
    assert _spawned_worker_model(_parent_turn_agent(_runner(), "voice-chat")) == "strong/worker-model"


def test_a_worker_spawned_from_another_channel_keeps_the_global_delegation_model():
    runner = _runner()
    assert _spawned_worker_model(_parent_turn_agent(runner, "other")) == GLOBAL_WORKER_MODEL
    assert _spawned_worker_model(_parent_turn_agent(runner, "unlisted")) == GLOBAL_WORKER_MODEL
