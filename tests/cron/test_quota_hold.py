"""A provider usage outage keeps cron schedules and alerts once (#89376; Brian 2026-12-02).

Contract (cron/provider_outage.py, cron/quota_hold.py): a failed run whose cause is a
rate-limited ``AuthError`` keeps the job's natural schedule (each fire re-checks usage, so an early
reset is honored at the next fire); the first such failure on a provider delivers one alert, later
ones deliver nothing; the first successful model run on that provider delivers one "usage is back"
notice. The hint is read only from the AuthError in the cause chain, never from arbitrary text.
"""

from datetime import datetime, timedelta, UTC
from unittest.mock import MagicMock, patch

import pytest

import cron.scheduler as sched
from cron import provider_outage as po
from cron import quota_hold as qh
from cron.jobs import create_job, get_job, mark_job_run, update_job
from hermes_cli.auth import CODEX_RATE_LIMITED_CODE, AuthError

QUOTA_MSG = "Codex provider quota exhausted (429); retry after 123518s. Credentials are still valid."


@pytest.fixture
def tmp_cron_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _quota_error() -> AuthError:
    return AuthError(QUOTA_MSG, provider="openai-codex", code=CODEX_RATE_LIMITED_CODE)


def test_quota_failure_is_read_only_from_a_rate_limited_auth_error_in_cause_chain():
    """The scheduler wraps the resolve failure in a RuntimeError ``from`` the AuthError; the
    provider and hint survive through the cause chain, and text alone (or a re-login AuthError)
    never counts as a usage outage."""
    try:
        raise RuntimeError(QUOTA_MSG) from _quota_error()
    except RuntimeError as wrapped:
        assert qh.hold_seconds_from_failure(wrapped) == 123518.0
        assert po.provider_of_failure(wrapped) == "openai-codex"

    assert qh.hold_seconds_from_failure(RuntimeError(QUOTA_MSG)) is None
    assert po.provider_of_failure(RuntimeError("HTTP 429: retry after 60s")) is None
    relogin = AuthError(QUOTA_MSG, provider="openai-codex", code="expired", relogin_required=True)
    assert qh.hold_seconds_from_failure(relogin) is None
    assert po.provider_of_failure(relogin) is None
    structured = AuthError("quota", code=CODEX_RATE_LIMITED_CODE, retry_after=900)
    assert qh.hold_seconds_from_failure(structured) == 900.0


def test_outage_alerts_once_and_recovery_notice_rides_the_first_success(tmp_cron_home):
    first, second = {"id": "a", "name": "a"}, {"id": "b", "name": "b"}
    failing = {"_quota_provider": "openai-codex", "_quota_hold_seconds": 3600.0}
    content, *_ = sched._compose_run_delivery(
        {**first, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert "Codex usage is exhausted" in content and "keep their schedules" in content
    content, *_ = sched._compose_run_delivery(
        {**second, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert content == ""

    # A run that fell back to another provider says nothing about Codex.
    content, *_ = sched._compose_run_delivery(
        {**second, "_run_provider": "openrouter"}, success=True, error=None,
        final_response="[SILENT]", output_file=None)
    assert content == "[SILENT]"
    # The first real Codex success closes the outage, even when the run itself was silent.
    content, *_ = sched._compose_run_delivery(
        {**second, "_run_provider": "openai-codex"}, success=True, error=None,
        final_response="[SILENT]", output_file=None)
    assert content == po.recovery_notice("openai-codex")
    content, *_ = sched._compose_run_delivery(
        {**first, "_run_provider": "openai-codex"}, success=True, error=None,
        final_response="report", output_file=None)
    assert content == "report"
    # A new outage alerts again.
    content, *_ = sched._compose_run_delivery(
        {**first, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert "Codex usage is exhausted" in content


def _raise_quota(**_kw):
    raise _quota_error()


def _tick(job, home, deliveries, resolve):
    """One real scheduler tick (preflight ON) with the provider resolver replaced by *resolve*; returns the
    stand-in for the run's store opener."""
    with patch("cron.scheduler._hermes_home", home), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=MagicMock()) as open_store, \
         patch("tools.mcp_tool_discovery.discover_mcp_tools", return_value=[]), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("cron.delivery_queue.enqueue",
               side_effect=lambda execution_id, jb, content, **kw: (
                   deliveries.append(content), {"status": "pending"})[1]), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.side_effect = RuntimeError("model said no")
        sched.run_one_job(dict(job))
    return open_store


def test_quota_failure_keeps_the_natural_schedule_and_clears_legacy_markers(tmp_cron_home, cron_owner):
    """A 30-minute job whose provider resolve raises the Codex quota AuthError ('retry after
    123518s') stays on its 30-minute schedule through the real scheduler tick, and the one
    delivered alert says jobs keep checking. A legacy ``quota_hold_until`` marker is cleared."""
    # A real (non-local) lane: the alert rides the durable delivery queue, whose enqueue is the seam.
    (tmp_cron_home / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n    token: xoxb-test\n", encoding="utf-8")
    job = create_job("portfolio triage", "every 30m", deliver="slack:alerts")
    job_id = job["id"]
    now = datetime.now(UTC)
    deliveries: list = []

    open_store = _tick(get_job(job_id), tmp_cron_home, deliveries, _raise_quota)
    open_store.assert_not_called()
    j = get_job(job_id)
    assert j["last_status"] == "error"
    assert len(deliveries) == 1, deliveries
    assert "keep their schedules" in str(deliveries[0])
    assert datetime.fromisoformat(j["next_run_at"]) - now < timedelta(hours=1)
    assert qh.STATE_KEY not in j
    assert not {"_quota_hold_seconds", "_quota_provider", "_run_provider"} & set(j)

    update_job(job_id, {qh.STATE_KEY: (now + timedelta(days=1)).isoformat()})
    assert mark_job_run(job_id, False, QUOTA_MSG)
    assert qh.STATE_KEY not in get_job(job_id)
