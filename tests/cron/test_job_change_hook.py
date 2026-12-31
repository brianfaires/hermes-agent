"""``cron_job_changed``: observers hear about job definition changes, never per-run bookkeeping."""
import pytest

from cron import jobs
from cron.plugin_api import ensure_named_job
from hermes_cli.plugins import PluginManager


@pytest.fixture
def manager(monkeypatch, tmp_path):
    mgr = PluginManager()
    mgr._discovered = True
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager", lambda: mgr)
    with jobs.use_cron_store(tmp_path):
        yield mgr


@pytest.fixture
def calls(manager):
    seen = []
    # The third item shows the change is already on disk when the hook runs.
    manager._hooks["cron_job_changed"] = [
        lambda job_id, action, **_kw: seen.append((job_id, action, jobs.get_job(job_id) is not None))]
    return seen


def test_create_edit_pause_resume_and_remove_each_fire_once(calls):
    job_id = jobs.create_job("say hi", "0 9 * * *", name="morning")["id"]
    jobs.update_job(job_id, {"name": "renamed"})
    jobs.pause_job(job_id)
    jobs.resume_job(job_id)
    assert jobs.remove_job(job_id) is True
    assert calls == [(job_id, "create", True)] + [(job_id, "update", True)] * 3 + [(job_id, "remove", False)]


def test_bookkeeping_and_missing_jobs_do_not_fire(calls):
    job_id = jobs.create_job("say hi", "0 9 * * *")["id"]
    calls.clear()
    jobs.update_job(job_id, {"last_delivery_error": "timeout"})
    assert jobs.update_job("nope", {"name": "x"}) is None
    assert jobs.remove_job("nope") is False
    assert calls == []


def test_a_raising_observer_does_not_undo_the_change(manager):
    def boom(**_kw):
        raise RuntimeError("observer broke")

    manager._hooks["cron_job_changed"] = [boom]
    job_id = jobs.create_job("say hi", "0 9 * * *")["id"]
    assert jobs.get_job(job_id)["id"] == job_id


RECORDER = """
from hermes_constants import get_hermes_home


def register(ctx):
    def changed(job_id, action, **_kw):
        (get_hermes_home() / "seen.txt").write_text(f"{action} {job_id}")
    ctx.register_hook("cron_job_changed", changed)
"""


def test_a_job_made_for_another_home_is_told_to_that_homes_plugins_only(tmp_path, monkeypatch):
    """Real discovery, in a home whose name holds a literal ``$NAME`` that expands to a second home."""
    monkeypatch.setenv("HOOK_PROFILE", "other")
    monkeypatch.setenv("HOOK_PROFILE_NAME", "$HOOK_PROFILE")
    target, other = tmp_path / "$HOOK_PROFILE", tmp_path / "other"
    for home in (target, other):
        plugin = home / "plugins" / "recorder"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text("name: recorder\nversion: 1.0.0\ndescription: x\n", encoding="utf-8")
        (plugin / "__init__.py").write_text(RECORDER, encoding="utf-8")
        (home / "config.yaml").write_text("plugins:\n  enabled: [recorder]\n", encoding="utf-8")

    job = ensure_named_job("follow-up", prompt="p", schedule="every 1h", home=tmp_path / "$HOOK_PROFILE_NAME")

    assert (target / "seen.txt").read_text(encoding="utf-8") == f"create {job['id']}"
    assert sorted(p.name for p in other.iterdir()) == ["config.yaml", "plugins"]
