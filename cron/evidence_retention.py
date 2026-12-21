"""Sparse scheduled evidence outlives the execution ledger's cap (fork): the row for each job's
latest scheduled instant, per source and terminal status, is never pruned, so a rare job's last
run stays answerable however many frequent runs came after it.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from cron.occurrences import scheduled_instant


def pinned_execution_ids(conn: sqlite3.Connection) -> str:
    """JSON array of the terminal execution ids the prune must keep (one bound parameter,
    however many there are)."""
    pins: dict[tuple[str, str, str], tuple[datetime, str]] = {}
    for row in conn.execute(
        """SELECT id, job_id, source, status, scheduled_instant FROM executions
             WHERE status IN ('completed','failed','unknown','cancelled','missed') AND source != 'manual'
             ORDER BY julianday(finished_at) DESC, finished_at DESC,
                      julianday(claimed_at) DESC, claimed_at DESC, id DESC"""
    ):
        try:
            canonical = scheduled_instant(row["scheduled_instant"])
        except OverflowError:
            # An aware ISO value can normalize outside datetime's UTC year range.
            continue
        if canonical is None:
            continue
        instant = datetime.fromisoformat(canonical)
        partition = (row["job_id"], row["source"], row["status"])
        # Rows follow the prune's own terminal/claim/ID order: keep the first tie.
        if partition not in pins or instant > pins[partition][0]:
            pins[partition] = (instant, row["id"])
    return json.dumps([execution_id for _, execution_id in pins.values()])
