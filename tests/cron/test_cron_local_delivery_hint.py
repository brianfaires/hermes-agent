"""The cron hint only promises delivery when the job actually delivers somewhere."""

from unittest.mock import patch

import pytest

from cron.scheduler import _build_job_prompt
from cron.scheduler_prompt import _CRON_HINT, _CRON_HINT_LOCAL


def _prompt(job):
    with patch("tools.skills_tool.skill_view", return_value='{"success": false, "error": "not found"}'):
        return _build_job_prompt(job)


@pytest.mark.parametrize("deliver", [None, "", "local", ["local"], "origin"])
def test_local_job_is_told_its_response_is_only_saved(deliver):
    job = {"prompt": "report"}
    if deliver is not None:
        job["deliver"] = deliver
    result = _prompt(job)
    assert result.startswith(_CRON_HINT_LOCAL)
    assert "automatically delivered" not in result
    assert "[SILENT]" in result


def test_delivering_job_keeps_the_default_hint():
    assert _prompt({"prompt": "report", "deliver": "telegram:12345"}).startswith(_CRON_HINT)


def test_skills_job_gets_the_local_hint_too():
    assert _CRON_HINT_LOCAL in _prompt({"skills": ["ghost-skill"], "prompt": "go", "deliver": "local"})
