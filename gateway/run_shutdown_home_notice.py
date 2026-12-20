"""Home-channel half of the shutdown notice for GatewayRunner.

Split out of ``gateway/run_shutdown.py``; bound onto ``GatewayRunner`` via ``GatewayShutdownMixin``.
The initiator's home-channel notice (``gateway/restart_audience.py``) is the one lifecycle message nobody
asked for, so it is the one that must stay quiet when a stop is not an outage (a ``--replace`` takeover)
and when stops repeat in a loop. Any delivered shutdown notice owes a "Gateway online" on the next boot.
"""

from __future__ import annotations

import logging
from typing import Optional

from gateway.restart_audience import GatewayRestartAudienceMixin

logger = logging.getLogger("gateway.run")

# Outcome of this stop's home-channel broadcast, read by ``_stop_persist_exit_state``.
HOME_NOTICE_SENT = "sent"
HOME_NOTICE_MUTED = "muted"


def settle_home_online_notice_debt(runner) -> None:
    """Make the next boot's "Gateway online" match this stop's "shutting down".

    A home chat told the gateway is going down is owed the matching "back online", whatever stopped
    it: a supervisor restart (``systemctl restart``, launchd, Docker) sets no restart flag and the CLI
    stamps nothing, so the next boot stayed silent after a delivered goodbye. A loop-muted broadcast
    owes nothing, and drops a marker the CLI already stamped, so the loop stays quiet on both ends.
    """
    from gateway.restart_notice import planned_restart_marker_path, write_planned_restart_marker
    outcome = getattr(runner, "_home_shutdown_notice", None)
    if outcome == HOME_NOTICE_MUTED:
        # Best-effort like the write: an undeletable marker costs one extra notice, never the stop.
        try:
            planned_restart_marker_path().unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not drop the planned-restart marker after a loop-muted stop", exc_info=True)
    elif outcome == HOME_NOTICE_SENT and not runner._restart_requested:
        write_planned_restart_marker(recipients=runner._restart_marker_fields())
    if outcome == HOME_NOTICE_SENT and getattr(runner, "_home_notice_loop_checked", False):
        # The loop cap counts goodbyes users saw, not stops that tried (a cycle with no adapter up).
        from gateway import restart_loop_guard as rlg
        rlg.record_notice_delivered()
    runner._home_notice_loop_checked = False


class GatewayHomeShutdownNoticeMixin(GatewayRestartAudienceMixin):
    """Loop- and takeover-aware gate on the initiator's home-channel shutdown notice."""

    # Set by the signal handler when SIGTERM is a planned ``--replace`` takeover (gateway/run_bootstrap.py).
    _planned_takeover_shutdown: bool = False
    _home_shutdown_notice: Optional[str] = None
    _home_notice_loop_checked: bool = False  # this stop was linked into the notice chain

    def _home_shutdown_notice_muted_by_loop(self) -> bool:
        """Record this broadcast in the persisted notice chain; True once the chain is a loop.

        A supervisor that keeps killing the gateway (a stuck post-update helper, two services fighting
        over one home) otherwise posts one notice per cycle into the home chat, thousands overnight. The
        chain and its limits are the restart-loop breaker's (``gateway.restart_loop_guard``)."""
        from gateway import restart_loop_guard as rlg
        max_restarts, window, max_gap = self._restart_loop_guard_config()
        self._home_notice_loop_checked = True
        return rlg.notice_loop_tripped(max_restarts, window, max_gap_seconds=max_gap)

    def _home_shutdown_broadcast_skip_reason(self) -> Optional[str]:
        """Why this stop sends no home-channel notice, or None to send it."""
        if self._planned_takeover_shutdown:
            # Another gateway is taking this home over: the service never went away.
            return "planned --replace takeover"
        # A quiet drain (routine fleet auto-update) suppresses ONLY the home-channel notice; active-chat
        # pings stay. Current-epoch marker only; a failing check fails toward the louder behaviour.
        from gateway.run_shutdown import _log_suppressed
        with _log_suppressed(logging.DEBUG, "drain_notification_suppressed check failed: %s"):
            from gateway.drain_control import drain_notification_suppressed
            if drain_notification_suppressed():
                return "drain marker (suppress_notification=true)"
        with _log_suppressed(logging.DEBUG, "Lifecycle notice loop check failed: %s"):
            if self._home_shutdown_notice_muted_by_loop():
                self._home_shutdown_notice = HOME_NOTICE_MUTED
                return "restart loop (gateway.restart_loop_guard)"
        return None
