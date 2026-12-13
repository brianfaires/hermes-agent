"""Fixture-only integration against the frozen spoken-summary candidate.

Model, synthesis and transport boundaries are synthetic. Handler, local worker,
runtime carrier, session storage, result capture and final ledger are production code.
"""

import asyncio
import contextvars
import functools
import json
import os
import sys
import threading
import time
import traceback
import uuid
from asyncio import base_events, futures
from collections import deque
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig, StreamingConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session_results import execution_result
from gateway.voice_summary import current_summary_turn


_diagnostic_owner = contextvars.ContextVar('summary_fixture_owner', default=None)


def wakeup_error_fields(error):
    """Only called inside a recorder boundary, never the original-call classifier."""
    number = getattr(error, 'errno', None)
    return type(error).__name__, number if type(number) is int else None


def wakeup_fd_fields(obj):
    try:
        value = obj.fileno() if obj is not None else None
        return id(obj), type(obj).__name__, value if type(value) is int else None, 'sampled', None
    except BaseException as error:
        kind, number = wakeup_error_fields(error)
        return id(obj), type(obj).__name__, None, kind, number


def wakeup_send_provenance(owner):
    """Bounded named-field comparisons; return scalars, never frames or callbacks."""
    frame = sys._getframe(1)
    writes, calls, helpers = [], [], []
    try:
        for position in range(8):
            if frame is None:
                break
            if frame.f_code is asyncio.SelectorEventLoop._write_to_self.__code__:
                writes.append((position, frame))
            if frame.f_code is asyncio.BaseEventLoop.call_soon_threadsafe.__code__:
                calls.append((position, frame))
            if frame.f_code is asyncio.BaseEventLoop._do_shutdown.__code__:
                helpers.append((position, frame))
            frame = frame.f_back
        if len(writes) != 1 or len(calls) != 1:
            return ('unknown', None, None, False)
        write_position, write = writes[0]
        call_position, call = calls[0]
        if (write_position >= call_position or write.f_locals.get('self') is not owner.loop
                or write.f_locals.get('csock') is not owner.proxy
                or call.f_locals.get('self') is not owner.loop):
            return ('unknown', None, None, False)
        callback, args = call.f_locals.get('callback'), call.f_locals.get('args')
        handle = call.f_locals.get('handle')
        matched = (handle is not None and handle._loop is owner.loop
                   and handle._callback is callback and handle._args is args)
        if not matched:
            return ('unknown', None, id(handle), False)
        if len(helpers) == 1:
            helper_position, helper = helpers[0]
            future = helper.f_locals.get('future')
            if (call_position < helper_position and helper.f_locals.get('self') is owner.loop
                    and type(future) is asyncio.Future and future.get_loop() is owner.loop):
                if callback is futures._set_result_unless_cancelled and args and args[0] is future:
                    return ('shutdown-H-normal', id(future), id(handle), True)
                if (getattr(callback, '__self__', None) is future
                        and callback == future.set_exception):
                    return ('shutdown-H-exception', id(future), id(handle), True)
            return ('unknown', None, id(handle), True)
        if helpers:
            return ('unknown', None, id(handle), True)
        if id(callback) == owner.observer_id and id(getattr(callback, '__code__', None)) == owner.observer_code:
            return ('existing-observer', None, id(handle), True)
        return ('other', None, id(handle), True)
    finally:
        # Frame references must not pin the helper/F or its exception after this call.
        frame = None
        writes.clear()
        calls.clear()
        helpers.clear()


class WakeupRecords:
    """Lossy primitive-only ring; producers never use the diagnostic file/lock."""

    def __init__(self, loop, runner_id, original, observer):
        self.loop, self.runner_id, self.original = loop, runner_id, original
        self.observer_id, self.observer_code = id(observer), id(observer.__code__)
        self.rows = deque(maxlen=1024)
        self.operations, self.attempts = count(), count()
        self.loss_possible = False
        self.proxy = None

    def emit(self, operation, phase, provenance=(), result=None, error=None, detail=()):
        try:
            attempt = next(self.attempts)
            begin = time.monotonic_ns()
            original_fd = wakeup_fd_fields(self.original)
            peer_fd = wakeup_fd_fields(self.loop._ssock)
            failure = wakeup_error_fields(error) if error is not None else (None, None)
            outcome = result if type(result) in (int, bool, type(None)) else 'unknown-result-type'
            row = (
                ('schema', 1), ('attachment', id(self)), ('operation', operation),
                ('attempt', attempt), ('phase', phase), ('thread', threading.get_ident()),
                ('begin_ns', begin), ('end_ns', time.monotonic_ns()),
                ('runner', self.runner_id), ('loop', id(self.loop)),
                ('proxy', id(self.proxy)), ('original', id(self.original)),
                ('current_csock', id(self.loop._csock)), ('proxy_current', self.loop._csock is self.proxy),
                ('original_fd', original_fd), ('peer_fd', peer_fd),
                ('provenance', provenance), ('result', outcome), ('error', failure),
                ('detail', detail), ('non_atomic', True),
            )
            if len(self.rows) == self.rows.maxlen:
                self.loss_possible = True
            self.rows.append(row)
        except BaseException:
            self.loss_possible = True

    def begin(self, operation):
        identifier, provenance = None, ('unknown', None, None, False)
        try:
            identifier = next(self.operations)
        except BaseException:
            self.loss_possible = True
        try:
            if operation == 'send':
                provenance = wakeup_send_provenance(self)
        except BaseException:
            self.loss_possible = True
        self.emit(identifier, operation + '-entered', provenance)
        return identifier, provenance

    def sample(self, phase, frames=None):
        """Full selector detail belongs only to attach/daemon/module-owner samples."""
        try:
            selector = self.loop._selector
            poll = getattr(selector, '_selector', None)
            reader_fd = wakeup_fd_fields(self.loop._ssock)
            key = None
            if selector is not None and type(reader_fd[2]) is int and reader_fd[2] >= 0:
                try:
                    key = selector.get_key(reader_fd[2])
                except KeyError:
                    pass
            registration = ()
            if key is not None:
                reader, writer = key.data
                registration = (key.fd, key.events, id(key.fileobj), id(reader), id(writer))
            closing = []
            frame = frames.get(threading.main_thread().ident) if frames is not None else None
            try:
                for _ in range(128):
                    if frame is None:
                        break
                    if frame.f_code is asyncio.Runner.close.__code__:
                        runner = frame.f_locals.get('self')
                        closing.append((id(runner), id(runner._loop),
                                        id(runner) == self.runner_id and runner._loop is self.loop))
                    frame = frame.f_back
            finally:
                frame = None
            coverage = 'unknown'
            if len(closing) == 1:
                coverage = 'match' if closing[0][2] else 'mismatch'
            detail = (id(selector), type(selector).__name__, wakeup_fd_fields(poll),
                      registration, tuple(closing), coverage, self.loop.is_closed(),
                      self.loop._csock is None, 'historical-kernel-lifetime-unknown')
            self.emit(None, phase, detail=detail)
        except BaseException:
            self.loss_possible = True

    def drain(self, diagnostics):
        try:
            rows = tuple(self.rows.copy())
            attempts = {dict(row)['attempt'] for row in rows}
            low, high = (min(attempts), max(attempts)) if attempts else (None, None)
            gap_hint = high - low + 1 - len(attempts) if attempts else 0
            diagnostics.record(f'wakeup-drain attachment={id(self)} capacity=1024 '
                               f'count={len(rows)} loss_possible={self.loss_possible} '
                               f'attempt_low={low} attempt_high={high} sequence_gap_hint={gap_hint} '
                               'complete=False ordered=False')
            for row in rows:
                diagnostics.record(f'wakeup-row={row!r}')
        except BaseException:
            self.loss_possible = True


