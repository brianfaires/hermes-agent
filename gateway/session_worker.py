"""Execution-scoped worker operations on the ordinary authenticated authority.

Only explicit local compute registrations are enabled here. A delegated child is reserved by
the owner on its parent's receipt stream (gateway/session_worker_child.py), never registered.
"""
import asyncio
import logging
import os
import time
from dataclasses import asdict

from persistence.authority.vocabulary import admission_fingerprint
from gateway.session_persistence import authority_persistence
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

# A persist past this is logged at WARNING with where its time went; workers wait 20 s before
# warning themselves, so this catches the build-up to a receipt timeout.
_SLOW_PERSIST_S = 5.0

_SCOPE = {'profile_id', 'session_id', 'execution_id', 'generation', 'pid', 'birth', 'secret'}


def _claim(connection, ref, params):
    import psutil
    authority = connection.authority
    if params.get('profile_id') != authority.profile_id or connection.actor.profile_id != authority.profile_id:
        raise AuthorityRefusal('profile_mismatch')
    if not connection.actor.capabilities:
        raise AuthorityRefusal('permission_denied')
    pid, birth = params.get('pid'), params.get('birth')
    secret = params.get('secret')
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or type(birth) not in (int, float) or not isinstance(secret, str) or not 16 <= len(secret) <= 256):
        raise AuthorityRefusal('invalid_params')
    try:
        process = psutil.Process(pid)
        from hermes_cli.process_identity import worker_birth
        if (worker_birth(process) != birth or not process.is_running()
                or process.status() == psutil.STATUS_ZOMBIE
                or process.username() != psutil.Process().username()):
            raise AuthorityRefusal('permission_denied')
    except psutil.Error as exc:
        raise AuthorityRefusal('worker_not_live') from exc
    # Reuse the durable adoption digest as the producer claim. Changing any
    # assignment, principal, profile, PID birth or secret cannot adopt it.
    origin = authority_persistence(authority).worker_executions.claim_origin(
        execution_id=params['execution_id'], session_id=params['session_id'])
    return admission_fingerprint(canonical_target=origin, payload={
        key: params[key] for key in _SCOPE} | {'session_id': origin, 'principal': connection.actor.subject})


def _verify(connection, ref, params, claim):
    workers = authority_persistence(connection.authority).worker_executions
    target = workers.publication_target(
        execution_id=params['execution_id'], session_id=params['session_id'], generation=params['generation'],
        sequence=params.get('sequence', 0), operation=params.get('operation', ''), payload=params.get('payload', {}))
    workers.verify_claim(execution_id=params['execution_id'], session_id=target, generation=params['generation'],
                         adoption_secret=claim)


async def checked_claim(connection, ref, params, *, verify=True):
    """The worker's claim, and unless ``verify=False`` (register) its capability and claim check,
    run off the event loop. Both read state.db (``claim_origin``, ``publication_target``,
    ``verify_claim``) and /proc (psutil): indexed and fast, but under cgroup memory reclaim one read
    blocked the owner loop for 10-200 s, every worker missed its receipt and the shutdown watchdog
    restarted the gateway (2026-12-16/17). #312 moved only the persist write off-loop. Serving is
    rechecked after the hop: a retired authority's epoch still passes the store fence."""
    def check():
        claim = _claim(connection, ref, params)
        if verify:
            if 'worker:adopt' not in connection.actor.capabilities:
                raise AuthorityRefusal('permission_denied')
            _verify(connection, ref, params, claim)
        return claim
    claim = await asyncio.to_thread(check)
    from gateway.session_authorities import require_serving
    require_serving(connection.authority)  # the authority may have retired during the hop
    return claim


async def _persist_timed(authority, params, scope, received):
    """Run the persist off-loop and log where a slow one spent its time: ``verify`` is the
    off-loop claim check (``checked_claim``), ``queue`` the wait for a default-executor thread, ``run`` the write itself
    (state.db lock wait included). Attributes owner-side receipt timeouts (2026-12-09)."""
    queued = time.monotonic()
    started = []
    workers = authority_persistence(authority).worker_executions

    def run():
        started.append(time.monotonic())
        return workers.persist_operation(
            epoch=params['epoch'], **scope, sequence=params['sequence'], operation=params['operation'],
            payload=params['payload'])
    try:
        return await asyncio.to_thread(run)
    finally:
        done = time.monotonic()
        began = started[0] if started else done
        total = done - received
        log = logger.warning if total >= _SLOW_PERSIST_S else logger.debug
        log('worker.persist %s seq=%s execution=%s took %.2fs (verify %.2fs, queue %.2fs, run %.2fs)',
            params['operation'], params['sequence'], params['execution_id'], total,
            queued - received, began - queued, done - began)


async def worker_request(connection, ref, params, *, operation):
    received = time.monotonic()
    from gateway.session_authorities import require_serving
    require_serving(connection.authority)  # adopt/persist would write with the released epoch
    if operation == "persist" and isinstance(params.get("operation"), str) and params["operation"].startswith("delegation."):
        from gateway.session_worker_delegation import worker_delegation_request
        return await worker_delegation_request(connection, ref, params)
    if operation == "persist" and params.get("operation") == "child.reserve":
        from gateway.session_worker_child import worker_child_request
        return await worker_child_request(connection, ref, params)
    extra = {'register': {'kind'}, 'adopt': set(), 'persist': {'epoch', 'sequence', 'operation', 'payload'}}[operation]
    if set(params) != _SCOPE | extra:
        raise AuthorityRefusal('invalid_params')
    claim = await checked_claim(connection, ref, params, verify=operation != 'register')
    authority = connection.authority
    if operation == 'register':
        authority._require_admission_open()
    scope = {key: params[key] for key in ('execution_id', 'session_id', 'generation')}
    if operation == 'register':
        # Only a worker-adoption ticket (what a launched worker carries): an interactive client
        # must not park a 'registered' row that nothing reaps (the FIFO would pause until restart).
        authority.authorize(connection.actor, ref, 'worker:adopt')
        if params['kind'] != 'compute':
            raise AuthorityRefusal('unsupported_producer')
        return asdict(await authority_persistence(authority).aio.worker_executions.register(
            epoch=authority.epoch, **scope, kind='compute', adoption_secret=claim, require_idle=True))
    if operation == 'adopt':
        return asdict(await authority_persistence(authority).aio.worker_executions.adopt(
            epoch=authority.epoch, **scope, adoption_secret=claim))
    result = await _persist_timed(authority, params, scope, received)
    if params['operation'] == 'execution.finish':
        # Queued input parked behind this worker; nothing else would restart its FIFO. The owner
        # lookup reads state.db (compression lineage), so it runs off the loop like the claim.
        owner = await asyncio.to_thread(authority.logical_owner, params['session_id'])
        authority.wake_after_worker(params['session_id'], owner=owner)
    return result
