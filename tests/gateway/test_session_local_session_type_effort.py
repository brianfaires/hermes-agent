"""Session info for an idle Kanban/cron session reports the speed and effort its agent runs with."""

from types import SimpleNamespace

from agent.session_type_overrides import apply_session_type_overrides
from gateway.session_local import _resolve_session_effort_fields

PROFILE = {"model": {"default": "gpt-5.5", "provider": "openai"},
           "agent": {"service_tier": "fast", "reasoning_effort": "high"},
           "platform_agent_overrides": {"kanban": {"reasoning_effort": "low"}}}


class _Policy:
    follows_profile = False

    def __init__(self, source):
        self.source = source

    def effective(self, authority, secrets=False):
        return PROFILE, "gpt-5.5"

    def session_type_config(self, config):
        return apply_session_type_overrides(config, self.source)


def _fields(source):
    return _resolve_session_effort_fields(SimpleNamespace(), SimpleNamespace(source=None), None, _Policy(source))


def test_idle_kanban_session_reports_its_row_not_the_profiles_fast_tier():
    fields = _fields("kanban")
    assert fields["service_tier"] == ""
    assert fields["fast"] is False
    assert fields["reasoning_effort"] == "low"


def test_idle_chat_session_still_reports_the_profile_values():
    fields = _fields("tui")
    assert fields["service_tier"] == "priority"
    assert fields["reasoning_effort"] == "high"