class WakeupSocket:
    """Forward to the saved original socket; no destructor or independent fd ownership."""

    def __init__(self, original, records):
        self._send, self._close = original.send, original.close
        self._detach, self._fileno = original.detach, original.fileno
        self.records = records

    def _call(self, original, operation, args, kwargs):
        identifier, provenance = None, ()
        try:
            identifier, provenance = self.records.begin(operation)
        except BaseException:
            pass  # Recorder failure must not bypass the original operation.
        try:
            result = original(*args, **kwargs)
        except BaseException as error:
            try:
                self.records.emit(identifier, operation + '-error', provenance, error=error)
            except BaseException:
                pass
            raise
        try:
            self.records.emit(identifier, operation + '-returned', provenance, result=result)
        except BaseException:
            pass
        return result

    def send(self, *args, **kwargs):
        return self._call(self._send, 'send', args, kwargs)

    def close(self, *args, **kwargs):
        return self._call(self._close, 'close', args, kwargs)

    def detach(self, *args, **kwargs):
        return self._call(self._detach, 'detach', args, kwargs)

    def fileno(self, *args, **kwargs):
        return self._fileno(*args, **kwargs)


def wakeup_runner_id(loop):
    frame = sys._getframe(1)
    runners = []
    try:
        for _ in range(128):
            if frame is None:
                break
            if frame.f_code is asyncio.Runner.run.__code__:
                runner = frame.f_locals.get('self')
                runners.append((id(runner), runner._loop is loop))
            frame = frame.f_back
        if frame is None and len(runners) == 1 and runners[0][1]:
            return runners[0][0]
        return None
    finally:
        frame = None


def attach_wakeup_observation(diagnostics, loop, observer):
    records = None
    published = False
    stage = 'loop-state'
    try:
        if (threading.get_ident() != threading.main_thread().ident
                or asyncio.get_running_loop() is not loop or not loop.is_running()
                or loop.is_closed() or loop._executor_shutdown_called):
            raise ValueError('unsupported-loop-state')
        stage = 'runner-binding'
        runner_id = wakeup_runner_id(loop)
        if runner_id is None:
            raise ValueError('runner-binding-unavailable')
        stage = 'socket-methods'
        original = loop._csock
        socket_class = sys.modules['socket'].socket
        if type(original) is not socket_class:
            raise ValueError('unsupported-write-socket')
        for name in ('send', 'close', 'detach', 'fileno'):
            bound = getattr(original, name)
            expected = getattr(socket_class, name).__get__(original, socket_class)
            if getattr(bound, '__self__', None) is not original or bound != expected:
                raise ValueError('unsupported-socket-method')
        stage = 'loop-methods'
        for name in ('_write_to_self', 'call_soon_threadsafe', '_do_shutdown'):
            actual = getattr(loop, name)
            if (getattr(actual, '__self__', None) is not loop
                    or getattr(actual, '__func__', None) is not getattr(asyncio.SelectorEventLoop, name)):
                raise ValueError('unsupported-loop-method')
        stage = 'allocation'
        records = WakeupRecords(loop, runner_id, original, observer)
        proxy = WakeupSocket(original, records)
        records.proxy = proxy
        records.sample('attach-before')
        stage = 'publication'
        if loop._csock is not original or loop._executor_shutdown_called or loop.is_closed():
            raise ValueError('attachment-owner-changed')
        loop._csock = proxy
        published = True
        records.emit(None, 'attached')
    except BaseException as error:
        # Fixed metadata only; attachment failure never becomes a fixture assertion.
        try:
            diagnostics.record(f'wakeup-attachment-unavailable stage={stage} type={type(error).__name__} '
                               f'published={records is not None and loop._csock is records.proxy}')
        except BaseException:
            pass
    # Do not pin an uninstalled original solely because a preparatory observation failed.
    if published or (records is not None and records.proxy is not None and loop._csock is records.proxy):
        return records
    return None


def record_shutdown_future(diagnostics, label, future):
    if future is not None:
        diagnostics.record(f'{label} id={id(future)} loop={id(future.get_loop())} '
                           f'done={future.done()} cancelled={future.cancelled()}')


