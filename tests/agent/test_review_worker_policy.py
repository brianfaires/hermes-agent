"""Fresh interpreters, fake integrations, no models, accounts or managed worker launch."""
import pytest

from tests.agent.test_safe_worker_policy import run_worker


@pytest.mark.parametrize('reuse', [False, True])
def test_external_memory_lifecycle_never_constructs_or_reuses_provider(tmp_path, reuse):
    result = run_worker(tmp_path, r"""
        import json
        from types import SimpleNamespace
        from agent.safe_worker_policy import _bind_worker_config
        _bind_worker_config({}, restricted_review=True)
        class Forbidden(BaseException): pass
        def forbidden(*args, **kwargs): raise Forbidden('external provider invoked')
        import agent.agent_init as init
        import agent.memory_manager as managers
        init.resolve_memory_provider = forbidden
        managers.MemoryManager = forbidden
        manager = SimpleNamespace(**{name: forbidden for name in
            ('initialize_for_agent', 'on_turn_start', 'prefetch_all', 'sync_all',
             'queue_prefetch_all', 'on_pre_compress', 'on_session_switch',
             'on_session_end', 'flush_pending', 'shutdown_all', 'claim_teardown')})
        from run_agent import AIAgent
        agent = AIAgent.__new__(AIAgent)
        agent.enabled_toolsets, agent.disabled_toolsets = [], []
        agent._emit_startup_warning = forbidden
        init._init_memory(agent, {'memory': {'provider': 'fake', 'memory_enabled': False,
                           'user_profile_enabled': False}}, False, 'cli',
                           memory_manager=manager if REUSE else None)
        assert agent._memory_manager is None
        from agent.turn_context import _memory_turn_start_and_prefetch
        assert _memory_turn_start_and_prefetch(agent, 'Review this synthetic change', None, '') == ''
        agent._sync_external_memory_for_turn(original_user_message='synthetic',
                                             final_response='reviewed', interrupted=False)
        from agent.conversation_compression import _pre_compress_memory_context
        assert _pre_compress_memory_context(agent, [], False) == ''
        agent.shutdown_memory_provider([])
        from agent.managed_worker import retire_agent
        agent.release_clients = lambda: None
        retire_agent(agent)
        print(json.dumps({'suppressed': True}))
    """.replace('REUSE', repr(reuse)))
    assert result == {'suppressed': True}


def test_integration_startup_and_shutdown_never_call_transports(tmp_path):
    result = run_worker(tmp_path, r"""
        import json
        from agent.safe_worker_policy import _bind_worker_config
        _bind_worker_config({}, restricted_review=True)
        class Forbidden(BaseException): pass
        def forbidden(*args, **kwargs): raise Forbidden('integration invoked')
        import hermes_cli.plugins as plugins
        plugins.get_plugin_manager = forbidden
        plugins.discover_plugins()
        plugins.start_background_plugin_discovery()
        import agent.shell_hooks as shell
        import agent.outbound_webhooks as webhooks
        config = {'hooks': {'pre_llm_call': [{'command': 'forbidden'}],
                            'outbound': [{'url': 'https://invalid.example/h', 'events': ['pre_llm_call']}]}}
        assert shell.register_from_config(config, accept_hooks=True) == []
        assert webhooks.register_from_config(config) == []
        import tools.mcp_tool_discovery as mcp
        import tools.mcp_tool as mcp_origin
        mcp_origin._ensure_mcp_sdk = forbidden
        assert mcp.discover_mcp_tools(allowed_mcp_names=[]) == []
        assert mcp.register_mcp_servers({'fake': {'command': 'forbidden'}}) == []
        mcp.discover_mcp_tools = forbidden
        from agent.managed_worker import discover_profile_mcp
        discover_profile_mcp(None)
        import plugins.context_engine as engines
        engines.load_context_engine = forbidden
        from agent.agent_init import _select_context_engine
        assert _select_context_engine({'context': {'engine': 'fake'}}) is None
        import hermes_cli.observability.relay_shared_metrics as metrics
        import hermes_cli.observability.shared_metrics as stores
        import hermes_cli.observability.shared_metrics_sender as sender
        sender._post = forbidden
        stores.SharedMetricsStore = forbidden
        metrics._raw_config = forbidden
        metrics._get_runtime = forbidden
        assert not metrics.enabled()
        for hook in metrics.HANDLED_HOOKS:
            metrics.observe_lifecycle(hook, session_id='synthetic')
        metrics.shutdown_runtimes()
        from hermes_cli.observability.shared_metrics_send_config import resolve_send_config
        assert not resolve_send_config({'telemetry': {'shared_metrics': {'enabled': True, 'send': True}}}).send
        print(json.dumps({'suppressed': True}))
    """)
    assert result == {'suppressed': True}


@pytest.mark.parametrize('module', ['hermes_cli.config', 'agent.agent_init'])
def test_late_policy_binding_refused(tmp_path, module):
    result = run_worker(tmp_path, r"""
        import importlib, json
        importlib.import_module(MODULE)
        from agent.safe_worker_policy import _bind_worker_config
        try:
            _bind_worker_config({}, restricted_review=True)
        except RuntimeError:
            print(json.dumps({'refused': True}))
        else:
            raise AssertionError('late binding accepted')
    """.replace('MODULE', repr(module)))
    assert result == {'refused': True}


def test_normal_memory_reuse_and_one_shot_binding(tmp_path):
    result = run_worker(tmp_path, r"""
        import json
        from types import SimpleNamespace
        from agent.safe_worker_policy import _bind_worker_config, automatic_integrations_disabled
        _bind_worker_config({})
        assert not automatic_integrations_disabled()
        try:
            _bind_worker_config({}, restricted_review=True)
        except RuntimeError:
            pass
        else:
            raise AssertionError('rebound policy')
        from agent.agent_init import _init_memory
        agent = SimpleNamespace(enabled_toolsets=[], disabled_toolsets=[])
        manager = object()
        _init_memory(agent, {'memory': {'memory_enabled': False, 'user_profile_enabled': False}},
                     False, 'cli', memory_manager=manager)
        assert agent._memory_manager is manager
        print(json.dumps({'normal': True}))
    """)
    assert result == {'normal': True}


@pytest.mark.parametrize('conflict', [False, True])
def test_bootstrap_binds_before_runtime_and_rejects_conflicting_flags(tmp_path, conflict):
    result = run_worker(tmp_path, r"""
        import json
        from agent.managed_worker import bind_worker_policy
        from agent.safe_worker_policy import restricted_review_enabled, worker_config_snapshot
        spec = {'version': 1, 'source_revision': 'b' * 40, 'provider': 'custom', 'model': 'review'}
        identity = {'board': 'test', 'task_id': 'task-1', 'run_id': 1, 'review_policy': spec}
        config = {'model': {'provider': 'custom'}, 'agent': {'max_turns': 5}}
        frame = {'safe_mode': CONFLICT, 'ignore_user_config': CONFLICT, 'policy': {
            'source': 'kanban', 'platform': 'cli', 'model': 'review', 'review_worker': True,
            'config_json': json.dumps(config), 'request_json': json.dumps(identity),
            'kanban_json': json.dumps({**identity, 'accept_hooks': False})}}
        try:
            bind_worker_policy(frame)
        except ValueError:
            assert CONFLICT and not restricted_review_enabled()
        else:
            assert not CONFLICT and restricted_review_enabled()
            config['agent']['max_turns'] = 99
            assert worker_config_snapshot()['agent']['max_turns'] == 5
        print(json.dumps({'checked': True}))
    """.replace('CONFLICT', repr(conflict)))
    assert result == {'checked': True}
