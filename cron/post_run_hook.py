"""The ``post_cron_run`` plugin hook (fork): observers told once per completed run, after delivery."""


def post_cron_run_notifier():
    """The run's ``post_cron_run`` notifier, chosen before the run's body: ``fire_post_cron_run`` when
    a plugin observes the hook, else a no-op. Plugin discovery imports modules and the completion
    tail must not: an in-place update that moved the tree mid-run would fail those first-time
    imports (tests/cron/test_completion_tail_imports.py)."""
    from cron import scheduler
    from hermes_cli.plugins import has_hook
    logger = scheduler.logger
    try:
        observed = has_hook("post_cron_run")
    except Exception:
        # An observer: a discovery failure must not stop the run it would have observed.
        logger.warning("post_cron_run: plugin discovery failed; not firing it for this run", exc_info=True)
        observed = False
    return fire_post_cron_run if observed else _skip_post_cron_run


def _skip_post_cron_run(d, execution_id, final_response):
    """No plugin observes ``post_cron_run``."""


def fire_post_cron_run(d, execution_id, final_response):
    """Tell ``post_cron_run`` plugins a run completed (observer; bounded and fail-open in the
    dispatcher). Runs on the job's thread (in-process or in the external worker), so the hook
    sees the owning profile's scope."""
    from hermes_cli.plugins import invoke_hook
    invoke_hook(
        "post_cron_run", job_id=d.job["id"], execution_id=execution_id, success=d.success,
        error=d.error, final_response=final_response, output_file=d.output_file)
