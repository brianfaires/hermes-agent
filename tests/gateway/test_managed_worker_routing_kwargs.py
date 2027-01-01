"""A managed worker (every Kanban run, opt-in CLI sessions) builds its agent with the session's
provider routing and service tier, as ``hermes chat`` did on main (``HermesCLI._init_agent``):
``provider_routing.ignore``/``data_collection`` and a static ``agent.service_tier`` reach AIAgent."""
import json
import threading
from types import SimpleNamespace

import pytest

from agent.context_compressor import ContextCompressor
from tests.gateway.test_managed_turn_contract import assignment

ROUTING = {'only': ['Anthropic'], 'ignore': ['DeepInfra'], 'order': ['Anthropic'], 'sort': 'price',
           'require_parameters': True, 'data_collection': 'deny'}


def _built_agent_kwargs(tmp_path, monkeypatch, *, source='cli', request=None, **sections):
    """The ``AIAgent`` kwargs a managed worker builds for a session of *source* whose frozen config
    carries *sections* over an OpenAI route (*request* over its creation request); the built agent
    rides under ``'_agent'``."""
    from agent import managed_worker as worker
    frame, _ = assignment(tmp_path, monkeypatch)
    config = json.loads(frame['policy']['config_json'])
    config.setdefault('agent', {}).update(sections.pop('agent', {}))
    config.update(sections)
    config['model'] = {**config.get('model', {}), 'default': 'gpt-5.5', 'provider': 'openai',
                       'base_url': 'https://api.openai.com/v1'}
    policy = {**frame['policy'], 'source': source, 'model': 'gpt-5.5', 'config_json': json.dumps(config)}
    if request:
        policy['request_json'] = json.dumps({**json.loads(policy['request_json']), **request})
    frame = {**frame, 'policy': policy}
    built = {}

    class Agent:
        def __init__(self, **kwargs):
            built.update(kwargs, _agent=self)
            self.model, self.reasoning_config = kwargs['model'], kwargs['reasoning_config']
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.context_compressor = ContextCompressor(model='gpt-5.5', threshold_tokens_cap=500_000,
                                                        config_context_length=1_000_000, quiet_mode=True)
        def run_conversation(self, text, **kwargs):
            return {'final_response': 'ok', 'completed': True}

    class Store:
        def __init__(self, *args): pass
        def get_messages_as_conversation(self, sid): return []
        def flush_token_counts(self): pass
        def finish(self): pass
        def close(self): pass

    class Controls:
        def __init__(self, *args):
            self.stopped, self.finish = threading.Event(), threading.Event()
            self.finish.set()
        def approval(self, data): pass
        def clarify(self, questions): pass

    monkeypatch.setattr(worker, 'bind_worker_policy', lambda frame: None)
    monkeypatch.setattr(worker, 'discover_profile_mcp', lambda policy: None)
    monkeypatch.setattr(worker, 'retire_agent', lambda agent: None)
    monkeypatch.setattr(worker, 'WorkerControls', Controls)
    monkeypatch.setattr('agent.runtime_session_store.WorkerRPC', lambda home: lambda *a, **k: {'owner_epoch': 1})
    monkeypatch.setattr('agent.runtime_session_store.RuntimeSessionStore', Store)
    monkeypatch.setattr('terminal_backends.process_registry.process_registry.recover_from_checkpoint', lambda: None)
    monkeypatch.setattr('run_agent.AIAgent', Agent)
    monkeypatch.setattr('agent.title_generator.wait_for_title_upgrades', lambda: None)
    worker.execute(frame, SimpleNamespace(send=lambda kind, **payload: None))
    return built


@pytest.mark.parametrize('tier, overrides', [('priority', {'service_tier': 'priority'}), ('', None)])
def test_managed_worker_agent_gets_the_session_provider_routing(tmp_path, monkeypatch, tier, overrides):
    built = _built_agent_kwargs(tmp_path, monkeypatch, provider_routing=ROUTING, openrouter={'min_coding_score': 0.8},
                                agent={'service_tier': tier})
    assert {k: built.get(k) for k in ('providers_allowed', 'providers_ignored', 'providers_order', 'provider_sort',
                                      'provider_require_parameters', 'provider_data_collection')} == {
        'providers_allowed': ['Anthropic'], 'providers_ignored': ['DeepInfra'], 'providers_order': ['Anthropic'],
        'provider_sort': 'price', 'provider_require_parameters': True, 'provider_data_collection': 'deny'}
    assert built.get('openrouter_min_coding_score') == 0.8
    assert built.get('service_tier') == (tier or None)
    assert built.get('request_overrides') == overrides


def test_kanban_worker_runs_normal_speed_when_the_profile_runs_fast(tmp_path, monkeypatch):
    """Kanban workers no longer inherit a profile's fast mode (shipped ``platform_agent_overrides``)."""
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', agent={'service_tier': 'fast'})
    assert built.get('service_tier') is None
    assert built.get('request_overrides') is None


def test_kanban_worker_opts_into_fast_through_its_row(tmp_path, monkeypatch):
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', agent={'service_tier': ''},
                                platform_agent_overrides={'kanban': {'service_tier': 'fast'}})
    assert built.get('service_tier') == 'priority'
    assert built.get('request_overrides') == {'service_tier': 'priority'}


