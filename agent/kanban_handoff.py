"""Board check behind the kanban stop guard (fork): a card can leave this worker's run without any
of the transcript's own handoff tools, e.g. when a plugin tool (``kanban_ci_wait``) parks it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import Optional

logger = logging.getLogger(__name__)


def card_handed_off(task_id: Optional[str] = None) -> bool:
    """True when the board shows this worker no longer holds the card: it left ``running`` (a
    plugin tool parked it, e.g. a CI wait that calls ``schedule_task``) or another run now owns
    it. Read-only with a short timeout; a missing board or any lookup failure keeps the nudge."""
    task_id = (task_id or os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    if not task_id:
        return False
    try:
        from hermes_cli import kanban_db as kb

        path = kb.kanban_db_path()
        if not path.exists():
            return False
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=2)
        try:
            row = conn.execute(
                "SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        logger.debug("kanban stop guard: board lookup for %s failed", task_id, exc_info=True)
        return False
    if row is None:
        return False
    status, run_id = row
    if status != "running":
        return True
    mine = os.environ.get("HERMES_KANBAN_RUN_ID", "").strip()
    return bool(mine) and run_id is not None and str(run_id) != mine