def closing_loop_snapshot(diagnostics, frames):
    """Read only named shutdown fields from exact stdlib code identities, never dump locals."""
    frame = frames.get(threading.main_thread().ident)
    closing = None
    for _ in range(128):
        if frame is None:
            break
        if frame.f_code is asyncio.Runner.close.__code__:
            runner = frame.f_locals.get('self')
            closing = runner._loop
            diagnostics.record(f'closing-runner={id(runner)} actual-loop={id(closing)} line={frame.f_lineno}')
            break
        frame = frame.f_back
    if closing is None:
        diagnostics.record('closing-runner-not-on-main-stack')
        return None
    executor = closing._default_executor
    diagnostics.record(f'closing-loop={id(closing)} closed={closing.is_closed()} '
                       f'running={closing.is_running()} executor-shutdown-called={closing._executor_shutdown_called} '
                       f'default-executor={id(executor)}')
    if executor is not None:
        diagnostics.record(f'default-executor-shutdown={executor._shutdown}')
        for thread in tuple(executor._threads.copy())[:64]:
            diagnostics.record(f'default-executor-thread={thread.ident} alive={thread.is_alive()} daemon={thread.daemon}')
    for thread_id, frame in tuple(frames.items())[:64]:
        for _ in range(64):
            if frame is None:
                break
            if frame.f_code is asyncio.BaseEventLoop._do_shutdown.__code__:
                owner = frame.f_locals.get('self')
                diagnostics.record(f'shutdown-helper-thread={thread_id} loop={id(owner)} actual={owner is closing}')
                record_shutdown_future(diagnostics, 'helper-completion-future', frame.f_locals.get('future'))
            frame = frame.f_back
    return closing


def completion_callback_snapshot(diagnostics, label, callback, args, task, future, observer):
    """Compare identities without formatting callback arguments or captured context."""
    owner = getattr(callback, '__self__', None)
    function = getattr(callback, '__func__', callback)
    first = args[0] if args else None
    diagnostics.record(
        f'{label} callback={id(callback)} type={type(callback).__name__} '
        f'name={getattr(callback, "__name__", None)} '
        f'owner={id(owner)} code={id(getattr(function, "__code__", None))} '
        f'completion={future is not None and callback is futures._set_result_unless_cancelled and first is future} '
        f'future-bound={future is not None and owner is future} '
        f'task-bound={task is not None and owner is task} '
        f'stop={task is not None and callback is base_events._run_until_complete_cb and first is task} '
        f'observer={callback is observer}')


def completion_handle_snapshot(diagnostics, label, handle, loop, task, future, observer):
    diagnostics.record(f'{label} handle={id(handle)} type={type(handle).__name__} '
                       f'cancelled={handle.cancelled()} loop-match={handle._loop is loop}')
    completion_callback_snapshot(diagnostics, label, handle._callback, handle._args,
                                 task, future, observer)


def shutdown_task_from_frame(diagnostics, frames, loop):
    frame = frames.get(threading.main_thread().ident)
    for _ in range(128):
        if frame is None:
            break
        if (frame.f_code is asyncio.BaseEventLoop.run_until_complete.__code__
                and frame.f_locals.get('self') is loop):
            task = frame.f_locals.get('future')
            diagnostics.record(f'direct-run-until-complete code={id(frame.f_code)} '
                               f'line={frame.f_lineno} future={id(task)} type={type(task).__name__}')
            return task if isinstance(task, asyncio.Task) else None
        frame = frame.f_back
    diagnostics.record('direct-run-until-complete-task-unavailable')
    return None


def shutdown_locals_from_task(diagnostics, task):
    if task is None:
        return None, None
    awaited = task.get_coro()
    for _ in range(16):
        frame = getattr(awaited, 'cr_frame', None) or getattr(awaited, 'gi_frame', None)
        if frame is not None and frame.f_code is asyncio.BaseEventLoop.shutdown_default_executor.__code__:
            # These named locals survive H's exit; no helper-stack/callback delivery is needed.
            future, helper = frame.f_locals.get('future'), frame.f_locals.get('thread')
            diagnostics.record(f'direct-shutdown-frame code={id(frame.f_code)} line={frame.f_lineno} '
                               f'future-type={type(future).__name__} helper-type={type(helper).__name__}')
            return future, helper
        awaited = getattr(awaited, 'cr_await', None) or getattr(awaited, 'gi_yieldfrom', None)
        if awaited is None:
            break
    diagnostics.record('direct-shutdown-frame-unavailable')
    return None, None


def completion_loop_snapshot(diagnostics, loop, task, future, observer):
    # Copies are observational: nothing is removed from, appended to, or run on the loop.
    ready, scheduled = loop._ready.copy(), loop._scheduled[:]
    diagnostics.record(f'direct-queues ready={len(ready)} scheduled={len(scheduled)} '
                       f'stopping={loop._stopping} timer-cancelled-count={loop._timer_cancelled_count} '
                       'handle-limit=64')
    for index, handle in enumerate(list(ready)[:64]):
        completion_handle_snapshot(diagnostics, f'ready[{index}]', handle, loop, task, future, observer)
    for index, handle in enumerate(scheduled[:64]):
        diagnostics.record(f'timer[{index}] when={handle._when} scheduled={handle._scheduled}')
        completion_handle_snapshot(diagnostics, f'timer[{index}]', handle, loop, task, future, observer)
    for name in ('run_until_complete', 'shutdown_default_executor', '_do_shutdown',
                 'call_soon_threadsafe', '_write_to_self', '_read_from_self', '_run_once',
                 'stop', 'create_future', 'run_in_executor'):
        actual = getattr(loop, name)
        function = getattr(actual, '__func__', actual)
        expected = getattr(asyncio.SelectorEventLoop, name)
        diagnostics.record(f'direct-method={name} function={id(function)} '
                           f'code={id(getattr(function, "__code__", None))} '
                           f'expected-code={id(getattr(expected, "__code__", None))} '
                           f'function-match={function is expected} owner-match={getattr(actual, "__self__", None) is loop}')
    selector = loop._selector
    diagnostics.record(f'direct-selector={id(selector)} type={type(selector).__name__}')
    if selector is not None:
        method = selector.select
        function = getattr(method, '__func__', method)
        diagnostics.record(f'direct-selector-select function={id(function)} '
                           f'code={id(getattr(function, "__code__", None))} '
                           f'owner-match={getattr(method, "__self__", None) is selector}')
    for name in ('_ssock', '_csock'):
        sock = getattr(loop, name)
        fd = sock.fileno() if sock is not None else None
        diagnostics.record(f'direct-pipe={name} socket={id(sock)} type={type(sock).__name__} fd={fd}')
        key = None
        if selector is not None and fd is not None and fd >= 0:
            try:
                key = selector.get_key(fd)
            except KeyError:
                pass  # Absence is an observed registration state, including concurrent close.
        diagnostics.record(f'direct-registration={name} present={key is not None}')
        if key is not None:
            diagnostics.record(f'direct-registration={name} fd={key.fd} events={key.events} '
                               f'fileobj={id(key.fileobj)} fileobj-is-socket={key.fileobj is sock}')
            for index, handle in enumerate(key.data):
                if handle is not None:
                    callback = handle._callback
                    diagnostics.record(f'direct-pipe-handle={index} read-self='
                                       f'{getattr(callback, "__func__", None) is asyncio.SelectorEventLoop._read_from_self and getattr(callback, "__self__", None) is loop}')
                    completion_handle_snapshot(diagnostics, f'pipe-{name}[{index}]', handle,
                                               loop, task, future, observer)


