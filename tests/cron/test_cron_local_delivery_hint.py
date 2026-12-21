"""The cron hint only promises delivery when the job actually delivers somewhere."""

from unittest.mock import patch

import pytest

from cron import scheduler_prompt
from cron.local_delivery_hint import delivery_hint
from cron.scheduler import _build_job_prompt

LOCAL_HINT = delivery_hint({"deliver": "local"}, scheduler_prompt._CRON_HINT)


def _prompt(job):
    with patch("tools.skills_tool.skill_view", return_value='{"success": false, "error": "not found"}'):
        return _build_job_prompt(job)


@pytest.mark.parametrize("deliver", [None, "", "local", ["local"]])
def test_local_job_is_told_its_response_is_only_saved(deliver):
    job = {"prompt": "report"}
    if deliver is not None:
        job["deliver"] = deliver
    result = _prompt(job)
    assert "automatically delivered" not in result
    assert "only saved locally" in result
    assert result.startswith(LOCAL_HINT)
    assert "[SILENT]" in result


def test_delivering_job_keeps_the_default_hint():
    assert _prompt({"prompt": "report", "deliver": "telegram:12345"}).startswith(scheduler_prompt._CRON_HINT)


def test_skills_job_gets_the_local_hint_too():
    result = _prompt({"skills": ["ghost-skill"], "prompt": "go", "deliver": "local"})
    assert "automatically delivered" not in result
    assert LOCAL_HINT in result
