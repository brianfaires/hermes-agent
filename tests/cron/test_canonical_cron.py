"""Agent cron must enter the owner before importing any agent-side storage."""
import asyncio
from contextlib import asynccontextmanager
from itertools import pairwise

import pytest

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


class _FakeClock:
    """Fake monotonic time for the connect-retry wait: ``asyncio.sleep`` advances it instantly.
    ``owner_state``: what gateway discovery reports for this home before a retry."""

    def __init__(self, monkeypatch, on_sleep=None, owner_state='ready'):
        import time
        from types import SimpleNamespace
        from cron import gateway_connect_retry
        from hermes_cli import gateway_runtime
        self.now, self.on_sleep, real_sleep = 0.0, on_sleep, asyncio.sleep
        self.owner_state, self.discovered = owner_state, []

        def discover(home, **_kw):
            self.discovered.append(home)
            return SimpleNamespace(state=self.owner_state)

        monkeypatch.setattr(gateway_runtime, 'discover_gateway_endpoint', discover)

        async def sleep(seconds, *args, **kwargs):
            self.now += seconds
            if self.on_sleep is not None:
                self.on_sleep(self.now)
            await real_sleep(0)

        monkeypatch.setattr(asyncio, 'sleep', sleep)
        monkeypatch.setattr(gateway_connect_retry, 'time', type(time)('fake_time'))
        gateway_connect_retry.time.monotonic = lambda: self.now


def _caused(exc, cause):
    exc.__cause__ = cause
    return exc


def _connect_failures(monkeypatch, clock, failures, error=None):
    """``connect_gateway`` failing in transport *failures* times, then a peer that completes."""
    from hermes_cli import gateway_client
    calls, connects = [], []

    class Peer:
        async def rpc(self, method, **params):
            calls.append(method)
            return {'status': 'terminal', 'result': [True, 'doc', 'ok', None]} if method == 'cron.status' else {}

    @asynccontextmanager
    async def flaky():
        calls.append('connect')
        connects.append(clock.now)
        if len(connects) <= failures:
            if error is not None:
                raise error
            raise gateway_client.GatewayClientError('Gateway connection failed') from TimeoutError()
        yield Peer()

    monkeypatch.setattr(gateway_client, 'connect_gateway', flaky)
    return calls, connects


def test_transport_connect_failure_is_retried_on_the_10_30_60_schedule(monkeypatch):
    """A saturated host misses the WebSocket open timeout: nothing was submitted, so the fire
    reconnects after 10 s, 30 s and 60 s (each jittered x0.5-1.5) and then submits once."""
    import random
    from cron import scheduler_authority
    clock = _FakeClock(monkeypatch)
    jitter = []
    monkeypatch.setattr(random, 'uniform', lambda a, b: jitter.append((a, b)) or 1.0)
    calls, connects = _connect_failures(monkeypatch, clock, failures=3)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')
    assert result == (True, 'doc', 'ok', None)
    assert calls == ['connect'] * 4 + ['cron.submit', 'cron.status']
    assert [round(b - a) for a, b in pairwise(connects)] == [10, 30, 60]
    assert jitter == [(0.5, 1.5)] * 3


def test_retry_waits_are_jittered(monkeypatch):
    import random
    from cron import scheduler_authority
    clock = _FakeClock(monkeypatch)
    monkeypatch.setattr(random, 'uniform', lambda a, b: a)  # the earliest a burst's retry may land
    _calls, connects = _connect_failures(monkeypatch, clock, failures=2)
    assert scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')[0] is True
    assert [round(b - a) for a, b in pairwise(connects)] == [5, 15]


def test_transport_connect_retries_are_bounded(monkeypatch):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    clock = _FakeClock(monkeypatch)
    error = _caused(gateway_client.GatewayClientError('Gateway connection failed'), OSError())
    calls, _connects = _connect_failures(monkeypatch, clock, failures=99, error=error)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect'] * 4
    assert result[0] is False and 'connection failed' in result[3]


