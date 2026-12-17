"""worker.persist / adopt / register: the claim's state.db and /proc reads never run on the owner loop.

Regression context: on 2026-12-16/17 the gateway's stall dumps showed the loop thread inside
``worker_claim_origin`` (via ``_claim`` <- ``worker_request`` <- ``worker_persist``) for 10-200 s
under cgroup memory reclaim. Every worker's persist missed its 20 s receipt ("execution unknown;
retained by owner") and the shutdown watchdog restarted the gateway. #312 had moved only the persist
write off-loop; the claim and verify reads stayed on it.
"""
import asyncio
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from gateway import session_worker
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def live_worker():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        import psutil
        from hermes_cli.process_identity import worker_birth
        yield child.pid, worker_birth(psutil.Process(child.pid))
    finally:
        child.kill()
        child.wait()


def _connection():
    authority = SimpleNamespace(profile_id='p')
    return SimpleNamespace(authority=authority, actor=SimpleNamespace(
        profile_id='p', capabilities={'worker:adopt'}, subject='uid:1'))


def _params(pid, birth, operation):
    return {'profile_id': 'p', 'session_id': 's', 'execution_id': 'x', 'generation': 1, 'pid': pid,
            'birth': birth, 'secret': 's' * 32, 'epoch': 1, 'sequence': 3, 'operation': operation,
            'payload': {}}


def _stall_store(monkeypatch):
    """A store whose claim read blocks until released, like the stalled state.db read did."""
    release = threading.Event()
    seen = {}

    def claim_origin(**kwargs):
        seen['claim_thread'] = threading.get_ident()
        assert release.wait(10), 'test never released the stalled read'
        return 's'

    def verify_claim(**kwargs):
        seen['verify_thread'] = threading.get_ident()
        raise AuthorityRefusal('permission_denied')  # ends the request once both reads ran
    workers = SimpleNamespace(claim_origin=claim_origin, verify_claim=verify_claim,
                              publication_target=lambda **kwargs: 's')
    store = SimpleNamespace(worker_executions=workers)
    monkeypatch.setattr(session_worker, 'authority_persistence', lambda authority: store)
    monkeypatch.setattr('gateway.session_authorities.require_serving', lambda authority: None)
    return release, seen


@pytest.mark.parametrize('operation', ['transcript.append', 'delegation.dispatch', 'child.reserve'])
def test_a_stalled_claim_read_leaves_the_owner_loop_running(monkeypatch, live_worker, operation):
    release, seen = _stall_store(monkeypatch)
    pid, birth = live_worker

    async def main():
        loop_thread = threading.get_ident()
        request = asyncio.ensure_future(session_worker.worker_request(
            _connection(), SimpleNamespace(session_id='s'), _params(pid, birth, operation), operation='persist'))
        ticks = 0
        for _ in range(20):  # the loop keeps serving other work while the read is stuck
            await asyncio.sleep(0.01)
            ticks += 1
        assert not request.done() and 'claim_thread' in seen
        release.set()
        with pytest.raises(AuthorityRefusal):
            await request
        return loop_thread, ticks
    loop_thread, ticks = asyncio.run(main())
    assert ticks == 20
    assert seen['claim_thread'] != loop_thread
    assert seen['verify_thread'] != loop_thread


@pytest.mark.parametrize('operation', ['transcript.append', 'delegation.dispatch', 'child.reserve'])
def test_retirement_during_the_claim_hop_refuses_before_writing(monkeypatch, live_worker, operation):
    release, _seen = _stall_store(monkeypatch)
    release.set()
    workers = session_worker.authority_persistence(None).worker_executions
    workers.verify_claim = lambda **kwargs: None
    calls = []

    def require_serving(authority):
        calls.append(authority)
        if len(calls) > 1:  # serving at dispatch, retired once the off-loop claim returns
            raise AuthorityRefusal('runtime_retired')
    monkeypatch.setattr('gateway.session_authorities.require_serving', require_serving)
    pid, birth = live_worker
    with pytest.raises(AuthorityRefusal) as refused:
        asyncio.run(session_worker.worker_request(_connection(), SimpleNamespace(session_id='s'),
                                                  _params(pid, birth, operation), operation='persist'))
    assert refused.value.reason == 'runtime_retired' and len(calls) == 2


def test_the_finish_wake_resolves_its_owner_off_the_loop(monkeypatch, live_worker):
    """execution.finish wakes the parked FIFO; its logical-owner lookup reads state.db too."""
    release, seen = _stall_store(monkeypatch)
    release.set()
    workers = session_worker.authority_persistence(None).worker_executions
    workers.verify_claim = lambda **kwargs: None
    workers.persist_operation = lambda **kwargs: {'value': kwargs['sequence']}
    lookup = threading.Event()
    woken = []
    connection = _connection()

    def logical_owner(session_id):
        seen['owner_thread'] = threading.get_ident()
        assert lookup.wait(10), 'test never released the stalled lineage read'
        return 'root'
    connection.authority.logical_owner = logical_owner
    connection.authority.wake_after_worker = lambda session_id, owner=None: woken.append((session_id, owner))
    pid, birth = live_worker

    async def main():
        request = asyncio.ensure_future(session_worker.worker_request(
            connection, SimpleNamespace(session_id='s'), _params(pid, birth, 'execution.finish'),
            operation='persist'))
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert not request.done() and 'owner_thread' in seen
        lookup.set()
        return threading.get_ident(), await request
    loop_thread, result = asyncio.run(main())
    assert result == {'value': 3}
    assert seen['owner_thread'] != loop_thread
    assert woken == [('s', 'root')]


def test_register_claims_off_loop_without_verifying(monkeypatch, live_worker):
    release, seen = _stall_store(monkeypatch)
    release.set()
    pid, birth = live_worker
    params = {key: value for key, value in _params(pid, birth, '').items()
              if key not in ('epoch', 'sequence', 'operation', 'payload')} | {'kind': 'compute'}

    def closed():
        raise AuthorityRefusal('admission_closed')
    connection = _connection()
    connection.authority._require_admission_open = closed

    async def main():
        with pytest.raises(AuthorityRefusal) as refused:
            await session_worker.worker_request(connection, SimpleNamespace(session_id='s'), params,
                                                operation='register')
        return threading.get_ident(), refused.value.reason
    loop_thread, reason = asyncio.run(main())
    assert reason == 'admission_closed'  # the claim passed; register never runs verify_claim
    assert seen['claim_thread'] != loop_thread and 'verify_thread' not in seen


def test_a_worker_without_adopt_is_refused_before_verify(monkeypatch, live_worker):
    release, seen = _stall_store(monkeypatch)
    release.set()
    connection = _connection()
    connection.actor.capabilities = {'worker:register'}
    pid, birth = live_worker
    with pytest.raises(AuthorityRefusal) as refused:
        asyncio.run(session_worker.worker_request(connection, SimpleNamespace(session_id='s'),
                                                  _params(pid, birth, 'transcript.append'), operation='persist'))
    assert refused.value.reason == 'permission_denied' and 'verify_thread' not in seen
