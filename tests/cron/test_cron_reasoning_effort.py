"""Per-job reasoning_effort override: store contract + scheduler precedence.

A cron job may pin its own reasoning effort, independent of global config.
Contract under test:

- Job store (cron/jobs.py): the field is validated at the storage choke
  point against the canonical Hermes effort grammar (parse_reasoning_effort
  in hermes_constants — the SAME parser every other effort surface uses).
  Garbage never persists; absent field keeps the job record byte-identical
  to pre-feature behavior. Capability clamping (xhigh on a model that caps
  at high, etc.) is intentionally NOT validated here — that is owned by the
  provider transports at send time, same as config-set effort.
- Scheduler resolution (cron/scheduler.py::_resolve_job_reasoning_config):
  a job-pinned effort wins outright over BOTH the global
  agent.reasoning_effort and per-model agent.reasoning_overrides; an absent
  field yields a result byte-identical to resolve_reasoning_config(cfg,
  model); a garbage value in a hand-edited store warns and falls back to
  config resolution instead of killing the tick.
"""

import pytest

from cron.jobs import create_job, load_jobs, update_job


@pytest.fixture()
def tmp_cron_dir(tmp_path, monkeypatch):
    """Isolate the cron store (same pattern as tests/cron/test_jobs.py)."""
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    return tmp_path / "cron"


def _create(**kw):
    kw.setdefault("prompt", "say hi")
    kw.setdefault("schedule", "every 1h")
    return create_job(**kw)


class TestJobStoreReasoningEffort:

    @pytest.mark.parametrize(
        "level",
        ["none", "xhigh"],
    )
    def test_valid_levels_stored_normalized(self, tmp_cron_dir, level):
        job = _create(reasoning_effort=level)
        assert job["reasoning_effort"] == level
        # And it round-trips through the store.
        assert load_jobs()[0]["reasoning_effort"] == level

    @pytest.mark.parametrize("raw,expected", [("HIGH", "high"), ("  high ", "high"), ("None", "none")])
    def test_spelling_normalized_lowercase_stripped(self, tmp_cron_dir, raw, expected):
        job = _create(reasoning_effort=raw)
        assert job["reasoning_effort"] == expected

    @pytest.mark.parametrize("garbage", ["turbo", "medium-plus"])
    def test_garbage_rejected_nothing_persisted(self, tmp_cron_dir, garbage):
        with pytest.raises(ValueError) as exc:
            _create(reasoning_effort=garbage)
        assert garbage in str(exc.value)
        assert load_jobs() == []

    @pytest.mark.parametrize("empty", [None, ""])
    def test_empty_means_unset(self, tmp_cron_dir, empty):
        job = _create(reasoning_effort=empty)
        assert job.get("reasoning_effort") is None

    def test_update_sets_field(self, tmp_cron_dir):
        job = _create()
        updated = update_job(job["id"], {"reasoning_effort": "xhigh"})
        assert updated["reasoning_effort"] == "xhigh"
        assert load_jobs()[0]["reasoning_effort"] == "xhigh"

    def test_update_empty_string_clears(self, tmp_cron_dir):
        job = _create(reasoning_effort="high")
        updated = update_job(job["id"], {"reasoning_effort": ""})
        assert updated["reasoning_effort"] is None

    def test_update_garbage_rejected_stored_value_untouched(self, tmp_cron_dir):
        job = _create(reasoning_effort="high")
        with pytest.raises(ValueError):
            update_job(job["id"], {"reasoning_effort": "warp9"})
        assert load_jobs()[0]["reasoning_effort"] == "high"


class TestSchedulerJobReasoningPrecedence:
    """Contract for cron/scheduler.py::_resolve_job_reasoning_config."""

    CFG = {
        "model": {"default": "anthropic/claude-opus-4.5"},
        "agent": {
            "reasoning_effort": "low",
            "reasoning_overrides": {"anthropic/claude-opus-4.5": "xhigh"},
        },
    }

    def test_job_effort_beats_global_and_per_model_override(self):
        from cron.scheduler import _resolve_job_reasoning_config

        job = {"reasoning_effort": "high"}
        result = _resolve_job_reasoning_config(job, self.CFG, "anthropic/claude-opus-4.5")
        assert result == {"enabled": True, "effort": "high"}

    def test_job_none_disables_thinking_never_reenabled_by_config(self):
        from cron.scheduler import _resolve_job_reasoning_config

        job = {"reasoning_effort": "none"}
        result = _resolve_job_reasoning_config(job, self.CFG, "anthropic/claude-opus-4.5")
        assert result == {"enabled": False}

    def test_absent_field_byte_identical_to_config_resolution(self):
        from hermes_constants import resolve_reasoning_config
        from cron.scheduler import _resolve_job_reasoning_config

        for model in ("anthropic/claude-opus-4.5", "gpt-5", ""):
            expected = resolve_reasoning_config(self.CFG, model)
            assert _resolve_job_reasoning_config({}, self.CFG, model) == expected
            assert _resolve_job_reasoning_config({"reasoning_effort": None}, self.CFG, model) == expected

    def test_garbage_in_store_warns_and_falls_back(self, caplog):
        """A hand-edited jobs.json with an invalid level must not kill the
        tick: warn, then resolve from config exactly as if unset."""
        import logging

        from hermes_constants import resolve_reasoning_config
        from cron.scheduler import _resolve_job_reasoning_config

        job = {"id": "abc123", "reasoning_effort": "turbo"}
        with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
            result = _resolve_job_reasoning_config(job, self.CFG, "gpt-5")
        assert result == resolve_reasoning_config(self.CFG, "gpt-5")
        assert any("turbo" in r.message for r in caplog.records)

    def test_job_effort_is_model_independent(self):
        """Pinned effort governs whichever model actually runs (auth fallback
        can swap the model after resolution) — the job pins intent, the
        transport clamps capability."""
        from cron.scheduler import _resolve_job_reasoning_config

        job = {"reasoning_effort": "ultra"}
        for model in ("gpt-5.6-sol", "x-ai/grok-4", "gemini-3-pro", ""):
            assert _resolve_job_reasoning_config(job, self.CFG, model) == {
                "enabled": True,
                "effort": "ultra",
            }