@pytest.mark.parametrize('error', [
    pytest.param(lambda gc: gc.GatewayUnavailableError('Gateway starting: deadline', 'starting', 'deadline'),
                 id='gateway-still-starting'),
    pytest.param(lambda gc: gc.GatewayControlInterrupted('Gateway bootstrap timed out'),
                 id='bootstrap-timeout'),
    pytest.param(lambda gc: ConnectionRefusedError('control socket refused'), id='oserror'),
])
def test_pre_submit_transport_shapes_are_retried(monkeypatch, error):
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    clock = _FakeClock(monkeypatch)
    calls, _connects = _connect_failures(monkeypatch, clock, failures=1, error=error(gateway_client))
    assert scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')[0] is True
    assert calls[:2] == ['connect', 'connect']


def test_a_retry_never_runs_the_gate_scripts_twice(monkeypatch):
    """A gate script may have side effects: once it ran, a lost connection fails the fire."""
    from cron import scheduler_authority
    from hermes_cli import gateway_client
    clock, gates, connects = _FakeClock(monkeypatch), [], []

    class Peer:
        async def rpc(self, method, **params):
            marker = scheduler_authority.journal_path('job', 'fire').with_suffix('.pregate')
            return {'status': 'missing', 'consumes_prepared': marker.read_text(encoding='utf-8')}

    @asynccontextmanager
    async def connected():
        connects.append(clock.now)
        yield Peer()

    def pregate():
        gates.append(1)
        raise OSError('gate script transport')

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire', pregate=pregate)
    assert result[0] is False and (len(gates), len(connects)) == (1, 1)


def _fail_fast_case(monkeypatch, connect_error):
    from hermes_cli import gateway_client
    calls = []

    @asynccontextmanager
    async def failing():
        calls.append('connect')
        raise connect_error
        yield

    _FakeClock(monkeypatch)
    monkeypatch.setattr(gateway_client, 'connect_gateway', failing)
    return calls


@pytest.mark.parametrize('error', [
    pytest.param(lambda gc: gc.GatewayClientError('protocol mismatch'), id='protocol'),
    pytest.param(lambda gc: gc.GatewayUnavailableError('Gateway draining: update', 'draining', 'update'),
                 id='draining'),
    pytest.param(lambda gc: PermissionError('unsafe control socket'), id='permission'),
])
def test_non_transport_connect_error_is_not_retried(monkeypatch, error):
    from cron.scheduler_authority import run_canonical_job
    from hermes_cli import gateway_client
    calls = _fail_fast_case(monkeypatch, error(gateway_client))
    assert run_canonical_job({'id': 'job'}, execution_id='fire')[0] is False
    assert calls == ['connect']


def test_permission_error_cause_is_not_retried(monkeypatch):
    from cron.scheduler_authority import run_canonical_job
    from hermes_cli import gateway_client
    error = _caused(gateway_client.GatewayClientError('Gateway connection failed'), PermissionError('unsafe'))
    calls = _fail_fast_case(monkeypatch, error)
    assert run_canonical_job({'id': 'job'}, execution_id='fire')[0] is False
    assert calls == ['connect']


def test_a_retry_never_starts_a_gateway(monkeypatch):
    """Only the first connect may ensure (start) a gateway. A headless crontab tick passed its gate
    on a ready owner; if that owner is gone when a retry comes due, reconnecting would spawn an
    unmanaged daemon (cron/scheduler_gateway_gate.py), so the fire fails with the connect error."""
    from cron import scheduler_authority
    clock = _FakeClock(monkeypatch, owner_state='absent')
    calls, _connects = _connect_failures(monkeypatch, clock, failures=99)
    result = scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')
    assert result[0] is False and 'connection failed' in result[3]
    assert calls == ['connect'] and len(clock.discovered) == 1


