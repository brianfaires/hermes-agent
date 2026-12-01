"""Agent cron must enter the owner before importing any agent-side storage."""
import asyncio
from contextlib import asynccontextmanager

from cron import scheduler
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_agent_cron_is_transport_only_and_refuses_without_owner(monkeypatch):
    from hermes_cli import gateway_client
    calls = []

    @asynccontextmanager
    async def unavailable():
        calls.append('connect')
        raise gateway_client.GatewayClientError('owner_unavailable')
        yield

    monkeypatch.setattr(gateway_client, 'connect_gateway', unavailable)
    monkeypatch.setattr(scheduler, '_prepare_job_prompt', lambda *a: (_ for _ in ()).throw(
        AssertionError('agent prompt preparation belongs to the owner')))
    result = scheduler.run_job({'id': 'job', 'prompt': 'test'}, execution_id='fire')
    assert calls == ['connect']
    assert result[0] is False and 'owner_unavailable' in result[3]


def test_owner_ticker_uses_direct_admission_without_loopback(monkeypatch):
    from gateway import session_cron
    from types import SimpleNamespace
    from hermes_constants import get_hermes_home
    import threading

    async def probe():
        authority = SimpleNamespace(db=SimpleNamespace(db_path=str(get_hermes_home() / 'state.db')),
                                    persistence=storage_handle(get_hermes_home()))
        session_cron.bind_owner(authority)
        calls = []

        async def request(owner, operation, params, actor=None):
            assert owner is authority
            calls.append((operation, threading.get_ident()))
            if operation == 'submit':
                return {'session_id': 'cron-fire', 'admission_id': 'admit'}
            return {'status': 'terminal', 'result': [True, 'document', 'answer', None]}

        monkeypatch.setattr(session_cron, 'operation', request)
        # A nested job must not inherit its parent's execution authorization.
        token = session_cron._execution.set((authority, 'parent-session', 'parent-job', 'parent-fire'))
        try:
            result = await asyncio.to_thread(scheduler.run_job, {'id': 'job'}, execution_id='fire')
        finally:
            session_cron._execution.reset(token)
        assert result == (True, 'document', 'answer', None)
        assert [op for op, _ in calls] == ['submit', 'status']
        assert all(tid == threading.get_ident() for _, tid in calls)
        session_cron.unbind_owner(authority)

    asyncio.run(probe())


def test_lost_cron_ack_retains_identity_instead_of_reporting_failure(tmp_path, monkeypatch):
    from cron.scheduler_authority import run_canonical_job, CronExecutionUnknown
    from hermes_cli import gateway_client
    from hermes_constants import get_hermes_home
    import json
    import pytest

    class Peer:
        async def rpc(self, method, **params):
            raise gateway_client.GatewayClientError('Gateway disconnected')

    @asynccontextmanager
    async def connected():
        yield Peer()

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    with pytest.raises(CronExecutionUnknown):
        run_canonical_job({'id': 'job'}, execution_id='fire')
    records = list((get_hermes_home() / 'cron' / 'admissions').glob('*.json'))
    assert len(records) == 1
    assert json.loads(records[0].read_text())['params']['request_id'] == 'fire'


def test_transport_connect_failure_is_retried_before_submit(monkeypatch):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    calls = []

    class Peer:
        async def rpc(self, method, **params):
            calls.append(method)
            return {'status': 'terminal', 'result': [True, 'doc', 'ok', None]} if method == 'cron.status' else {}

    @asynccontextmanager
    async def flaky():
        calls.append('connect')
        if calls.count('connect') < 3:
            raise gateway_client.GatewayClientError('Gateway connection failed') from TimeoutError()
        yield Peer()

    monkeypatch.setattr(scheduler_authority, '_CONNECT_RETRY_DELAYS', (0, 0, 0))
    monkeypatch.setattr(gateway_client, 'connect_gateway', flaky)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect', 'connect', 'connect', 'cron.submit', 'cron.status']
    assert result == (True, 'doc', 'ok', None)


def test_transport_connect_retries_are_bounded(monkeypatch):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    calls = []

    @asynccontextmanager
    async def down():
        calls.append('connect')
        raise gateway_client.GatewayClientError('Gateway connection failed') from OSError()
        yield

    monkeypatch.setattr(scheduler_authority, '_CONNECT_RETRY_DELAYS', (0, 0))
    monkeypatch.setattr(gateway_client, 'connect_gateway', down)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect'] * 3
    assert result[0] is False and 'connection failed' in result[3]


def _fail_fast_case(monkeypatch, connect_error):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    calls = []

    @asynccontextmanager
    async def failing():
        calls.append('connect')
        raise connect_error
        yield

    monkeypatch.setattr(scheduler_authority, '_CONNECT_RETRY_DELAYS', (0, 0))
    monkeypatch.setattr(gateway_client, 'connect_gateway', failing)
    return calls


def test_non_transport_connect_error_is_not_retried(monkeypatch):
    from cron.scheduler_authority import run_canonical_job
    from hermes_cli import gateway_client
    calls = _fail_fast_case(monkeypatch, gateway_client.GatewayClientError('protocol mismatch'))
    assert run_canonical_job({'id': 'job'}, execution_id='fire')[0] is False
    assert calls == ['connect']


def test_cancelled_fire_is_not_reconnected(monkeypatch):
    import threading
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    cancel, calls = threading.Event(), []

    @asynccontextmanager
    async def failing_then_cancelled():
        calls.append('connect')
        cancel.set()  # cancelled while the first attempt was failing
        raise gateway_client.GatewayClientError('Gateway connection failed') from TimeoutError()
        yield

    monkeypatch.setattr(scheduler_authority, '_CONNECT_RETRY_DELAYS', (0, 0))
    monkeypatch.setattr(gateway_client, 'connect_gateway', failing_then_cancelled)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire', cancel_event=cancel)
    assert result[0] is False and calls == ['connect']


def test_existing_admission_journal_is_not_reconnected(monkeypatch):
    import pytest
    from cron.scheduler_authority import CronExecutionUnknown, journal_path, run_canonical_job
    from hermes_cli import gateway_client
    error = gateway_client.GatewayClientError('Gateway connection failed')
    error.__cause__ = OSError()
    calls = _fail_fast_case(monkeypatch, error)
    path = journal_path('job', 'fire')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"params": {"job_id": "job", "request_id": "fire", "extra_prompt": null}, "receipt": null}')
    with pytest.raises(CronExecutionUnknown):
        run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect']


def test_permission_error_is_not_retried(monkeypatch):
    from cron.scheduler_authority import run_canonical_job
    calls = _fail_fast_case(monkeypatch, PermissionError('unsafe control socket'))
    assert run_canonical_job({'id': 'job'}, execution_id='fire')[0] is False
    assert calls == ['connect']


def test_handshake_dropped_mid_upgrade_is_retried(monkeypatch):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    from websockets.exceptions import InvalidMessage
    calls = []

    @asynccontextmanager
    async def rejected():
        calls.append('connect')
        raise InvalidMessage('did not receive a valid HTTP response')
        yield

    monkeypatch.setattr(scheduler_authority, '_CONNECT_RETRY_DELAYS', (0,))
    monkeypatch.setattr(gateway_client, 'connect_gateway', rejected)
    assert scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')[0] is False
    assert calls == ['connect', 'connect']