def selector_poll_identity(diagnostics, label, selector, selector_class):
    poll = getattr(selector, '_selector', None)
    fd, fd_state = None, 'unknown-poll-type'
    if type(poll) is selector_class._selector_cls:
        try:
            fd = poll.fileno()
            fd_state = 'observed'
        except (OSError, ValueError) as exc:
            fd_state = type(exc).__name__
    method = getattr(type(selector), 'select', None)
    diagnostics.record(f'{label} selector={id(selector)} type={type(selector).__name__} '
                       f'select-code={id(getattr(method, "__code__", None))} '
                       f'poll={id(poll)} poll-type={type(poll).__name__} fd={fd} fd-state={fd_state}')
    return poll


def selector_frame_state(diagnostics, label, selected, enclosing, loop, selector_class):
    owner = selected.f_locals.get('self')
    current = loop._selector
    diagnostics.record(f'{label} monotonic-ns={time.monotonic_ns()} '
                       f'select-frame={id(selected)} line={selected.f_lineno} lasti={selected.f_lasti} '
                       f'code={id(selected.f_code)} run-once-frame={id(enclosing)} '
                       f'run-once-line={enclosing.f_lineno} run-once-code={id(enclosing.f_code)} '
                       f'run-once-owner={id(enclosing.f_locals.get("self"))} '
                       f'run-once-loop-match={enclosing.f_locals.get("self") is loop} '
                       f'selector-match={owner is not None and owner is current}')
    for name in ('timeout', 'max_ev'):
        value = selected.f_locals.get(name)
        known = name in selected.f_locals and type(value) in (int, float, type(None))
        diagnostics.record(f'{label} local={name} known-scalar={known} '
                           f'value={value if known else "unknown"}')
    observed_poll = selector_poll_identity(diagnostics, f'{label}-frame-self', owner, selector_class)
    current_poll = selector_poll_identity(diagnostics, f'{label}-current-loop', current, selector_class)
    diagnostics.record(f'{label} poll-match={observed_poll is not None and observed_poll is current_poll} '
                       'historical-c-call-operand=unavailable kernel-lifetime=unknown')


def suspended_selector_snapshot(diagnostics, frames, loop, sample):
    """Correlate named Python fields only; do not infer the C poll call's saved receiver."""
    selector_class = getattr(sys.modules.get('selectors'), 'EpollSelector', None)
    select_code = getattr(getattr(selector_class, 'select', None), '__code__', None)
    if select_code is None:
        diagnostics.record(f'selector-sample={sample} status=unknown reason=unsupported-selector-code')
        return
    selected, enclosing = [], []
    frame = frames.get(threading.main_thread().ident)
    for position in range(128):
        if frame is None:
            break
        if frame.f_code is select_code:
            selected.append((position, frame))
        if frame.f_code is asyncio.BaseEventLoop._run_once.__code__:
            enclosing.append((position, frame))
        frame = frame.f_back
    diagnostics.record(f'selector-sample={sample} select-count={len(selected)} '
                       f'run-once-count={len(enclosing)} truncated={frame is not None} '
                       f'expected-code={id(select_code)} source={select_code.co_filename} non-atomic=True')
    if frame is not None or len(selected) != 1 or len(enclosing) != 1:
        diagnostics.record(f'selector-sample={sample} status=unknown reason=missing-multiple-or-truncated-frames')
        return
    select_position, select_frame = selected[0]
    run_position, run_frame = enclosing[0]
    diagnostics.record(f'selector-sample={sample} select-position={select_position} '
                       f'run-once-position={run_position}')
    if select_position >= run_position or run_frame.f_locals.get('self') is not loop:
        diagnostics.record(f'selector-sample={sample} status=mismatch reason=enclosing-loop-or-order')
        return
    for phase in ('begin', 'end'):
        selector_frame_state(diagnostics, f'selector-sample={sample}-{phase}',
                             select_frame, run_frame, loop, selector_class)


def direct_completion_snapshot(diagnostics, frames, loop, observer, sample):
    """Non-atomic samples from the existing daemon; never enqueue a diagnostic callback."""
    diagnostics.record(f'direct-begin sample={sample} monotonic-ns={time.monotonic_ns()} '
                       f'loop={id(loop)} non-atomic=True')
    suspended_selector_snapshot(diagnostics, frames, loop, sample)
    task = shutdown_task_from_frame(diagnostics, frames, loop)
    future, helper = shutdown_locals_from_task(diagnostics, task)
    for label, item in (('T', task), ('F', future)):
        record_shutdown_future(diagnostics, f'direct-{label}-begin', item)
        if item is not None:
            diagnostics.record(f'direct-{label} type={type(item).__name__} loop-match={item.get_loop() is loop}')
            callbacks = item._callbacks or ()
            diagnostics.record(f'direct-{label}-callbacks count={len(callbacks)} limit=64')
            for index, (callback, _) in enumerate(callbacks[:64]):
                completion_callback_snapshot(diagnostics, f'{label}-callback[{index}]', callback,
                                             (item,), task, future, observer)
    if task is not None:
        waiter = task._fut_waiter
        diagnostics.record(f'direct-T-waiter={id(waiter)} type={type(waiter).__name__} '
                           f'is-F={future is not None and waiter is future}')
    if helper is not None:
        diagnostics.record(f'direct-H-begin id={id(helper)} ident={helper.ident} alive={helper.is_alive()}')
    completion_loop_snapshot(diagnostics, loop, task, future, observer)
    record_shutdown_future(diagnostics, 'direct-T-end', task)
    record_shutdown_future(diagnostics, 'direct-F-end', future)
    if helper is not None:
        diagnostics.record(f'direct-H-end id={id(helper)} ident={helper.ident} alive={helper.is_alive()}')
    diagnostics.record(f'direct-end sample={sample} monotonic-ns={time.monotonic_ns()} '
                       f'ready={len(loop._ready)} scheduled={len(loop._scheduled)} stopping={loop._stopping}')