def test_a_gateway_still_starting_is_retried(monkeypatch):
    from cron import scheduler_authority
    clock = _FakeClock(monkeypatch, owner_state='starting')
    calls, _connects = _connect_failures(monkeypatch, clock, failures=1)
    assert scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')[0] is True
    assert calls[:2] == ['connect', 'connect']


def test_cancelled_fire_is_not_reconnected(monkeypatch):
    import threading
    from cron.scheduler_authority import run_canonical_job
    from hermes_cli import gateway_client
    cancel, calls = threading.Event(), []

    @asynccontextmanager
    async def failing_then_cancelled():
        calls.append('connect')
        cancel.set()  # cancelled while the first attempt was failing
        raise gateway_client.GatewayClientError('Gateway connection failed') from TimeoutError()
        yield

    _FakeClock(monkeypatch)
    monkeypatch.setattr(gateway_client, 'connect_gateway', failing_then_cancelled)
    result = run_canonical_job({'id': 'job'}, execution_id='fire', cancel_event=cancel)
    assert result[0] is False and 'cancelled before submit' in result[3]
    assert calls == ['connect']


def test_cancel_during_the_retry_wait_stops_it(monkeypatch):
    """A stop landing 3 s into the 10 s wait ends the fire there, without another connect."""
    import random
    import threading
    from cron.scheduler_authority import run_canonical_job
    cancel = threading.Event()
    monkeypatch.setattr(random, 'uniform', lambda a, b: 1.0)
    clock = _FakeClock(monkeypatch, on_sleep=lambda now: now >= 3 and cancel.set())
    calls, _connects = _connect_failures(monkeypatch, clock, failures=99)
    result = run_canonical_job({'id': 'job'}, execution_id='fire', cancel_event=cancel)
    assert result[0] is False and 'cancelled before submit' in result[3]
    assert calls == ['connect'] and clock.now < 5


def test_transport_loss_after_submit_is_never_reconnected(monkeypatch):
    """Once submit went out the owner may have admitted the fire: a transport failure then is an
    unverified execution for receipt recovery, never a second connect that could double-run."""
    from cron.scheduler_authority import CronExecutionUnknown, run_canonical_job
    from hermes_cli import gateway_client
    calls = []

    class Peer:
        async def rpc(self, method, **params):
            calls.append(method)
            raise OSError('connection reset')

    @asynccontextmanager
    async def connected():
        calls.append('connect')
        try:
            yield Peer()
        except OSError as exc:  # connect_gateway's own wrapping of a transport failure
            raise gateway_client.GatewayClientError('Gateway connection failed') from exc

    _FakeClock(monkeypatch)
    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    with pytest.raises(CronExecutionUnknown):
        run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect', 'cron.submit']


def test_existing_admission_journal_is_not_reconnected(monkeypatch):
    from cron.scheduler_authority import CronExecutionUnknown, journal_path, run_canonical_job
    from hermes_cli import gateway_client
    error = _caused(gateway_client.GatewayClientError('Gateway connection failed'), OSError())
    calls = _fail_fast_case(monkeypatch, error)
    path = journal_path('job', 'fire')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"params": {"job_id": "job", "request_id": "fire", "extra_prompt": null}, "receipt": null}')
    with pytest.raises(CronExecutionUnknown):
        run_canonical_job({'id': 'job'}, execution_id='fire')
    assert calls == ['connect']


def test_handshake_dropped_mid_upgrade_is_retried(monkeypatch):
    from cron import scheduler_authority
    from websockets.exceptions import InvalidMessage
    clock = _FakeClock(monkeypatch)
    calls, _connects = _connect_failures(
        monkeypatch, clock, failures=1, error=InvalidMessage('did not receive a valid HTTP response'))
    assert scheduler_authority.run_canonical_job({'id': 'job'}, execution_id='fire')[0] is True
    assert calls[:2] == ['connect', 'connect']
