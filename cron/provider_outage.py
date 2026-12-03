"""One alert per provider usage outage, while jobs keep their schedules.

A quota-exhausted provider fails a run with a rate-limited ``AuthError`` (Codex: "quota exhausted
(429); retry after <N>s"). Jobs are NOT parked until that hint: usage can come back early (Brian
resetting usage, a plan change), and every fire re-resolves the provider, whose usage probe
(``hermes_cli.auth_codex``, at most every 5 minutes) clears a stale cooldown as soon as usage is
back. So a job keeps firing on schedule and an early reset is honored at its next fire
(2026-12-02: parked jobs ignored a reset and skipped a day of runs).

Alerts: the first usage failure on a provider opens an outage and delivers one alert; later usage
failures on that provider stay silent; the first successful model run on that provider closes the
outage and delivers one "usage is back" notice. State: ``$HERMES_HOME/cron/provider_outages.json``,
``{provider: {"since": iso, "job": id}}``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now

logger = logging.getLogger("cron.scheduler")

_LABELS = {"openai-codex": "Codex"}


def _ledger() -> Path:
    return get_hermes_home() / "cron" / "provider_outages.json"


@contextlib.contextmanager
def _locked() -> Iterator[dict]:
    """Read-modify-write the ledger under an exclusive lock; yields the mutable mapping."""
    path = _ledger()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+", encoding="utf-8") as lock:
        try:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        except ImportError:  # no flock (Windows): a rare duplicate alert is acceptable
            pass
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)


def provider_of_failure(exc: BaseException) -> Optional[str]:
    """The provider of a rate-limited ``AuthError`` in *exc*'s cause chain, else None."""
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error

    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, AuthError) and is_rate_limited_auth_error(cur):
            return str(getattr(cur, "provider", "") or "") or "provider"
        cur = cur.__cause__ or cur.__context__
    return None


def job_provider(job: dict[str, Any]) -> Optional[str]:
    """The provider a model-running job resolves through, or None for script-only jobs."""
    if job.get("no_agent"):
        return None
    if job.get("provider"):
        return str(job["provider"])
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        from cron.scheduler_preflight import cron_default_provider

        model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
        return cron_default_provider(cfg) or str(model.get("provider") or "") or None
    except Exception:
        return None


def label(provider: str) -> str:
    return _LABELS.get(provider, provider)


def open_outage(provider: str, job: dict[str, Any]) -> bool:
    """Record a usage failure; True only for the first one of an outage (deliver its alert)."""
    try:
        with _locked() as data:
            if provider in data:
                return False
            data[provider] = {"since": _hermes_now().isoformat(), "job": job.get("id")}
            logger.warning("Provider %s usage exhausted; jobs keep their schedules", provider)
            return True
    except Exception as exc:  # ledger trouble must never swallow a failure alert
        logger.debug("provider outage ledger unavailable: %s", exc)
        return True


def close_outage(provider: Optional[str]) -> bool:
    """A model run on *provider* succeeded: True when that closed an open outage."""
    if not provider:
        return False
    try:
        with _locked() as data:
            if data.pop(provider, None) is None:
                return False
            logger.info("Provider %s usage is back", provider)
            return True
    except Exception as exc:
        logger.debug("provider outage ledger unavailable: %s", exc)
        return False


def outage_notice(provider: str, hold_seconds: Optional[float]) -> str:
    """Line appended to the one alert that opens an outage."""
    hint = f" The provider expects it back in about {float(hold_seconds) / 3600:.1f}h." \
        if hold_seconds else ""
    return (
        f"\n{label(provider)} usage is exhausted.{hint} Scheduled jobs keep their schedules and "
        "check again each run, so an early reset takes effect at the next run. No more failure "
        "alerts are sent for this until a run succeeds; you'll get one message when it's back."
    )


def recovery_notice(provider: str) -> str:
    return f"{label(provider)} usage is back; scheduled jobs are running normally again."
