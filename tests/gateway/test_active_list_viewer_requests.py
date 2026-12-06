"""``session.active_list`` reads ``waiting`` while a viewer request holds the turn.

A TUI kept a session working in the background (``/new`` mid-turn) and polls this verb to tell the
user when that session needs an answer. Clarify batches, sudo, secret and vault prompts are viewer
requests (``gateway.session_server_requests``), not shared controls, so a status read from the
controls alone said ``working`` while the turn sat blocked on the question.
"""
import asyncio
import atexit
import faulthandler
import json
import os
from pathlib import Path
import sys
import threading
import time
import weakref

import pytest

from tests.gateway.test_authority_active_list import owner as listing_owner

listing = listing_owner  # the active-list fixture, under a name the gateway conftest's `owner` does not shadow


class _ExitObservation:
    """Temporary t_611b0a48 observations; never drain or repair fixture resources."""

    def __init__(self, directory, inherited_fds):
        self.phases = (directory / 'phases.jsonl').open('a', buffering=1)
        self.stacks = (directory / 'thread-stacks.log').open('a', buffering=1)
        self.loops = weakref.WeakSet()
        fields = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()
        identity = {
            'pid': os.getpid(),
            'starttime': int(fields[19]),
            'pipes': {name: os.readlink(f'/proc/self/fd/{fd}')
                      for name, fd in inherited_fds.items()},
        }
        if not all(target.startswith('pipe:[') for target in identity['pipes'].values()):
            raise RuntimeError('diagnostic could not identify inherited stdout/stderr pipes')
        identity['capture_fds'] = inherited_fds
        # Atomic publication lets the sibling observer read without a partial-JSON race.
        pending = directory / 'identity.pending'
        pending.write_text(json.dumps(identity))
        pending.replace(directory / 'identity.json')
        # The bound callback retains these handles through unconfigure and natural shutdown.
        atexit.register(self.snapshot, 'atexit')
        faulthandler.dump_traceback_later(60, repeat=True, file=self.stacks, exit=False)
        self.snapshot('fixture-start')

    @staticmethod
    def locations(frame):
        locations = []
        while frame is not None:
            locations.append([frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name])
            frame = frame.f_back
        return locations

    def snapshot(self, phase):
        frames = sys._current_frames()
        threads = [
            {'ident': thread.ident, 'native_id': thread.native_id, 'daemon': thread.daemon,
             'frames': self.locations(frames.get(thread.ident))}
            for thread in threading.enumerate()
        ]
        tasks = []
        for loop in self.loops:
            for task in asyncio.all_tasks(loop):
                tasks.append({
                    'id': id(task), 'done': task.done(), 'cancelled': task.cancelled(),
                    'frames': [[frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name]
                               for frame in task.get_stack()],
                })
        self.phases.write(json.dumps({'time': time.time(), 'phase': phase,
                                      'threads': threads, 'tasks': tasks}) + '\n')

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        result = yield
        # pytest-asyncio exposes its already-entered Runner as a fixture result.
        if isinstance(result, asyncio.Runner):
            self.loops.add(result.get_loop())
        self.snapshot('fixture-setup:' + fixturedef.argname)
        return result

    def pytest_fixture_post_finalizer(self, fixturedef, request):
        self.snapshot('fixture-finalized:' + fixturedef.argname)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self, item):
        self.snapshot('test-call-enter')
        try:
            return (yield)
        finally:
            self.snapshot('test-call-exit')

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        self.snapshot('test-teardown-enter')
        try:
            return (yield)
        finally:
            self.snapshot('test-teardown-exit')

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        self.snapshot('sessionfinish-enter')
        try:
            return (yield)
        finally:
            # Re-arm after pytest's per-test timers; keep observing the post-summary interval.
            faulthandler.dump_traceback_later(60, repeat=True, file=self.stacks, exit=False)
            self.snapshot('sessionfinish-exit')

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_unconfigure(self, config):
        self.snapshot('unconfigure-enter')
        try:
            return (yield)
        finally:
            self.snapshot('unconfigure-exit')
            # Deliberately leave the timer and files alive until natural process exit.


@pytest.fixture(scope='session', autouse=True)
def _observe_viewer_exit(request):
    directory = Path(__file__).resolve().parents[2] / '.viewer-exit-diagnostic'
    if directory.is_dir():
        # fd1/fd2 currently point at pytest's capture files, not the runner's pipe.
        # Read its saved descriptors without suspending or otherwise changing capture.
        capture = request.config.pluginmanager.getplugin('capturemanager')._global_capturing
        inherited_fds = {'stdout': capture.out.targetfd_save,
                         'stderr': capture.err.targetfd_save}
        observation = _ExitObservation(directory, inherited_fds)
        request.config.pluginmanager.register(observation, 'viewer-exit-observation')
        yield
        observation.snapshot('observation-fixture-finalized')
    else:
        yield


class _Peer:
    def __init__(self):
        self.frames = []

    def write(self, frame, **_):
        self.frames.append(frame)
        return True

    def close(self):
        pass


@pytest.mark.asyncio
async def test_a_turn_blocked_on_a_viewer_request_reads_waiting(listing):
    from gateway.session_server_requests import ask_viewer, withdraw

    await listing.submit('hi')
    events = listing.authority.sessions['chat'].event_stream
    peer = _Peer()
    events.fanout.attach(peer)
    assert (await listing.active())['chat']['status'] == 'working'

    asked = threading.Thread(target=ask_viewer, args=(events, 'chat', 'sudo', {'command': 'id'}),
                             kwargs={'timeout': 10}, daemon=True)
    asked.start()
    for _ in range(200):
        if peer.frames:
            break
        await asyncio.sleep(0.01)
    assert peer.frames, 'the sudo request never reached the viewer'

    try:
        assert (await listing.active())['chat']['status'] == 'waiting'
    finally:
        withdraw(events, 'chat', 'sudo')
        asked.join(5)
    assert (await listing.active())['chat']['status'] == 'working'
