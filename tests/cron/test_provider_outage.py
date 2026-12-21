"""A provider usage outage keeps cron schedules and alerts once (#89376; Brian 2026-12-02).

Contract (cron/provider_outage.py): a failed run whose cause is a
rate-limited ``AuthError`` keeps the job's natural schedule (each fire re-checks usage, so an early
reset is honored at the next fire); the first such failure on a provider delivers one alert, later
ones deliver nothing; the first successful model run on that provider delivers one "usage is back"
notice. The outage lives in ``cron/provider_outages.json``. The provider and wait hint are read
only from the AuthError in the cause chain, never from arbitrary text.

Two rate-limited shapes reach cron: the Codex quota 429 (``CODEX_RATE_LIMITED_CODE``, with a
``retry after`` hint) and a fully benched Anthropic login pool (``MODEL_RATE_LIMITED_CODE``, no
hint; one or several logins, provider-wide or for one model).
"""

import json
from datetime import datetime, timedelta, UTC
from unittest.mock import MagicMock, patch

import pytest

import run_agent  # a first import inside a test would read the checkout's git dir, which the home guard refuses
import cron.scheduler as sched
import persistence_assembly
from cron import provider_outage as po
from cron import quota_hold as qh
from cron.jobs import create_job, get_job, mark_job_run, update_job
from hermes_cli.auth import CODEX_RATE_LIMITED_CODE, MODEL_RATE_LIMITED_CODE, AuthError

QUOTA_MSG = "Codex provider quota exhausted (429); retry after 123518s. Credentials are still valid."
BENCH_MSG = ("Every Anthropic credential is rate-limited for claude-opus-4 until 14:00; "
             "other Claude models remain available (see `hermes auth list`).")


@pytest.fixture
def tmp_cron_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _quota_error() -> AuthError:
    return AuthError(QUOTA_MSG, provider="openai-codex", code=CODEX_RATE_LIMITED_CODE)


def _bench_error() -> AuthError:
    return AuthError(BENCH_MSG, provider="anthropic", code=MODEL_RATE_LIMITED_CODE)


def _ledger(home):
    path = home / "cron" / "provider_outages.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_quota_failure_is_read_only_from_a_rate_limited_auth_error_in_cause_chain():
    """The scheduler wraps the resolve failure in a RuntimeError ``from`` the AuthError; the
    provider and hint survive through the cause chain, and text alone (or a re-login or
    missing-credential AuthError) never counts as a usage outage."""
    try:
        raise RuntimeError(QUOTA_MSG) from _quota_error()
    except RuntimeError as wrapped:
        assert qh.hold_seconds_from_failure(wrapped) == 123518.0
        assert po.provider_of_failure(wrapped) == "openai-codex"
    try:
        raise RuntimeError(BENCH_MSG) from _bench_error()
    except RuntimeError as wrapped:
        assert po.provider_of_failure(wrapped) == "anthropic"
        assert qh.hold_seconds_from_failure(wrapped) is None  # a bench names no wait in seconds

    assert qh.hold_seconds_from_failure(RuntimeError(QUOTA_MSG)) is None
    assert po.provider_of_failure(RuntimeError("HTTP 429: retry after 60s")) is None
    relogin = AuthError(QUOTA_MSG, provider="openai-codex", code="expired", relogin_required=True)
    assert qh.hold_seconds_from_failure(relogin) is None
    assert po.provider_of_failure(relogin) is None
    assert po.provider_of_failure(AuthError("No Anthropic credentials found", provider="anthropic")) is None
    structured = AuthError("quota", code=CODEX_RATE_LIMITED_CODE, retry_after=900)
    assert qh.hold_seconds_from_failure(structured) == 900.0
    # A short Nous token-refresh 429 is rate-limited but not a usage outage: upstream alerting.
    nous = AuthError("Nous Portal rate limited the token refresh; try again shortly.",
                     provider="nous", code=MODEL_RATE_LIMITED_CODE)
    try:
        raise RuntimeError("refresh") from nous
    except RuntimeError as wrapped:
        assert po.provider_of_failure(wrapped) is None


