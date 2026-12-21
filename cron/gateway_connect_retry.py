"""Retry a cron fire's gateway connect while nothing has been submitted.

A saturated host (the catch-up burst after ``hermes resume``) can miss the ticket or WebSocket open
timeout. The fire is lost if that ends the run, and safe to repeat until the submission is attempted
or one of the job's gate scripts has run (``committed``).
"""
import asyncio
import logging
import os
import random
import time

from cron.cancellation import cancel_reason
from hermes_constants import get_hermes_home

_log = logging.getLogger(__name__)

# Seconds between connect attempts that failed in transport.
CONNECT_RETRY_DELAYS = (10, 30, 60)


def _transient(exc):
    """Transport trouble a saturated host causes. A permission error, or an HTTP status the owner
    answered the upgrade with (InvalidStatus), never heals by waiting."""
    from hermes_cli.gateway_client import GatewayControlInterrupted, GatewayUnavailableError
    from websockets.exceptions import InvalidMessage
    if isinstance(exc, PermissionError) or isinstance(exc.__cause__, PermissionError):
        return False
    return (isinstance(exc, (OSError, TimeoutError, InvalidMessage, GatewayControlInterrupted))
            or isinstance(exc.__cause__, (OSError, TimeoutError))
            or (isinstance(exc, GatewayUnavailableError) and exc.state == 'starting'))


def _owner_absent():
    """Only the first connect may ensure (start) a gateway. A headless tick passed its gate on a ready
    owner and must never spawn one (cron/scheduler_gateway_gate.py); an explicit remote URL never spawns."""
    if os.environ.get('HERMES_TUI_GATEWAY_URL', '').strip():
        return False
    from hermes_cli.gateway_runtime import discover_gateway_endpoint, gateway_profile_home
    return discover_gateway_endpoint(gateway_profile_home(get_hermes_home())).state == 'absent'


async def connect_with_retry(connect_and_run, *, committed, job_id, cancel_event):
    """``await connect_and_run()``, again after a transient transport failure until ``committed()``."""
    from hermes_cli.gateway_client import GatewayClientError
    from websockets.exceptions import InvalidHandshake

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    for delay in (*CONNECT_RETRY_DELAYS, None):
        if cancelled():
            raise RuntimeError(f'cron fire cancelled before submit ({cancel_reason(cancel_event)})')
        try:
            return await connect_and_run()
        except (GatewayClientError, OSError, TimeoutError, InvalidHandshake) as exc:
            if committed() or not _transient(exc) or delay is None:
                raise
            wait = delay * random.uniform(0.5, 1.5)  # spread a burst's retries apart
            _log.warning('cron %s: gateway connect failed (%r, cause %r); retrying in %.0fs',
                         job_id, exc, exc.__cause__, wait)
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and not cancelled():
                await asyncio.sleep(min(1.0, deadline - time.monotonic()))
            if not cancelled() and await asyncio.to_thread(_owner_absent):
                _log.warning('cron %s: no gateway owns this profile any more; not starting one to retry', job_id)
                raise
