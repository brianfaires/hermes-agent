"""Planned-restart marker: the CLI stamps it so the next boot says the gateway is back online.

The gateway writes one itself only when the restart is in-band (SIGUSR1 / pause-for-update) or its
shutdown notice reached someone. A CLI ``stop`` + ``start`` — always on Windows, which has no SIGUSR1 —
is otherwise indistinguishable from a plain stop, and the boot pass skips the "Gateway online" notice
(``gateway/restart_audience.py::_replay_pending_planned_restart_notification``).

The stopping gateway also records who the notices are for (``recipients``: the initiator and the chats
it told the gateway was going down); a later CLI stamp keeps them.

The reader is ``gateway/run.py::_planned_restart_notification_path``; the roundtrip test in
``tests/gateway/test_planned_restart_marker_cli.py`` pins the two together.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

from hermes_constants import get_process_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

PLANNED_RESTART_MARKER_FILENAME = ".restart_pending.json"
_RECIPIENT_KEYS = ("initiator", "targets", "human_turns")


def planned_restart_marker_path(home: Path | None = None) -> Path:
    return (home or get_process_hermes_home()) / PLANNED_RESTART_MARKER_FILENAME


def _recorded_recipients(path: Path) -> dict:
    """The recipients a stopping gateway already wrote into *path*, for a CLI stamp to keep."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return {k: data[k] for k in _RECIPIENT_KEYS if isinstance(data, dict) and k in data}


def write_planned_restart_marker(
    *, via_service: bool = False, detached: bool = False, recipients: Optional[dict] = None,
) -> None:
    """Record that the running gateway is going down FOR A RESTART; never blocks the restart.

    One writer for both restart kinds: the gateway's own in-band shutdown (``via_service`` /
    ``detached`` and its notice ``recipients`` from its shutdown context) and the CLI, which has no
    in-band path of its own and keeps whatever recipients the stopped gateway recorded.

    Best-effort like ``gateway.status.write_planned_stop_marker``: an unwritable home costs the
    notice, not the restart. Wider than ``OSError`` on purpose — a marker write that raises for any
    other reason must still not leave the caller's ``stop()`` un-run.
    """
    try:
        path = planned_restart_marker_path()
        data = {"requested_at": time.time(), "via_service": bool(via_service), "detached": bool(detached)}
        data.update(_recorded_recipients(path) if recipients is None else recipients)
        atomic_json_write(path, data, indent=None)
    except Exception:
        logger.debug(
            "Could not record the planned restart; home channels get no online notice", exc_info=True
        )
