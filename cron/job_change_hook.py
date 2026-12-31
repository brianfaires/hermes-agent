"""The ``cron_job_changed`` plugin hook (fork): observers told when a job is created, edited or removed."""

import logging

logger = logging.getLogger(__name__)

# What a schedule mirror can see. ``update_job`` also carries per-run bookkeeping (delivery
# receipts, monitor state), which is not a change to the job.
_WATCHED_FIELDS = frozenset({"name", "schedule", "enabled", "state", "timezone", "repeat"})


def notify_job_changed(job_id: str, action: str, updates=None) -> None:
    """Fire ``cron_job_changed`` after a job write is saved and the jobs lock released. *action* is
    ``create``, ``update`` (edit, pause, resume, run-now, re-arm) or ``remove``. Fail-open: the write
    already happened, so an observer can never make it look failed."""
    if updates is not None and not _WATCHED_FIELDS.intersection(updates):
        return
    try:
        from hermes_cli.plugins import has_hook, invoke_hook
        if has_hook("cron_job_changed"):
            invoke_hook("cron_job_changed", job_id=job_id, action=action)
    except Exception:
        logger.warning("cron_job_changed: could not notify plugins about job %s", job_id, exc_info=True)
