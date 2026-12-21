"""One alert per provider usage outage, while jobs keep their schedules.

A quota-exhausted provider fails a run with a rate-limited ``AuthError``: the Codex usage probe
("quota exhausted (429); retry after <N>s", ``hermes_cli.auth_codex``) or an Anthropic login pool
whose every login is benched (``hermes_cli.runtime_provider._anthropic_token_or_raise``). Jobs are
NOT parked until the provider's hint (upstream's ``cron/quota_hold.py`` parks on the
``_quota_hold_seconds`` flag, which the fork never sets): usage can come back early (a usage reset,
a plan change), and every fire re-resolves the provider, whose probe or bench clears as soon as usage is back. So a job
keeps firing on schedule and an early reset is honored at its next fire (2026-12-02: parked jobs
ignored a reset and skipped a day of runs).

Alerts: the first usage failure on a provider opens an outage and delivers one alert; later usage
failures on that provider stay silent; the first successful model run on that provider closes the
outage and delivers one "usage is back" notice. State: ``$HERMES_HOME/cron/provider_outages.json``,
``{provider: {"since": iso, "job": id}}``.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, Iterator, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now
from cron.quota_hold import hold_seconds_from_failure
from utils.files import atomic_json_write, read_json_or_empty

try:
    import fcntl
except ImportError:  # Windows: no flock; a rare duplicate alert is acceptable
    fcntl = None

logger = logging.getLogger("cron.scheduler")

# Verdicts ``run_job`` stamps on the job for ``_compose_run_delivery``; they cross
# the owner boundary (``gateway.session_cron.RUN_JOB_FLAGS``).
_PROVIDER, _WAIT, _RAN_ON = ("_quota_provider", "_quota_wait_seconds", "_run_provider")

_LABELS = {"openai-codex": "Codex", "anthropic": "Anthropic"}


def _ledger() -> Path:
    return get_hermes_home() / "cron" / "provider_outages.json"


@contextlib.contextmanager
def _locked() -> Iterator[dict]:
    """Read-modify-write the ledger under an exclusive lock; yields the mutable mapping."""
    path = _ledger()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a+", encoding="utf-8") as lock:  # windows-footgun: ok (lock handle, never read)
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_json_or_empty(path)
        before = dict(data)
        yield data
        if data != before:
            atomic_json_write(path, data, indent=1, sort_keys=True)


def provider_of_failure(exc: BaseException) -> Optional[str]:
    """The provider of a usage-exhausted ``AuthError`` in *exc*'s cause chain, else None.

    Only the subscription usage outages above count (Codex quota, Anthropic pool bench). Other
    rate-limited ``AuthError``s, such as a short Nous token-refresh 429, keep upstream alerting."""
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error

    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, AuthError) and is_rate_limited_auth_error(cur):
            provider = str(getattr(cur, "provider", "") or "")
            return provider if provider in _LABELS else None
        cur = cur.__cause__ or cur.__context__
    return None


def flag_usage_failure(job: dict[str, Any], exc: BaseException) -> None:
    """``run_job``'s failure path: mark a usage-exhausted provider, never a hold."""
    if provider := provider_of_failure(exc):
        job[_PROVIDER], job[_WAIT] = provider, hold_seconds_from_failure(exc)


def clear_run_flags(job: dict[str, Any]) -> None:
    """The verdicts shaped this run's delivery; the next run of the same job starts without them."""
    for flag in (_PROVIDER, _WAIT, _RAN_ON):
        job.pop(flag, None)


def _leaves_the_host(job: dict[str, Any], *, for_failure: bool) -> bool:
    """Whether this outcome's notice reaches a chat: an outage opened (or closed) by a job whose
    lane is ``local`` or an unresolved origin would spend its one alert (or "usage is back") where
    nobody reads it, and silence every job that does deliver."""
    from cron import scheduler as s
    lane = s._normalize_deliver_value(s._delivery_lane_value(job, for_failure=for_failure))
    return lane != "local" and not s._origin_unresolved(job, for_failure=for_failure)


def failure_alert(job: dict[str, Any], error: Any) -> Optional[str]:
    """The failure text of a usage failure: the one alert that opens the outage, "" (silent) while
    it is open, None for any other failure or a job whose alert reaches no chat."""
    provider = job.get(_PROVIDER)
    if not provider or not _leaves_the_host(job, for_failure=True):
        return None
    if not open_outage(provider, job):
        return ""
    from cron.scheduler import _summarize_cron_failure_for_delivery
    return _summarize_cron_failure_for_delivery(job, error) + outage_notice(provider, job.get(_WAIT))


def with_recovery_notice(job: dict[str, Any], final_response: str) -> str:
    """A successful run's text. Any success on the provider closes its outage, so the next outage
    alerts again; only a job whose report reaches a chat carries the "usage is back" notice."""
    provider = job.get(_RAN_ON)
    if not close_outage(provider) or not _leaves_the_host(job, for_failure=False):
        return final_response
    from cron.scheduler import _is_cron_silence_response
    silent = not (final_response or "").strip() or _is_cron_silence_response(final_response)
    notice = recovery_notice(provider)
    return notice if silent else f"{final_response}\n\n{notice}"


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
    except OSError as exc:  # ledger trouble must never swallow a failure alert
        logger.warning("provider outage ledger unavailable: %s", exc)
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
    except OSError as exc:  # the run succeeded; a missed "back" notice must not fail its delivery
        logger.warning("provider outage ledger unavailable: %s", exc)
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
