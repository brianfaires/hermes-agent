"""Private bootstrap policy for admission-owned workers: the frozen session config every
config reader returns, plus (troubleshooting workers only) the safe/ignore-user-config bypass.

Stdlib-only: hermes_cli's config/env layer imports it, so it ships in the installer's
hermes_cli + i18n-kernel tail and must never import beyond the standard library.

Bind once in a fresh exec, before config/agent/plugin imports. This is not a
sandbox or a public launch switch: only the managed worker bootstrap consumes
the owner's validated assignment. No environment flag grants this policy and
no reset exists; helper threads see the same immutable snapshot.
"""
from dataclasses import dataclass
import json
import os
import re
import sys
from threading import Lock


@dataclass(frozen=True, slots=True)
class _SafeWorkerPolicy:
    pid: int
    safe_mode: bool
    ignore_user_config: bool
    config_json: str
    restricted_review: bool = False


_policy: _SafeWorkerPolicy | None = None
_bind_lock = Lock()
_RUNTIME_IMPORTS = frozenset({
    "run_agent", "model_tools", "hermes_cli.config", "hermes_cli.env_loader",
    "hermes_cli.plugins", "providers", "agent.agent_init",
})


def _bind_safe_worker_policy(*, safe_mode: bool, ignore_user_config: bool,
                             config: dict) -> _SafeWorkerPolicy:
    """Called by the private worker bootstrap, never by the owner or public CLI."""
    if type(safe_mode) is not bool or type(ignore_user_config) is not bool:
        raise TypeError("worker bypass policy fields must be booleans")
    if not (safe_mode or ignore_user_config):
        raise ValueError("ordinary execution binds its config with _bind_worker_config")
    return _bind(safe_mode, True, config)


def _bind_worker_config(config: dict, *, restricted_review: bool = False) -> _SafeWorkerPolicy:
    """An ordinary managed worker's frozen session config: every config reader returns it (the
    session never follows later profile edits), while plugins, MCP, hooks and providers load as
    usual — ``safe_worker_enabled()`` stays False. Same one-shot, pre-import rules as bypass."""
    return _bind(False, False, config, restricted_review=restricted_review)


def _bind(safe_mode: bool, ignore_user_config: bool, config: dict, *, restricted_review: bool = False) -> _SafeWorkerPolicy:
    global _policy
    if type(config) is not dict:
        raise TypeError("worker config must be a JSON object")
    serialized = json.dumps(config, allow_nan=False)
    with _bind_lock:
        if _policy is not None:
            raise RuntimeError("worker policy is already bound")
        if _RUNTIME_IMPORTS.intersection(sys.modules):
            raise RuntimeError("worker policy must bind before runtime imports")
        _policy = _SafeWorkerPolicy(os.getpid(), safe_mode, ignore_user_config, serialized, restricted_review)
        return _policy


def _current_policy() -> _SafeWorkerPolicy | None:
    if _policy is not None and _policy.pid != os.getpid():
        raise RuntimeError("worker policy cannot cross a fork; use a fresh exec")
    return _policy


def safe_worker_enabled() -> bool:
    policy = _current_policy()
    return policy is not None and policy.safe_mode


def worker_config_snapshot() -> dict | None:
    """Return detached explicit config; None means the ordinary loader owns it."""
    policy = _current_policy()
    return json.loads(policy.config_json) if policy is not None else None


def restricted_review_enabled() -> bool:
    policy = _current_policy()
    return policy is not None and policy.restricted_review


def automatic_integrations_disabled() -> bool:
    """Safe workers and restricted reviewers never start automatic plugin integrations."""
    return safe_worker_enabled() or restricted_review_enabled()


def review_worker_binding(policy: dict) -> dict | None:
    """Validate the owner's durable Kanban restriction before importing any runtime modules.

    No inference from a skill name, task prose, environment variable or mutable profile config.
    The duplicate request marker makes missing/changed restored bindings fail closed.
    """
    request = json.loads(policy.get('request_json') or '{}')
    context = json.loads(policy.get('kanban_json') or '{}')
    if not isinstance(request, dict) or not isinstance(context, dict):
        raise ValueError('invalid_review_worker_binding')
    present = 'review_policy' in request or 'review_policy' in context
    restricted = policy.get('review_worker', False)
    if type(restricted) is not bool or present != restricted:
        raise ValueError('invalid_review_worker_binding')
    if not restricted:
        return None
    spec = context.get('review_policy')
    if not review_policy_spec_valid(spec) or spec != request.get('review_policy'):
        raise ValueError('invalid_review_worker_binding')
    _check_review_identity(policy, request, context)
    _check_review_route(policy, request, spec)
    return spec


def review_policy_spec_valid(spec) -> bool:
    """The frozen v1 shape: exactly version 1, a 40-hex source revision and a non-empty provider
    and model. Shared by the owner's binding and Kanban card creation so the two cannot drift."""
    return (isinstance(spec, dict) and set(spec) == {'version', 'source_revision', 'provider', 'model'}
            and type(spec['version']) is int and spec['version'] == 1
            and isinstance(spec['source_revision'], str)
            and re.fullmatch(r'[0-9a-f]{40}', spec['source_revision']) is not None
            and all(isinstance(spec[k], str) and spec[k].strip() for k in ('provider', 'model')))


def _check_review_identity(policy, request, context):
    if (policy['source'] != 'kanban' or policy['platform'] != 'cli'
            or any(context.get(k) != request.get(k) for k in ('board', 'task_id', 'run_id'))
            or any(not isinstance(context.get(k), str) or not context[k] for k in ('board', 'task_id'))
            or type(context.get('run_id')) is not int or context['run_id'] < 1
            or context.get('accept_hooks') is not False):
        raise ValueError('invalid_review_worker_identity')


def _check_review_route(policy, request, spec):
    config = json.loads(policy['config_json'])
    if not isinstance(config, dict) or not isinstance(config.get('model'), dict):
        raise ValueError('invalid_review_worker_config')
    routing = config.get('smart_model_routing') or {}
    construct = request.get('construct_v1') or {}
    if not isinstance(routing, dict) or not isinstance(construct, dict):
        raise ValueError('invalid_review_worker_config')
    if (policy.get('safe_mode') or policy.get('ignore_user_config')
            or request.get('follow_profile_config') or config.get('follow_adopted')
            or request.get('accept_hooks') or policy.get('editor_mcp_json')
            or construct.get('fallback_model')
            or config.get('fallback_providers') or config.get('fallback_model')
            or routing.get('enabled')
            or policy['model'] != spec['model']
            or (config.get('model') or {}).get('provider') != spec['provider']):
        raise ValueError('conflicting_review_worker_policy')


def review_policy_receipt(policy, *, session_id, request_id):
    """Allowlisted owner-derived effective policy, never a bootstrap/config projection."""
    spec = review_worker_binding(policy)
    if spec is None:
        return None
    context = json.loads(policy['kanban_json'])
    return {'task_id': context['task_id'], 'run_id': context['run_id'],
            'session_id': session_id, 'request_id': request_id,
            'source_revision': spec['source_revision'],
            'external_memory_disabled': True, 'mcp_disabled': True,
            'hooks_disabled': True, 'telemetry_disabled': True,
            'provenance': 'native-owner/frozen-review-policy-v1'}
