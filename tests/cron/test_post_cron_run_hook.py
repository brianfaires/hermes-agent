"""``post_cron_run``: observer fired once per completed cron run, after delivery.

Both execution paths run ``_run_one_job_body``: the in-process fire (outside a managed gateway) and
the restart-safe external worker (``python -m cron.scheduler --external-worker-file``), which
discovers the OWNING profile's plugins before it runs the job.
"""
import json
import threading
import time

import pytest

import cron.scheduler as s
from hermes_cli.plugins import PluginManager, _reset_plugin_managers_for_tests
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

JOB = {"id": "hooked", "name": "t", "deliver": "telegram"}


@pytest.fixture
def manager(monkeypatch):
    mgr = PluginManager()
    monkeypatch.setattr("hermes_cli.plugins.get_plugin_manager", lambda: mgr)
    monkeypatch.setattr("hermes_cli.plugins._resolve_hook_callback_timeout", lambda: 0.3)
    return mgr


@pytest.fixture
def pipeline(monkeypatch):
    state = {"success": True, "error": None, "final": "the answer", "events": []}

    monkeypatch.setattr(
        s, "run_job",
        lambda job, **_kw: (state["success"], "out", state["final"], state["error"]))
    monkeypatch.setattr(s, "save_job_output", lambda jid, out: f"/tmp/{jid}.txt")
    monkeypatch.setattr(
        "cron.delivery_queue.enqueue",
        lambda *a, **kw: state["events"].append("deliver") or {"status": "pending"})
    monkeypatch.setattr(
        s, "mark_job_run", lambda jid, ok, *a, **kw: state["events"].append(("mark", ok)))
    return state


def test_fires_once_after_delivery_with_success_kwargs(manager, pipeline):
    seen = []

    def hook(**kw):
        pipeline["events"].append("hook")
        seen.append(kw)

    manager._hooks["post_cron_run"] = [hook]

    assert s.run_one_job(dict(JOB)) is True

    assert len(seen) == 1
    kw = seen[0]
    assert kw["job_id"] == "hooked"
    assert kw["execution_id"]
    assert kw["success"] is True
    assert kw["error"] is None
    assert kw["final_response"] == "the answer"
    assert str(kw["output_file"]) == "/tmp/hooked.txt"
    assert pipeline["events"].index("deliver") < pipeline["events"].index("hook")


def test_fires_once_for_failed_run_with_error(manager, pipeline):
    pipeline.update(success=False, error="model exploded", final="")
    seen = []
    manager._hooks["post_cron_run"] = [lambda **kw: seen.append(kw)]

    s.run_one_job(dict(JOB))

    assert len(seen) == 1
    assert seen[0]["success"] is False
    assert seen[0]["error"] == "model exploded"
    assert seen[0]["job_id"] == "hooked"


def test_raising_hook_does_not_break_the_run(manager, pipeline):
    calls = []

    def boom(**_kw):
        calls.append(1)
        raise RuntimeError("plugin blew up")

    manager._hooks["post_cron_run"] = [boom]

    assert s.run_one_job(dict(JOB)) is True
    assert calls == [1]
    assert ("mark", True) in pipeline["events"]


def test_hanging_hook_is_bounded_by_hook_callback_timeout(manager, pipeline):
    release = threading.Event()
    entered = threading.Event()

    def hang(**_kw):
        entered.set()
        release.wait(10)

    manager._hooks["post_cron_run"] = [hang]

    started = time.monotonic()
    try:
        assert s.run_one_job(dict(JOB)) is True
    finally:
        release.set()

    assert time.monotonic() - started < 5
    assert entered.is_set()
    assert ("mark", True) in pipeline["events"]


def test_hook_runs_inside_the_jobs_profile_home(manager, pipeline, tmp_path):
    profile_home = tmp_path / "profile-b"
    profile_home.mkdir()
    homes = []
    manager._hooks["post_cron_run"] = [lambda **_kw: homes.append(get_hermes_home())]

    token = set_hermes_home_override(str(profile_home))
    try:
        s.run_one_job(dict(JOB))
    finally:
        reset_hermes_home_override(token)

    assert homes == [profile_home]


def test_empty_response_run_fires_once_as_failure(manager, pipeline):
    pipeline.update(final="   ")
    seen = []
    manager._hooks["post_cron_run"] = [lambda **kw: seen.append(kw)]

    s.run_one_job(dict(JOB))

    assert len(seen) == 1
    assert seen[0]["success"] is False
    assert seen[0]["error"]


def test_plugin_discovery_failure_does_not_stop_the_run(pipeline, monkeypatch):
    def broken_discovery(_name):
        raise RuntimeError("plugin registry unreadable")

    monkeypatch.setattr("hermes_cli.plugins.has_hook", broken_discovery)

    assert s.run_one_job(dict(JOB)) is True
    assert "deliver" in pipeline["events"] and ("mark", True) in pipeline["events"]


def test_shutdown_interrupted_run_does_not_fire(manager, pipeline, monkeypatch):
    seen = []
    manager._hooks["post_cron_run"] = [lambda **kw: seen.append(kw)]
    monkeypatch.setattr(s, "_consume_interrupted_flag", lambda *a, **kw: True)

    s.run_one_job(dict(JOB))

    assert seen == []


@pytest.fixture
def worker_profile(tmp_path, monkeypatch):
    """A launch home with no plugins and a profile home whose enabled plugin records every call."""
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    profile = tmp_path / "profile"
    plugin = profile / "plugins" / "cron-probe"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text("name: cron-probe\nversion: 1.0.0\n")
    (plugin / "__init__.py").write_text(
        "import json\n"
        "from hermes_constants import get_hermes_home\n"
        "def _record(**kw):\n"
        "    with open(get_hermes_home() / 'post_cron_run.jsonl', 'a') as f:\n"
        "        f.write(json.dumps(kw, default=str) + '\\n')\n"
        "def register(ctx):\n"
        "    ctx.register_hook('post_cron_run', _record)\n")
    (profile / "config.yaml").write_text("plugins:\n  enabled: [cron-probe]\n")
    yield profile
    _reset_plugin_managers_for_tests()


def test_external_worker_fires_once_with_the_owning_profiles_plugins(worker_profile, pipeline, tmp_path, monkeypatch):
    """The restart-safe worker process runs the job: the hook must fire there, once, after delivery."""
    monkeypatch.setattr(
        "cron.executions.adopt_claimed_execution",
        lambda execution_id: {"id": execution_id, "status": "running"})
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"job": dict(JOB, execution_id="exec-1"), "profile_home": str(worker_profile)}))

    assert s._run_external_worker_payload(payload, tmp_path / "exec-1.ready") is True

    calls = [json.loads(line) for line in (worker_profile / "post_cron_run.jsonl").read_text().splitlines()]
    assert [(c["job_id"], c["execution_id"], c["success"], c["final_response"]) for c in calls] == [
        ("hooked", "exec-1", True, "the answer")]
    assert calls[0]["output_file"] == "/tmp/hooked.txt"
    assert "deliver" in pipeline["events"]
    assert not (tmp_path / "launch" / "post_cron_run.jsonl").exists()