def test_kanban_worker_reasoning_follows_its_row_and_a_per_model_override_still_wins(tmp_path, monkeypatch):
    row = {'platform_agent_overrides': {'kanban': {'reasoning_effort': 'low'}}}
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', agent={'reasoning_effort': 'high'}, **row)
    assert built.get('reasoning_config') == {'enabled': True, 'effort': 'low'}
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', **row, agent={
        'reasoning_effort': 'high', 'reasoning_overrides': {'gpt-5.5': 'xhigh'}})
    assert built.get('reasoning_config') == {'enabled': True, 'effort': 'xhigh'}


@pytest.mark.parametrize('source, agent, row, tier, overrides', [
    ('kanban', {'service_tier': 'fast'}, {}, None, None),
    ('kanban', {}, {'kanban': {'service_tier': 'fast'}}, 'priority', {'service_tier': 'priority'}),
    ('cli', {'service_tier': 'fast'}, {'cli': {'service_tier': 'normal'}}, 'priority', {'service_tier': 'priority'}),
])
def test_routing_kwargs_take_the_session_types_tier(tmp_path, source, agent, row, tier, overrides):
    """The worker's ``routing_agent_kwargs`` input is its policy's session-type config: a Kanban worker
    runs normal unless its row opts in; chat keeps ``agent.service_tier``."""
    from dataclasses import replace
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import routing_agent_kwargs
    policy = build_policy({'cwd': str(tmp_path), 'model': 'gpt-5.5'},
                          {'agent': agent, 'platform_agent_overrides': row})
    policy = replace(policy, source=source)
    built = routing_agent_kwargs(policy.session_type_config(policy.config()), 'gpt-5.5', 'openai',
                                 'https://api.openai.com/v1')
    assert (built['service_tier'], built['request_overrides']) == (tier, overrides)


def _take_over(agent, model, monkeypatch, profile):
    """A fallback-model takeover's effort step, with *profile* as what a bare config read returns."""
    from agent.chat_completion_helpers import _reresolve_fallback_reasoning_config
    monkeypatch.setattr('hermes_cli.config.load_config', lambda: profile)
    agent.model = model
    _reresolve_fallback_reasoning_config(agent)
    return agent.reasoning_config


ROW = {'platform_agent_overrides': {'kanban': {'reasoning_effort': 'low'}}}


def test_fallback_takeover_keeps_the_kanban_rows_effort(tmp_path, monkeypatch):
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', agent={'reasoning_effort': 'high'}, **ROW)
    assert _take_over(built['_agent'], 'claude-sonnet-5', monkeypatch, {'agent': {'reasoning_effort': 'high'}}) == {
        'enabled': True, 'effort': 'low'}


def test_fallback_takeover_keeps_the_cards_effort(tmp_path, monkeypatch):
    """A card's ``reasoning_effort`` (``--reasoning``, pinned into the frozen config at creation) beats the
    row on the primary and keeps beating it, and the profile, on the fallback model."""
    built = _built_agent_kwargs(tmp_path, monkeypatch, source='kanban', request={'reasoning': 'xhigh'},
                                agent={'reasoning_effort': 'xhigh'}, **ROW)
    assert built['reasoning_config'] == {'enabled': True, 'effort': 'xhigh'}
    assert _take_over(built['_agent'], 'claude-sonnet-5', monkeypatch, {'agent': {'reasoning_effort': 'high'}}) == {
        'enabled': True, 'effort': 'xhigh'}


def test_agent_without_a_resolver_keeps_the_profile_resolution(monkeypatch):
    """Surfaces that install no resolver (interactive chat) re-resolve from config as before."""
    from types import SimpleNamespace
    agent = SimpleNamespace(model='gpt-5.5', reasoning_config=None)
    profile = {'agent': {'reasoning_effort': 'high', 'reasoning_overrides': {'claude-sonnet-5': 'minimal'}}}
    assert _take_over(agent, 'claude-sonnet-5', monkeypatch, profile) == {'enabled': True, 'effort': 'minimal'}
    assert _take_over(agent, 'gpt-5.4', monkeypatch, profile) == {'enabled': True, 'effort': 'high'}


def test_a_failing_resolver_keeps_the_current_effort(monkeypatch):
    from types import SimpleNamespace

    def broken(model):
        raise RuntimeError('config unreadable')
    agent = SimpleNamespace(model='gpt-5.5', reasoning_config={'enabled': True, 'effort': 'low'},
                            reasoning_config_resolver=broken)
    assert _take_over(agent, 'claude-sonnet-5', monkeypatch, {}) == {'enabled': True, 'effort': 'low'}


@pytest.mark.parametrize('source, point', [('kanban', 200_000), ('cli', 500_000)])
def test_only_a_kanban_worker_compacts_at_the_kanban_rows_point(tmp_path, monkeypatch, source, point):
    built = _built_agent_kwargs(tmp_path, monkeypatch, source=source,
                                platform_agent_overrides={'kanban': {'compression_threshold_tokens': 200_000}})
    assert built['_agent'].context_compressor.threshold_tokens == point