@pytest.fixture(scope='module')
def shutdown_observers():
    """Observe this synthetic process past function/loop teardown; never manage its tasks."""
    observers = []
    attachments = []

    def retain(diagnostics, loop):
        stop, queued_by_loop = threading.Event(), {}

        def pending_tasks(target, queued):
            try:
                tasks = tuple(asyncio.all_tasks(target))
                diagnostics.record(f'post-finalizer-loop={id(target)} pending-tasks={len(tasks)}')
                for task in tasks[:64]:
                    diagnostics.record(f'observed-task={id(task)} done={task.done()}')
                    record_shutdown_future(diagnostics, 'task-waiter', task._fut_waiter)
                    awaited = task.get_coro()
                    for _ in range(16):
                        frame = getattr(awaited, 'cr_frame', None) or getattr(awaited, 'gi_frame', None)
                        if frame is not None:
                            diagnostics.record(f'observed-await={frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}')
                            if frame.f_code is asyncio.BaseEventLoop.shutdown_default_executor.__code__:
                                record_shutdown_future(diagnostics, 'shutdown-completion-future', frame.f_locals.get('future'))
                                helper = frame.f_locals.get('thread')
                                if helper is not None:
                                    diagnostics.record(f'shutdown-coroutine-helper={helper.ident} alive={helper.is_alive()}')
                        awaited = getattr(awaited, 'cr_await', None) or getattr(awaited, 'gi_yieldfrom', None)
                        if awaited is None:
                            break
            finally:
                queued.clear()

        attachment = attach_wakeup_observation(diagnostics, loop, pending_tasks)
        attachments.append((diagnostics, attachment))

        def observe():
            sample = 0
            while not stop.wait(15):
                sample += 1
                diagnostics.record(f'shutdown-observation finalized={diagnostics.finalized.is_set()} '
                                   f'loop_closed={loop.is_closed()} loop_running={loop.is_running()}')
                frames = sys._current_frames()
                if attachment is not None:
                    attachment.sample('daemon-sample', frames)
                    attachment.drain(diagnostics)
                closing = closing_loop_snapshot(diagnostics, frames)
                if closing is not None:
                    direct_completion_snapshot(diagnostics, frames, closing, pending_tasks, sample)
                for thread_id, frame in tuple(frames.items())[:64]:
                    diagnostics.record(f'process-private-thread={thread_id}\n'
                                       + ''.join(traceback.format_stack(frame, limit=16)))
                target = closing if closing is not None else loop
                queued = queued_by_loop.setdefault(id(target), threading.Event())
                if not target.is_closed() and not queued.is_set():
                    queued.set()
                    try:
                        target.call_soon_threadsafe(pending_tasks, target, queued)
                    except RuntimeError as exc:
                        queued.clear()
                        diagnostics.record(f'loop-snapshot-unavailable={exc!r}')

        thread = threading.Thread(target=observe, name='summary-fixture-shutdown-observer', daemon=True)
        observers.append((diagnostics, stop, thread))
        thread.start()

    try:
        yield retain
    finally:
        for diagnostics, stop, thread in observers:
            diagnostics.record('phase=module-teardown-observer-stop')
            stop.set()
        for diagnostics, _, thread in observers:
            if thread.ident is not None:
                thread.join(timeout=1)
            diagnostics.record(f'module-observer-alive={thread.is_alive()}')
        for diagnostics, attachment in attachments:
            if attachment is not None:
                attachment.sample('module-final-sample')
                attachment.drain(diagnostics)


