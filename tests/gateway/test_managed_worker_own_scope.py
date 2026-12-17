"""Managed workers run in their own transient user scope, outside the gateway service's cgroup.

Regression context: on 2026-12-16/17 every managed worker and its tool processes (pytest,
scripts/check, claude -p) sat in hermes-gateway.service's cgroup. Their load kept the cgroup at
MemoryHigh, reclaim throttled the gateway's own event loop for 10-200 s and workers died with
"execution unknown; retained by owner". Only the thin Kanban client had its own scope.
"""
import subprocess

import pytest

from gateway import session_managed_worker as managed
from tools import process_registry as registry


@pytest.fixture
def supervised(monkeypatch):
    monkeypatch.setattr(registry, '_IS_LINUX', True)
    monkeypatch.setenv('INVOCATION_ID', 'test-invocation')
    monkeypatch.setattr(registry, '_is_supervised_gateway_process', lambda: True)
    monkeypatch.setattr(registry, '_systemd_run_user_scope_available', lambda: True)
    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/systemd-run' if name == 'systemd-run' else None)


def test_a_supervised_gateway_wraps_the_worker_in_its_own_scope(supervised):
    argv, env = registry.load_isolated_gateway_child(['python', '-m', 'agent.managed_worker'],
                                                     unit_suffix='managed-s-g1-abc', env={'A': '1'})
    assert argv[:3] == ['/usr/bin/systemd-run', '--user', '--scope']
    assert argv[argv.index('--unit') + 1] == 'hermes-worker-managed-s-g1-abc'
    assert argv[argv.index('--') + 1:] == ['python', '-m', 'agent.managed_worker']
    assert env['A'] == '1'


@pytest.mark.parametrize('host', ['not_supervised', 'no_user_scope', 'not_linux'])
def test_without_a_usable_scope_the_worker_spawns_as_before(supervised, monkeypatch, host):
    if host == 'not_supervised':
        monkeypatch.setattr(registry, '_is_supervised_gateway_process', lambda: False)
    elif host == 'no_user_scope':
        monkeypatch.setattr(registry, '_systemd_run_user_scope_available', lambda: False)
    else:
        monkeypatch.setattr(registry, '_IS_LINUX', False)
    command, env = ['python', '-m', 'agent.managed_worker'], None
    assert registry.load_isolated_gateway_child(command, unit_suffix='x', env=env) == (command, None)


def test_the_owner_spawns_the_scoped_argv(supervised, monkeypatch):
    spawned = []

    def popen(argv, **kwargs):
        spawned.append((argv, kwargs))
        return 'handle'
    monkeypatch.setattr(managed.subprocess, 'Popen', popen)
    suffix = managed._scope_suffix('local-abc/def', 7)
    assert managed._popen_in_own_scope(['python', '-m', 'agent.managed_worker'], unit_suffix=suffix, env=None,
                                       stdin=subprocess.PIPE, start_new_session=True) == 'handle'
    [(argv, kwargs)] = spawned
    assert argv[0] == '/usr/bin/systemd-run' and argv[-3:] == ['python', '-m', 'agent.managed_worker']
    assert argv[argv.index('--unit') + 1].startswith('hermes-worker-managed-local-abc_def-g7-')
    assert kwargs['stdin'] is subprocess.PIPE and kwargs['start_new_session'] is True
    assert isinstance(kwargs['env'], dict)  # the gateway env plus whatever user-bus variables exist
