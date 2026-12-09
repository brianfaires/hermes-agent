"""Owner-side worker.persist timing: a slow persist names where its time went.

Regression context: on 2026-12-09 workers failed on worker.persist receipt timeouts the owner
logged nothing about, so the episodes with no loop stall (09:04, 09:16-17) could not be attributed
to the executor queue or the state.db write.
"""
import asyncio
import logging
import threading
from types import SimpleNamespace

from gateway import session_worker


def _params():
    return {'epoch': 1, 'sequence': 7, 'operation': 'transcript.append', 'payload': {},
            'execution_id': 'exec-1'}


def _authority(monkeypatch, persist):
    workers = SimpleNamespace(persist_operation=persist)
    monkeypatch.setattr(session_worker, 'authority_persistence', lambda authority: SimpleNamespace(
        worker_executions=workers))
    return object()


def test_slow_persist_logs_its_queue_and_run_split(monkeypatch, caplog):
    release = threading.Event()

    def persist(**kwargs):
        release.wait(5)
        return {'value': kwargs['sequence']}
    authority = _authority(monkeypatch, persist)
    monkeypatch.setattr(session_worker, '_SLOW_PERSIST_S', 0.0)

    async def main():
        loop = asyncio.get_running_loop()
        loop.call_later(0.2, release.set)
        return await session_worker._persist_timed(authority, _params(), {'execution_id': 'exec-1'},
                                                   loop.time())
    with caplog.at_level(logging.WARNING, logger=session_worker.__name__):
        assert asyncio.run(main()) == {'value': 7}
    [record] = [r for r in caplog.records if r.name == session_worker.__name__]
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert 'transcript.append seq=7 execution=exec-1' in message
    assert 'queue ' in message and 'run ' in message and 'verify ' in message


def test_a_fast_persist_stays_below_warning(monkeypatch, caplog):
    authority = _authority(monkeypatch, lambda **kwargs: {'value': None})

    async def main():
        return await session_worker._persist_timed(authority, _params(), {'execution_id': 'exec-1'},
                                                   asyncio.get_running_loop().time())
    with caplog.at_level(logging.WARNING, logger=session_worker.__name__):
        asyncio.run(main())
    assert not [r for r in caplog.records if r.name == session_worker.__name__]