class TestCronjobToolReasoningEffort:
    """The model tool READS the field (list surfacing) but must never WRITE
    it: models don't make model-configuration decisions (standing policy —
    the only exception is user-defined profile selection). The pin is set
    via `hermes cron create/edit --reasoning-effort` only."""

    def test_format_job_surfaces_pin_when_set(self, tmp_cron_dir):
        import json

        from tools.cronjob_tools import cronjob

        _create(reasoning_effort="high")
        listed = json.loads(cronjob(action="list"))["jobs"][0]
        assert listed["reasoning_effort"] == "high"

    def test_format_job_omits_field_when_unset(self, tmp_cron_dir):
        import json

        from tools.cronjob_tools import cronjob

        _create()
        listed = json.loads(cronjob(action="list"))["jobs"][0]
        assert "reasoning_effort" not in listed

    def _tool_handler(self):
        import tools.cronjob_tools as mod

        return mod.registry._tools["cronjob_manage"].handler


    def test_tool_dispatch_drops_reasoning_effort_arg(self, tmp_cron_dir):
        """Even if a model hallucinates the argument, dispatch ignores it:
        the created job must carry NO pin."""
        import json

        out = json.loads(
            self._tool_handler()(
                {
                    "action": "create",
                    "prompt": "daily digest",
                    "schedule": "every 1h",
                    "reasoning_effort": "max",
                }
            )
        )
        assert out["success"] is True
        assert load_jobs()[0].get("reasoning_effort") is None


