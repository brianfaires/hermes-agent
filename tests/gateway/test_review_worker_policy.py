"""Offline admission, durable restore and allowlisted restriction receipt contracts."""
from dataclasses import asdict, replace
import json

import pytest

from agent.safe_worker_policy import review_policy_receipt
from gateway.session_policy import build_policy, restore_policy
from persistence.core.errors import AuthorityRefusal


def policy_dict(tmp_path):
    policy = build_policy({'source': 'cli', 'cwd': str(tmp_path), 'model': 'review-model',
                           'provider': 'custom'}, {})
    spec = {'version': 1, 'source_revision': 'a' * 40, 'provider': 'custom', 'model': 'review-model'}
    identity = {'board': 'test', 'task_id': 'task-1', 'run_id': 7, 'review_policy': spec}
    return asdict(replace(policy, source='kanban', review_worker=True,
        request_json=json.dumps({**json.loads(policy.request_json), **identity}),
        kanban_json=json.dumps({**identity, 'accept_hooks': False})))


def test_restore_and_safe_receipt(tmp_path):
    data = policy_dict(tmp_path)
    policy = restore_policy(data)
    assert policy.review_worker and policy.provider == 'custom' and policy.model == 'review-model'
    assert not policy.safe_mode and not policy.ignore_rules
    assert review_policy_receipt(data, session_id='session-1', request_id='request-1') == {
        'task_id': 'task-1', 'run_id': 7, 'session_id': 'session-1', 'request_id': 'request-1',
        'source_revision': 'a' * 40, 'external_memory_disabled': True, 'mcp_disabled': True,
        'hooks_disabled': True, 'telemetry_disabled': True,
        'provenance': 'native-owner/frozen-review-policy-v1'}


@pytest.mark.parametrize('change', [
    {'review_worker': False}, {'review_worker': 'true'}, {'kanban_json': None},
    {'request_json': '{}'}, {'model': 'other'}, {'source': 'cli'}, {'safe_mode': True},
    {'ignore_user_config': True}, {'editor_mcp_json': '{}'},
])
def test_corrupt_restored_binding_refused(tmp_path, change):
    with pytest.raises(AuthorityRefusal):
        restore_policy(policy_dict(tmp_path) | change)


@pytest.mark.parametrize('field,value', [
    ('model', {'provider': 'other'}), ('fallback_model', 'other'),
    ('fallback_providers', [{'model': 'other'}]), ('smart_model_routing', {'enabled': True}),
    ('follow_adopted', True),
])
def test_conflicting_route_refused(tmp_path, field, value):
    data = policy_dict(tmp_path)
    data['config_json'] = json.dumps({**json.loads(data['config_json']), field: value})
    with pytest.raises(AuthorityRefusal):
        restore_policy(data)


@pytest.mark.parametrize('change', [{'source_revision': 'short'}, {'version': True},
                                    {'provider': ''}, {'model': None}, {'extra': 'private'}])
def test_invalid_spec_refused(tmp_path, change):
    data = policy_dict(tmp_path)
    for key in ('request_json', 'kanban_json'):
        obj = json.loads(data[key])
        obj['review_policy'].update(change)
        data[key] = json.dumps(obj)
    with pytest.raises(AuthorityRefusal):
        restore_policy(data)


def test_normal_legacy_restore_and_hook_behavior(tmp_path, monkeypatch):
    from gateway.session_policy import register_worker_hooks
    normal = build_policy({'source': 'cli', 'cwd': str(tmp_path), 'model': 'normal'}, {})
    legacy = asdict(normal)
    legacy.pop('review_worker')
    assert not restore_policy(legacy).review_worker
    calls = []
    monkeypatch.setattr('agent.shell_hooks.register_from_config', lambda *a, **kw: calls.append('shell'))
    monkeypatch.setattr('agent.outbound_webhooks.register_from_config', lambda *a, **kw: calls.append('webhook'))
    register_worker_hooks(restore_policy(policy_dict(tmp_path)))
    assert calls == []
    register_worker_hooks(normal)
    assert calls == ['shell', 'webhook']