class LaneDiagnostics:
    """Retain only this fixture's descendants; never sweep the loop or stop a gateway."""

    def __init__(self, node_id, root):
        self.receipt = root / f'integration-2121-{uuid.uuid4().hex}.diagnostic'
        self.node_id = node_id
        self.tasks, self.work, self.workers = [], [], []
        self.runner = self.state = None
        self.finalized = threading.Event()
        self.lock = threading.Lock()
        self.record(f'node={node_id} pid={os.getpid()} phase=fixture-start')

    def record(self, message):
        with self.lock, self.receipt.open('a') as receipt:
            receipt.write(message + '\n')
            receipt.flush()

    def snapshot(self, phase):
        self.record(f'phase={phase}')
        self.record(f'owned-task-count={len(self.tasks)} snapshot-limit=64')
        for task in tuple(self.tasks)[:64]:
            self.record(f'task={id(task)} done={task.done()} cancelled={task.cancelled()}')
            awaited = task.get_coro()
            for _ in range(16):
                frame = getattr(awaited, 'cr_frame', None) or getattr(awaited, 'gi_frame', None)
                if frame is not None:
                    self.record(f'await={frame.f_code.co_filename}:{frame.f_lineno}:{frame.f_code.co_name}')
                awaited = getattr(awaited, 'cr_await', None) or getattr(awaited, 'gi_yieldfrom', None)
                if awaited is None:
                    break
        self.physical_snapshot(phase)

    def physical_snapshot(self, phase):
        self.record(f'physical-phase={phase}')
        frames = sys._current_frames()
        self.record(f'owned-work-count={len(self.work)} snapshot-limit=64')
        for work in tuple(self.work)[:64]:
            self.record(f'work={id(work)} thread={work.thread} done={work.done.is_set()}')
            if not work.done.is_set() and work.thread in frames:
                self.record(''.join(traceback.format_stack(frames[work.thread], limit=16)))
        for worker in tuple(self.workers)[:64]:
            self.record(f'worker={id(worker)} physical_done={worker.worker_done.is_set()}')

    def instrument(self, loop, monkeypatch):
        prior_factory = loop.get_task_factory()
        real_offload = loop.run_in_executor

        def factory(loop, coro, **kwargs):
            task = (prior_factory(loop, coro, **kwargs) if prior_factory is not None
                    else asyncio.Task(coro, loop=loop, **kwargs))
            context = kwargs.get('context')
            owner = context.get(_diagnostic_owner) if context is not None else _diagnostic_owner.get()
            if owner is self:
                self.tasks.append(task)
                self.record(f'task-created={id(task)}')
            return task

        def offload(executor, func, *args):
            if _diagnostic_owner.get() is not self:
                return real_offload(executor, func, *args)
            work = SimpleNamespace(thread=None, done=threading.Event())
            self.work.append(work)

            def observed():
                work.thread = threading.get_ident()
                self.record(f'work-start={id(work)} executor={id(executor)} thread={work.thread}')
                try:
                    return func(*args)
                except BaseException:
                    self.record(traceback.format_exc())
                    raise
                finally:
                    work.done.set()
                    self.record(f'work-done={id(work)}')

            return real_offload(executor, observed)

        loop.set_task_factory(factory)
        monkeypatch.setattr(loop, 'run_in_executor', offload)
        return prior_factory

    async def finalize(self):
        from tests.waiting import async_wait_until

        self.snapshot('finalize-start')
        if self.state is not None and self.state.gate is not None:
            self.state.gate.set()
        # A cancelled asyncio Future is not evidence that its physical callable returned.
        await async_wait_until(
            lambda: all(w.done.is_set() for w in self.work)
            and all(w.worker_done.is_set() for w in self.workers),
            timeout=5, what='owned physical workers completed before cancellation/close')
        current = asyncio.current_task()
        owned = [task for task in self.tasks if task is not current and not task.done()]
        for task in owned:
            task.cancel()
        if owned:
            _, pending = await asyncio.wait(owned, timeout=5)
            if pending:
                self.snapshot('owned-task-finalization-timeout')
                raise AssertionError('owned tasks did not quiesce; pools/store left open')
        for task in self.tasks:
            if task.done() and not task.cancelled() and task.exception() is not None:
                self.record(''.join(traceback.format_exception(task.exception())))
        # Cancellation finalizers may themselves offload work or create another owned task.
        if (any(not w.done.is_set() for w in self.work)
                or any(task is not current and not task.done() for task in self.tasks)):
            raise AssertionError('new owned work during finalization; pools/store left open')
        if self.runner is not None:
            for name in ('_executor', '_housekeeping_executor'):
                pool = getattr(self.runner, name, None)
                if pool is not None:
                    pool_lock = getattr(pool, '_lock', None) or pool._shutdown_lock
                    with pool_lock:
                        threads = set(pool._threads)
                        threads.update(w.thread for w in getattr(pool, '_idle', ()))
                    self.record(f'quiescent-pool-shutdown={name}:{id(pool)}')
                    pool.shutdown(wait=False, cancel_futures=True)
                    await async_wait_until(lambda: all(not t.is_alive() for t in threads),
                                           timeout=5, what=f'owned {name} threads exited')
            store = getattr(self.runner, 'session_store', None)
            if store is not None and hasattr(store, '_db_handle_cache'):
                self.record(f'owned-store-close={id(store)}')
                self.record(f'owned-store-handles={[id(h) for h in store._db_handles.values()]}')
                store.close_all_db_handles()
            if hasattr(self.runner, '_session_db_handle_cache'):
                self.runner.close_all_session_db_handles()
        self.snapshot('finalize-complete')
        self.finalized.set()


def preserve_failure(test):
    @functools.wraps(test)
    async def observed(integration_lane, *args, **kwargs):
        diagnostics = integration_lane.diagnostics
        token = _diagnostic_owner.set(diagnostics)
        timer = asyncio.get_running_loop().call_later(20, diagnostics.snapshot, 'before-30s-timeout')
        diagnostics.record('phase=test-start')
        try:
            return await test(integration_lane, *args, **kwargs)
        except BaseException:
            diagnostics.record(traceback.format_exc())
            diagnostics.snapshot('test-failed-before-teardown')
            raise
        finally:
            timer.cancel()
            diagnostics.record('phase=test-exit')
            _diagnostic_owner.reset(token)
    return observed


class SyntheticTransport(BasePlatformAdapter):
    def __init__(self, trace, folder):
        super().__init__(PlatformConfig(enabled=True), Platform.TELEGRAM)
        self.trace, self.folder = trace, folder
        self.text_success = True
        self.sent, self.audio, self.synthesis = [], [], []

    async def connect(self, **kwargs):
        return True

    async def disconnect(self):
        return None

    async def get_chat_info(self, chat_id):
        return {'id': chat_id, 'type': 'dm'}

    async def send_typing(self, chat_id, metadata=None):
        return None

    async def stop_typing(self, chat_id, metadata=None):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.diagnostics.record('phase=transport-text')
        # Observe provenance without deciding eligibility from a label or content substring.
        self.diagnostics.record(f'synthetic-send content={content!r} metadata={metadata!r} reply_to={reply_to!r}')
        for caller in traceback.extract_stack(limit=24)[:-1]:
            self.diagnostics.record(f'send-caller={caller.filename}:{caller.lineno}:{caller.name}')
        self.sent.append((content, reply_to, metadata))
        self.trace.append(('text', content))
        return SendResult(success=self.text_success, message_id='text' if self.text_success else None,
                          error=None if self.text_success else 'synthetic refused destination')

    async def _synthesize_auto_tts(self, text, source=None):
        self.diagnostics.record('phase=synthetic-synthesis')
        self.synthesis.append((text, source))
        self.trace.append(('synthesis', text))
        paths = [self.folder / f'chunk-{len(self.synthesis)}-{n}.ogg' for n in range(2)]
        requested = self.folder / f'request-{len(self.synthesis)}.ogg'
        for path in [*paths, requested]:
            path.write_bytes(b'synthetic-not-audio')
        return [str(path) for path in paths], str(requested)

    async def send_voice(self, chat_id, audio_path, caption=None, reply_to=None, metadata=None, **kwargs):
        self.diagnostics.record('phase=synthetic-chunk-delivery')
        assert Path(audio_path).read_bytes() == b'synthetic-not-audio'
        self.audio.append((audio_path, caption, reply_to, metadata))
        self.trace.append(('audio', Path(audio_path).name))
        return SendResult(success=True, message_id=f'audio-{len(self.audio)}')