def test_outage_alerts_once_and_recovery_notice_rides_the_first_success(tmp_cron_home):
    first = {"id": "a", "name": "a", "deliver": "slack:alerts"}
    second = {"id": "b", "name": "b", "deliver": "slack:alerts"}
    failing = {"_quota_provider": "openai-codex", "_quota_wait_seconds": 3600.0}
    content, *_ = sched._compose_run_delivery(
        {**first, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert "Codex usage is exhausted" in content and "keep their schedules" in content
    assert "about 1.0h" in content
    assert set(_ledger(tmp_cron_home)) == {"openai-codex"}
    assert _ledger(tmp_cron_home)["openai-codex"]["job"] == "a"
    assert datetime.fromisoformat(_ledger(tmp_cron_home)["openai-codex"]["since"])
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
    assert _ledger(tmp_cron_home) == {}
    content, *_ = sched._compose_run_delivery(
        {**first, "_run_provider": "openai-codex"}, success=True, error=None,
        final_response="report", output_file=None)
    assert content == "report"
    # A new outage alerts again.
    content, *_ = sched._compose_run_delivery(
        {**first, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert "Codex usage is exhausted" in content


def test_recovery_notice_is_appended_to_a_real_report(tmp_cron_home):
    assert po.open_outage("anthropic", {"id": "a"})
    content, *_ = sched._compose_run_delivery(
        {"id": "b", "name": "b", "deliver": "slack:alerts", "_run_provider": "anthropic"}, success=True,
        error=None, final_response="report", output_file=None)
    assert content == f"report\n\n{po.recovery_notice('anthropic')}"


def test_a_job_that_delivers_nowhere_opens_no_outage_but_its_success_closes_one(tmp_cron_home):
    """A ``deliver: local`` job's notice never leaves the box, so it never opens an outage: its
    alert would be the only one and every job that does deliver would stay silent. Its success
    still closes an open outage (silently), so the next outage alerts again."""
    failing = {"_quota_provider": "openai-codex", "_quota_wait_seconds": 3600.0}
    content, *_ = sched._compose_run_delivery(
        {"id": "a", "name": "a", "deliver": "local", **failing}, success=False, error=QUOTA_MSG,
        final_response="", output_file=None)
    assert content and "keep their schedules" not in content
    assert _ledger(tmp_cron_home) == {}

    content, *_ = sched._compose_run_delivery(
        {"id": "b", "name": "b", "deliver": "slack:alerts", **failing}, success=False, error=QUOTA_MSG,
        final_response="", output_file=None)
    assert "Codex usage is exhausted" in content

    content, *_ = sched._compose_run_delivery(
        {"id": "a", "name": "a", "deliver": "local", "_run_provider": "openai-codex"}, success=True,
        error=None, final_response="report", output_file=None)
    assert content == "report"
    assert _ledger(tmp_cron_home) == {}
    content, *_ = sched._compose_run_delivery(
        {"id": "b", "name": "b", "deliver": "slack:alerts", **failing}, success=False, error=QUOTA_MSG,
        final_response="", output_file=None)
    assert "Codex usage is exhausted" in content


def test_a_failure_only_chat_job_alerts_each_outage(tmp_cron_home):
    """``deliver: local`` + ``failure_deliver: <chat>`` (tell me only when it breaks): the job opens
    the outage through its failure lane, its own success closes it, and the next outage alerts."""
    job = {"id": "a", "name": "a", "deliver": "local", "failure_deliver": "slack:alerts"}
    failing = {"_quota_provider": "openai-codex"}
    for _ in range(2):
        content, *_ = sched._compose_run_delivery(
            {**job, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
        assert "Codex usage is exhausted" in content
        content, *_ = sched._compose_run_delivery(
            {**job, **failing}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
        assert content == ""
        content, *_ = sched._compose_run_delivery(
            {**job, "_run_provider": "openai-codex"}, success=True, error=None,
            final_response="report", output_file=None)
        assert content == "report"
        assert _ledger(tmp_cron_home) == {}


def test_a_failure_lane_counts_for_the_alert(tmp_cron_home):
    """A local job that routes its failures to a chat (``failure_deliver``) does deliver the alert."""
    content, *_ = sched._compose_run_delivery(
        {"id": "a", "name": "a", "deliver": "local", "failure_deliver": "slack:alerts",
         "_quota_provider": "openai-codex"}, success=False, error=QUOTA_MSG, final_response="", output_file=None)
    assert "Codex usage is exhausted" in content


def test_outages_are_per_provider(tmp_cron_home):
    """A Codex outage and an Anthropic outage each alert once; closing one leaves the other."""
    assert po.open_outage("openai-codex", {"id": "a"})
    assert po.open_outage("anthropic", {"id": "b"})
    assert not po.open_outage("anthropic", {"id": "c"})
    assert po.close_outage("openai-codex")
    assert not po.close_outage("openai-codex")
    assert set(_ledger(tmp_cron_home)) == {"anthropic"}
    assert not po.close_outage(None) and not po.close_outage("")


def test_a_corrupt_ledger_never_swallows_the_alert(tmp_cron_home):
    """An unreadable ledger reads as no open outage: the failure still alerts, and the rewrite
    leaves a well-formed ledger behind."""
    (tmp_cron_home / "cron").mkdir()
    (tmp_cron_home / "cron" / "provider_outages.json").write_text("{not json", encoding="utf-8")
    assert po.open_outage("openai-codex", {"id": "a"})
    assert set(_ledger(tmp_cron_home)) == {"openai-codex"}


def test_an_unwritable_ledger_still_alerts(tmp_cron_home):
    """Ledger trouble must never swallow a failure alert (it may repeat instead)."""
    (tmp_cron_home / "cron").write_text("a file where the cron dir belongs", encoding="utf-8")
    assert po.open_outage("openai-codex", {"id": "a"})
    assert not po.close_outage("openai-codex")


def _raise_quota(**_kw):
    raise _quota_error()


def _raise_bench(**_kw):
    raise _bench_error()


def _raise_missing(**_kw):
    raise AuthError("No Anthropic credentials found", provider="anthropic")


def _tick(job, home, deliveries, resolve, response=None):
    """One real scheduler tick (preflight ON) with the provider resolver replaced by *resolve*; returns the
    stand-in for the run's store opener. *response*: the agent's answer (else the run raises), on a
    real store."""
    store = {"return_value": MagicMock()} if response is None else {"wraps": persistence_assembly.open_persistence}
    with patch("cron.scheduler._hermes_home", home), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", **store) as open_store, \
         patch("tools.mcp.manager.discover_mcp_tools", return_value=[]), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("cron.delivery_queue.enqueue",
               side_effect=lambda execution_id, jb, content, **kw: (
                   deliveries.append(content), {"status": "pending"})[1]), \
         patch("run_agent.AIAgent") as agent_cls:
        if response is None:
            agent_cls.return_value.run_conversation.side_effect = RuntimeError("model said no")
        else:
            agent_cls.return_value.run_conversation.return_value = {"final_response": response}
        sched.run_one_job(dict(job))
    return open_store


def _slack_job(home, name):
    # A real (non-local) lane: the alert rides the durable delivery queue, whose enqueue is the seam.
    (home / "config.yaml").write_text(
        "platforms:\n  slack:\n    enabled: true\n    token: xoxb-test\n", encoding="utf-8")
    return create_job(name, "every 30m", deliver="slack:alerts")["id"]


@pytest.mark.parametrize("resolve,provider", [(_raise_quota, "openai-codex"), (_raise_bench, "anthropic")])
def test_usage_failure_keeps_the_natural_schedule_and_alerts_once(tmp_cron_home, cron_owner, resolve, provider):
    """A 30-minute job whose provider resolve raises a rate-limited AuthError (the Codex quota
    'retry after 123518s', or a fully benched Anthropic pool) stays on its 30-minute schedule
    through the real scheduler tick: no ``quota_hold_until`` park, one delivered alert saying jobs
    keep checking, and the outage is recorded. A sibling job failing the same way stays silent."""
    job_id = _slack_job(tmp_cron_home, "portfolio triage")
    sibling_id = create_job("inbox sweep", "every 30m", deliver="slack:alerts")["id"]
    now = datetime.now(UTC)
    deliveries: list = []

    open_store = _tick(get_job(job_id), tmp_cron_home, deliveries, resolve)
    open_store.assert_not_called()  # the provider resolve fails before the run opens its store
    j = get_job(job_id)
    assert j["last_status"] == "error"
    assert len(deliveries) == 1, deliveries
    assert "keep their schedules" in str(deliveries[0])
    assert datetime.fromisoformat(j["next_run_at"]) - now < timedelta(hours=1)
    assert qh.STATE_KEY not in j
    assert not {"_quota_wait_seconds", "_quota_provider", "_run_provider"} & set(j)
    assert set(_ledger(tmp_cron_home)) == {provider}

    _tick(get_job(sibling_id), tmp_cron_home, deliveries, resolve)
    assert len(deliveries) == 1, deliveries
    assert get_job(sibling_id)["last_status"] == "error"
    assert datetime.fromisoformat(get_job(sibling_id)["next_run_at"]) - now < timedelta(hours=1)


def test_usage_back_notice_after_a_successful_run_on_the_provider(tmp_cron_home, cron_owner):
    """The run-side provider verdict crosses the owner boundary: the first successful run that
    resolved through the exhausted provider closes the outage and says so, once."""
    job_id = _slack_job(tmp_cron_home, "portfolio triage")
    deliveries: list = []
    _tick(get_job(job_id), tmp_cron_home, deliveries, _raise_quota)
    assert len(deliveries) == 1

    runtime = {"provider": "openai-codex", "api_key": "k", "base_url": "https://chatgpt.com/backend-api/codex",
               "api_mode": "codex_responses"}
    _tick(get_job(job_id), tmp_cron_home, deliveries, lambda **_kw: dict(runtime), response="all quiet")
    assert len(deliveries) == 2, deliveries
    assert str(deliveries[1]).endswith(po.recovery_notice("openai-codex"))
    assert "all quiet" in str(deliveries[1])
    assert _ledger(tmp_cron_home) == {}

    _tick(get_job(job_id), tmp_cron_home, deliveries, lambda **_kw: dict(runtime), response="all quiet")
    assert po.recovery_notice("openai-codex") not in str(deliveries[2])


def test_non_rate_limit_failure_keeps_upstream_alerting(tmp_cron_home, cron_owner):
    """A missing credential is not a usage outage: it opens no outage and alerts like any failure."""
    job_id = _slack_job(tmp_cron_home, "portfolio triage")
    deliveries: list = []
    _tick(get_job(job_id), tmp_cron_home, deliveries, _raise_missing)
    assert len(deliveries) == 1, deliveries
    assert "keep their schedules" not in str(deliveries[0])
    assert _ledger(tmp_cron_home) == {}


def test_legacy_hold_marker_is_cleared_by_the_next_run(tmp_cron_home):
    """Jobs parked before the change carry ``quota_hold_until``; a quota failure no longer parks,
    and the next recorded run clears the stale marker without moving the schedule."""
    job_id = create_job("portfolio triage", "every 30m")["id"]
    now = datetime.now(UTC)
    update_job(job_id, {qh.STATE_KEY: (now + timedelta(days=1)).isoformat()})
    assert mark_job_run(job_id, False, QUOTA_MSG)
    j = get_job(job_id)
    assert qh.STATE_KEY not in j
    assert datetime.fromisoformat(j["next_run_at"]) - now < timedelta(hours=1)