class TestCronSessionTypeOverrides:
    """``platform_agent_overrides.cron``: a fire runs normal speed by default even when the profile
    runs fast; its row sets tier and effort under a per-job pin (cron/scheduler.py)."""

    ROUTE = {"provider": "openai", "base_url": "https://api.openai.com/v1", "api_mode": "chat_completions"}

    def _agent_kwargs(self, cfg, runtime=None, job=None):
        return self._build(cfg, runtime, job)[0]

    def _build(self, cfg, runtime=None, job=None):
        """``(kwargs, agent)`` that ``_construct_cron_agent`` builds for *job* under *cfg*."""
        from types import SimpleNamespace

        from cron.scheduler import _CronAgentSetup, _construct_cron_agent, _resolve_job_reasoning_config

        built = {}

        def agent_class(**kw):
            built.update(kw)
            return SimpleNamespace(model=kw["model"], reasoning_config=kw["reasoning_config"])

        setup = _CronAgentSetup(model="gpt-5.5", runtime=dict(runtime or self.ROUTE))
        setup.reasoning_config = _resolve_job_reasoning_config(job or {"id": "j"}, cfg, "gpt-5.5")
        agent = _construct_cron_agent(agent_class, job or {"id": "j"}, cfg, setup,
                                      workdir=None, session_id="s", session_db=None)
        return built, agent

    @pytest.mark.parametrize("row, point", [({"compression_threshold_tokens": 700_000}, 700_000), ({}, 500_000)])
    def test_fire_compacts_at_its_rows_point_else_at_the_profiles(self, row, point):
        from types import SimpleNamespace

        from agent.context_compressor import ContextCompressor
        from cron.scheduler import _CronAgentSetup, _construct_cron_agent

        def agent_class(**kw):
            return SimpleNamespace(model=kw["model"], context_compressor=ContextCompressor(
                model=kw["model"], threshold_tokens_cap=500_000, config_context_length=1_000_000, quiet_mode=True))

        agent = _construct_cron_agent(
            agent_class, {"id": "j"}, {"platform_agent_overrides": {"cron": row}},
            _CronAgentSetup(model="gpt-5.5", runtime=dict(self.ROUTE)), workdir=None, session_id="s", session_db=None)
        assert agent.context_compressor.threshold_tokens == point

    def test_fire_runs_normal_speed_when_the_profile_runs_fast(self):
        built = self._agent_kwargs({"agent": {"service_tier": "fast"}})
        assert built["service_tier"] is None
        assert built["request_overrides"] is None

    def test_fire_runs_fast_when_its_row_opts_in(self):
        built = self._agent_kwargs({"agent": {"service_tier": ""},
                                    "platform_agent_overrides": {"cron": {"service_tier": "fast"}}})
        assert built["service_tier"] == "priority"
        assert built["request_overrides"] == {"service_tier": "priority"}

    def test_fast_overrides_layer_over_the_routes_own(self):
        runtime = {**self.ROUTE, "request_overrides": {"extra_body": {"x": 1}}}
        built = self._agent_kwargs({"platform_agent_overrides": {"cron": {"service_tier": "fast"}}}, runtime)
        assert built["request_overrides"] == {"extra_body": {"x": 1}, "service_tier": "priority"}
        assert self._agent_kwargs({}, runtime)["request_overrides"] == {"extra_body": {"x": 1}}

    def test_job_pin_beats_the_row_which_beats_the_global_effort(self):
        from cron.scheduler import _resolve_job_reasoning_config

        cfg = {"agent": {"reasoning_effort": "high"}, "platform_agent_overrides": {"cron": {"reasoning_effort": "low"}}}
        assert _resolve_job_reasoning_config({}, cfg, "gpt-5.5") == {"enabled": True, "effort": "low"}
        assert _resolve_job_reasoning_config({"reasoning_effort": "xhigh"}, cfg, "gpt-5.5") == {
            "enabled": True, "effort": "xhigh"}
        per_model = {**cfg, "agent": {**cfg["agent"], "reasoning_overrides": {"gpt-5.5": "medium"}}}
        assert _resolve_job_reasoning_config({}, per_model, "gpt-5.5") == {"enabled": True, "effort": "medium"}

    @staticmethod
    def _take_over(agent, model, monkeypatch, profile):
        """A fallback-model takeover's effort step, with *profile* as the profile's bare config."""
        from agent.chat_completion_helpers import _reresolve_fallback_reasoning_config

        monkeypatch.setattr("hermes_cli.config.load_config", lambda: profile)
        agent.model = model
        _reresolve_fallback_reasoning_config(agent)
        return agent.reasoning_config

    PROFILE = {"agent": {"reasoning_effort": "high"}}

    def test_fallback_takeover_keeps_the_jobs_pinned_effort(self, monkeypatch):
        _, agent = self._build(self.PROFILE, job={"id": "j", "reasoning_effort": "xhigh"})
        assert agent.reasoning_config == {"enabled": True, "effort": "xhigh"}
        assert self._take_over(agent, "claude-sonnet-5", monkeypatch, self.PROFILE) == {
            "enabled": True, "effort": "xhigh"}

    def test_fallback_takeover_keeps_the_cron_rows_effort(self, monkeypatch):
        cfg = {**self.PROFILE, "platform_agent_overrides": {"cron": {"reasoning_effort": "low"}}}
        _, agent = self._build(cfg)
        assert agent.reasoning_config == {"enabled": True, "effort": "low"}
        assert self._take_over(agent, "claude-sonnet-5", monkeypatch, cfg) == {"enabled": True, "effort": "low"}

    def test_fallback_takeover_still_honours_the_fallback_models_own_override(self, monkeypatch):
        """Unpinned, the fallback model resolves like the primary did: its per-model entry beats the row."""
        cfg = {"agent": {"reasoning_effort": "high", "reasoning_overrides": {"claude-sonnet-5": "minimal"}},
               "platform_agent_overrides": {"cron": {"reasoning_effort": "low"}}}
        _, agent = self._build(cfg)
        assert self._take_over(agent, "claude-sonnet-5", monkeypatch, cfg) == {"enabled": True, "effort": "minimal"}

    def test_fire_gets_every_provider_routing_key_chat_gets(self):
        routing = {"only": ["Anthropic"], "ignore": ["DeepInfra"], "order": ["Anthropic"], "sort": "price",
                   "require_parameters": True, "data_collection": "deny"}
        built = self._agent_kwargs({"provider_routing": routing, "openrouter": {"min_coding_score": 0.8}})
        assert {k: built.get(k) for k in ("providers_allowed", "providers_ignored", "providers_order", "provider_sort",
                                          "provider_require_parameters", "provider_data_collection",
                                          "openrouter_min_coding_score")} == {
            "providers_allowed": ["Anthropic"], "providers_ignored": ["DeepInfra"], "providers_order": ["Anthropic"],
            "provider_sort": "price", "provider_require_parameters": True, "provider_data_collection": "deny",
            "openrouter_min_coding_score": 0.8}

    def test_fire_routing_matches_the_managed_worker_helper(self):
        """One helper for both surfaces: a key added for chat/Kanban reaches cron too."""
        from gateway.session_worker_construct import provider_routing_kwargs

        cfg = {"provider_routing": {"only": ["A"], "require_parameters": True}, "openrouter": {"min_coding_score": 7}}
        built = self._agent_kwargs(cfg)
        expected = provider_routing_kwargs(cfg)
        assert expected["openrouter_min_coding_score"] is None  # out of range = unset, as for chat
        assert {k: built[k] for k in expected} == expected