def _build_integration_lane(tmp_path, monkeypatch, diagnostics):
    import gateway.run as gateway_run
    import run_agent

    trace = []
    state = SimpleNamespace(calls=[], turns=[], gate=None, model_started=threading.Event(), reply='Same answer.',
                            compressed_into=None)
    diagnostics.state = state
    adapter = SyntheticTransport(trace, tmp_path)
    adapter.diagnostics = diagnostics

    class SyntheticAgent:
        def __init__(self, **kwargs):
            self.session_id = kwargs['session_id']
            self.model = kwargs['model']
            self.provider = 'synthetic'
            self.tools = []
            self.context_compressor = SimpleNamespace(last_prompt_tokens=1, context_length=10000, compression_count=0)
            self.session_prompt_tokens = self.session_completion_tokens = 0
            self.session_output_tokens = 0

        def run_conversation(self, user_message, conversation_history=None, **kwargs):
            diagnostics.record('phase=synthetic-model-enter')
            turn = current_summary_turn()
            assert turn is not None, 'real worker lost the outer SummaryScope'
            state.turns.append(turn)
            state.calls.append((user_message, threading.get_ident()))
            trace.append(('model', user_message))
            state.model_started.set()
            if state.gate is not None:
                assert state.gate.wait(15), 'synthetic model gate timed out'
            if state.compressed_into:  # compression moves the agent onto a child session
                self.session_id = state.compressed_into
            async def callback():
                diagnostics.record('phase=owned-callback')
                trace.append(('callback', user_message))
            adapter.register_post_delivery_callback(turn.session_key, callback, generation=turn.generation)
            return {'final_response': state.reply, 'completed': True, 'api_calls': 1,
                    'messages': [*(conversation_history or []), {'role': 'user', 'content': user_message},
                                 {'role': 'assistant', 'content': state.reply}]}

        def interrupt(self, *args, **kwargs):
            return None

        def get_activity_summary(self):
            return {'seconds_since_activity': 0}

    monkeypatch.setattr(run_agent, 'AIAgent', SyntheticAgent)
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', 'fixture-user')
    monkeypatch.setattr(gateway_run, '_load_gateway_config', lambda: {
        'display': {'tool_progress': 'off', 'thinking': False, 'runtime_footer': False,
                    'show_reasoning': False, 'long_running': False},
        'agent': {'max_iterations': 2},
    })
    # Retain the object before __init__ so partial setup owns its already-created resources.
    runner = gateway_run.GatewayRunner.__new__(gateway_run.GatewayRunner)
    diagnostics.runner = runner
    gateway_run.GatewayRunner.__init__(runner, GatewayConfig(
        streaming=StreamingConfig(enabled=False),
        platforms={Platform.TELEGRAM: PlatformConfig(
            enabled=True, home_channel=HomeChannel(Platform.TELEGRAM, 'fixture-chat', 'Synthetic home'))},
    ))
    diagnostics.record(f'phase=runner-created runner={id(runner)} store={id(runner.session_store)}')
    real_start_worker = runner._run_agent_start_turn_worker

    def start_worker(*args, **kwargs):
        worker = real_start_worker(*args, **kwargs)
        diagnostics.workers.append(worker)
        diagnostics.record(f'physical-worker-created={id(worker)}')
        return worker

    monkeypatch.setattr(runner, '_run_agent_start_turn_worker', start_worker)
    runner.adapters = {Platform.TELEGRAM: adapter}
    adapter.gateway_runner = runner
    monkeypatch.setattr(runner, '_get_proxy_url', lambda: None)
    monkeypatch.setattr(runner, '_resolve_session_agent_runtime', lambda **kwargs: ('synthetic-model', {'provider': 'custom'}))
    monkeypatch.setattr(runner, '_resolve_turn_agent_config', lambda message, model, runtime, **kwargs: {'model': model, 'runtime': runtime})
    async def summary_model(**kwargs):
        assert kwargs['task'] == 'voice_summary'
        assert kwargs['messages'][-1]['content'] == state.reply
        trace.append(('summary_model', state.reply))
        return SimpleNamespace(choices=[SimpleNamespace(
            finish_reason='stop', message=SimpleNamespace(content='A rewritten spoken summary.'))])

    monkeypatch.setattr('agent.auxiliary_client.async_call_llm', summary_model)
    runner.hooks = SimpleNamespace(loaded_hooks=False, emit=AsyncMock())
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='fixture-chat', chat_type='dm', user_id='fixture-user')
    entry = runner.session_store.get_or_create_session(source)
    return SimpleNamespace(runner=runner, adapter=adapter, source=source, entry=entry, trace=trace, state=state,
                           folder=tmp_path, diagnostics=diagnostics)


@pytest_asyncio.fixture
async def integration_lane(tmp_path, tmp_path_factory, monkeypatch, request, shutdown_observers):
    diagnostics = LaneDiagnostics(request.node.nodeid, tmp_path_factory.mktemp('summary-diagnostics'))
    loop = asyncio.get_running_loop()
    prior_factory = diagnostics.instrument(loop, monkeypatch)
    shutdown_observers(diagnostics, loop)
    # Physical stacks survive a blocked event loop; only retained fixture work is printed.
    watchdog = threading.Timer(20, diagnostics.physical_snapshot, args=('before-timeout-watchdog',))
    watchdog.daemon = True
    try:
        watchdog.start()
        token = _diagnostic_owner.set(diagnostics)
        try:
            lane = _build_integration_lane(tmp_path, monkeypatch, diagnostics)
        finally:
            _diagnostic_owner.reset(token)
        diagnostics.record('phase=setup-complete')
        yield lane
    except BaseException:
        diagnostics.record(traceback.format_exc())
        raise
    finally:
        token = _diagnostic_owner.set(diagnostics)
        try:
            await diagnostics.finalize()
        except BaseException:
            diagnostics.record(traceback.format_exc())
            diagnostics.snapshot('finalization-failed')
            raise
        finally:
            watchdog.cancel()
            if watchdog.ident is not None:
                watchdog.join(timeout=1)
            loop.set_task_factory(prior_factory)
            _diagnostic_owner.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,success', [(True, True), (False, True), (True, False)])
