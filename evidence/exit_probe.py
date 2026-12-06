"""Diagnostic only: observe threads at pytest completion and interpreter shutdown."""
import faulthandler
import sys
import threading
import traceback


def snapshot(label):
    print(f'\nEXIT PROBE: {label}', file=sys.stderr, flush=True)
    frames = sys._current_frames()
    for thread in threading.enumerate():
        print(f'THREAD name={thread.name!r} daemon={thread.daemon} alive={thread.is_alive()}',
              file=sys.stderr, flush=True)
        frame = frames.get(thread.ident)
        if frame is not None:
            traceback.print_stack(frame, file=sys.stderr)


def shutdown_probe():
    snapshot('before interpreter thread joins')
    faulthandler.dump_traceback_later(5, repeat=True)


def pytest_sessionfinish(session, exitstatus):
    snapshot(f'pytest session finished: {exitstatus}')
    threading._register_atexit(shutdown_probe)

import asyncio
import pytest_asyncio


def task_snapshot(loop):
    print('\nEXIT PROBE: pending asyncio tasks', file=sys.stderr, flush=True)
    for task in asyncio.all_tasks(loop):
        print(f'TASK {task!r}', file=sys.stderr, flush=True)
        coro = task.get_coro()
        while coro is not None:
            frame = getattr(coro, 'cr_frame', None) or getattr(coro, 'ag_frame', None)
            if frame is not None:
                traceback.print_stack(frame, file=sys.stderr)
            coro = getattr(coro, 'cr_await', None) or getattr(coro, 'ag_await', None)
    loop.call_later(5, task_snapshot, loop)


@pytest_asyncio.fixture(autouse=True)
async def diagnostic_tasks():
    loop = asyncio.get_running_loop()
    loop.call_later(5, task_snapshot, loop)
    yield