@preserve_failure
async def test_n_normal_local_worker(integration_lane, enabled, success):
    lane = integration_lane
    lane.adapter.text_success = success
    lane.runner.session_store.set_voice_summary(lane.entry.session_key, lane.entry.session_id, enabled)
    captured = {}
    token = execution_result.set(captured)
    try:
        event = MessageEvent(text='synthetic request', source=lane.source, message_id='normal-inbound')
        lane.diagnostics.record('phase=handler-enter')
        await asyncio.wait_for(lane.adapter._process_message_background(event, lane.entry.session_key), 30)
        lane.diagnostics.record('phase=handler-returned')
    finally:
        execution_result.reset(token)
    assert len(lane.state.calls) == 1
    assert lane.state.calls[0][1] != threading.get_ident(), 'local worker must run off-loop'
    assert captured['result']['final_response'] == lane.state.reply
    assert '_voice_summary_turn' not in captured['result']
    assert len(lane.adapter.synthesis) == int(enabled and success)
    assert len(lane.adapter.audio) == 2 * int(enabled and success)
    phases = [kind for kind, value in lane.trace]
    assert phases.index('model') < phases.index('text') < phases.index('callback')
    if enabled and success:
        assert phases == ['model', 'text', 'summary_model', 'synthesis', 'audio', 'audio', 'callback']
        assert lane.adapter.synthesis[0] == ('A rewritten spoken summary.', lane.source)
        assert not list(lane.folder.glob('*.ogg'))
    assert not getattr(lane.runner, '_pending_voice_summaries', {})


@pytest.mark.asyncio
@pytest.mark.parametrize('summaries', [True, False])
@pytest.mark.parametrize('message_type', ['text', 'voice'])
@preserve_failure
async def test_summary_is_the_only_audio_under_voice_mode_all(integration_lane, monkeypatch, summaries, message_type):
    """Chat voice mode ``all`` reads every reply aloud. With spoken summaries on, the summary is the
    reply's only audio (runner voice reply for text input, adapter voice-note reply for voice input);
    with them off, the full read is unchanged."""
    lane = integration_lane
    chat_id = lane.source.chat_id
    lane.runner._voice_mode[lane.runner._voice_key_for_source(lane.source)] = 'all'
    lane.runner._toggle_adapter_auto_tts_set(lane.adapter, chat_id, True, enable=True)
    lane.runner.session_store.set_voice_summary(lane.entry.session_key, lane.entry.session_id, summaries)
    full_reads = []

    def text_to_speech_tool(text, output_path=None, **kwargs):
        full_reads.append(text)
        lane.trace.append(('full_read', text))
        Path(output_path).write_bytes(b'synthetic-not-audio')
        return json.dumps({'success': True, 'file_path': output_path})

    monkeypatch.setattr('tools.tts_tool.text_to_speech_tool', text_to_speech_tool)
    captured = {}
    token = execution_result.set(captured)
    try:
        event = MessageEvent(text='synthetic request', source=lane.source, message_id='all-mode-inbound',
                             message_type=MessageType.VOICE if message_type == 'voice' else MessageType.TEXT)
        await asyncio.wait_for(lane.adapter._process_message_background(event, lane.entry.session_key), 30)
    finally:
        execution_result.reset(token)
    phases = [kind for kind, _ in lane.trace]
    if summaries:
        assert phases == ['model', 'text', 'summary_model', 'synthesis', 'audio', 'audio', 'callback']
        assert [text for text, _ in lane.adapter.synthesis] == ['A rewritten spoken summary.']
        assert not full_reads
    else:
        assert 'summary_model' not in phases
        if message_type == 'text':  # the runner speaks the full reply before its text
            assert full_reads == [lane.state.reply] and not lane.adapter.synthesis
            assert phases == ['model', 'full_read', 'audio', 'text', 'callback']
        else:  # the adapter speaks a voice note's reply, its text riding as the caption
            assert [text for text, _ in lane.adapter.synthesis] == [lane.state.reply] and not full_reads
            assert lane.adapter.audio[0][1] == lane.state.reply
            return
    assert not getattr(lane.runner, '_pending_voice_summaries', {})


@pytest.mark.asyncio
@pytest.mark.parametrize('summaries', [True, False])
@preserve_failure
async def test_summary_stands_in_for_streaming_tts(integration_lane, monkeypatch, summaries):
    """Voice input on an auto-TTS chat opens a streaming full read as the turn starts, unless the
    turn's spoken summary will speak for it."""
    lane = integration_lane
    lane.runner._toggle_adapter_auto_tts_set(lane.adapter, lane.source.chat_id, True, enable=True)
    lane.runner.session_store.set_voice_summary(lane.entry.session_key, lane.entry.session_id, summaries)
    opened = []

    class Consumer:
        active = False  # recorded, then left to the whole-file fallback

        def __init__(self, **kwargs):
            opened.append(kwargs['chat_id'])

    monkeypatch.setattr('gateway.streaming_tts_consumer.StreamingTTSConsumer', Consumer)
    captured = {}
    token = execution_result.set(captured)
    try:
        event = MessageEvent(text='synthetic request', source=lane.source, message_id='stream-inbound',
                             message_type=MessageType.VOICE)
        await asyncio.wait_for(lane.adapter._process_message_background(event, lane.entry.session_key), 30)
    finally:
        execution_result.reset(token)
    assert opened == ([] if summaries else [lane.source.chat_id])


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['compressed', 'no_inbound_id'])
@preserve_failure
async def test_reply_no_summary_speaks_keeps_its_full_read(integration_lane, monkeypatch, case):
    """Under voice mode ``all`` with summaries on, a reply whose summary will not run keeps its full
    read rather than going silent: compression moved the conversation to a new session id mid-turn
    (the summary is bound to the id it started under), or the reply has no inbound id to arm under
    (/retry, platform interactions)."""
    lane = integration_lane
    lane.state.compressed_into = 'compressed-child' if case == 'compressed' else None
    lane.runner._voice_mode[lane.runner._voice_key_for_source(lane.source)] = 'all'
    lane.runner.session_store.set_voice_summary(lane.entry.session_key, lane.entry.session_id, True)
    full_reads = []

    def text_to_speech_tool(text, output_path=None, **kwargs):
        full_reads.append(text)
        Path(output_path).write_bytes(b'synthetic-not-audio')
        return json.dumps({'success': True, 'file_path': output_path})

    monkeypatch.setattr('tools.tts_tool.text_to_speech_tool', text_to_speech_tool)
    captured = {}
    token = execution_result.set(captured)
    try:
        event = MessageEvent(text='synthetic request', source=lane.source,
                             message_id='compressed-inbound' if case == 'compressed' else None)
        await asyncio.wait_for(lane.adapter._process_message_background(event, lane.entry.session_key), 30)
    finally:
        execution_result.reset(token)
    if case == 'compressed':
        assert lane.runner.session_store.peek_session_id(lane.entry.session_key) == 'compressed-child'
    assert full_reads == [lane.state.reply]
    assert len(lane.adapter.audio) == 1 and not lane.adapter.synthesis
