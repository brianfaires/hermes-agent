"""Fork CI keeps server and Home Assistant/Apple contracts while omitting unused suites.

On brianfaires/hermes-agent, ci.yaml defaults to the headless Ubuntu suite (``headless-tests``)
with the exclusions in scripts/ci/headless-test-exclusions.txt; a full_qualification or release
run opts back into upstream's classifier and broad lanes. Every other repository is unaffected.
"""
from argparse import Namespace
from pathlib import Path
import json
import os
import subprocess
import sys

import pytest
import hermes_yaml as yaml

from scripts.run_tests_parallel import _select_files
from tests.ci import _gha_expr as gha


ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "scripts" / "ci" / "headless-test-exclusions.txt"
CI = ROOT / ".github" / "workflows" / "ci.yaml"
FORK = "brianfaires/hermes-agent"


def _policy_lines():
    return [line for line in POLICY.read_text().splitlines() if line.strip() and not line.startswith("#")]


def _select(root, paths, exclusions=None, named=()):
    """The files the runner keeps: discovered under tests/, or only ``named`` when given."""
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    # Read the checked-in data that the workflow passes to the canonical runner.
    if exclusions is None:
        exclusions = _policy_lines()
    args = Namespace(files=None, files_from=None, paths="tests", paths_positional=list(named),
                     include_integration=False, require_paths=False)
    selected, _roots = _select_files(args, exclusions, root)
    return {str(path.relative_to(root)) for path in selected}


def _headless_step(workflow, name="Run the headless Ubuntu suite"):
    return next(step for step in workflow["jobs"]["headless-tests"]["steps"] if step.get("name") == name)


def _fake_runner(root):
    """A scripts/run_tests.sh that records its argv (and HERMES_TEST_SLICE) instead of running."""
    capture = root / "args.json"
    runner = root / "scripts/run_tests.sh"
    runner.parent.mkdir(parents=True, exist_ok=True)
    runner.write_text(f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n"
                      f"Path({str(capture)!r}).write_text(json.dumps("
                      "{'argv': sys.argv[1:], 'slice': os.environ.get('HERMES_TEST_SLICE')}))\n")
    runner.chmod(0o700)
    return capture


def test_server_shared_plugin_homeassistant_and_apple_tests_are_selected(tmp_path):
    kept = {
        "tests/agent/test_future_server_feature.py",
        "tests/gateway/test_native_admission.py",
        "tests/gateway/test_lineage.py",
        "tests/gateway/test_bluebubbles_plugin.py",
        "tests/gateway/test_email.py",
        "tests/gateway/test_signal_format.py",
        "tests/gateway/test_slack_send_retry.py",
        "tests/gateway/relay/test_relay_slack_dm_streaming.py",
        "tests/gateway/test_sms.py",
        "tests/gateway/test_whatsapp_identity.py",
        "tests/gateway/test_whatsapp_cloud.py",
        "tests/plugins/platforms/whatsapp/test_inbound.py",
        "tests/plugins/platforms/whatsapp_cloud/test_inbound.py",
        "tests/gateway/test_canonical_tui_desktop_routes.py",
        "tests/plugins/platforms/photon/test_inbound.py",
        "tests/plugins/platforms/slack/test_slash_command_channel_prompt.py",
        "tests/plugins/apple/test_shortcuts.py",
        "tests/plugins/homeassistant/test_future_behavior.py",
        "tests/plugins/test_homeassistant_plugin.py",
        "tests/plugins/test_scoped_secret_readers_fail_closed.py",
        "tests/plugins/browser/test_browser_provider_plugins.py",
        "tests/plugins/web/test_web_search_provider_plugins.py",
        "tests/plugins/image_gen/test_openai_codex_provider.py",
        "tests/plugins/model_providers/test_future_provider.py",
        "tests/plugins/test_google_meet_audio.py",
        "tests/plugins/video_gen/test_deepinfra_provider.py",
        "tests/plugins/video_gen/test_fal_plugin.py",
        "tests/plugins/video_gen/test_openrouter.py",
        "tests/plugins/video_gen/test_xai_plugin.py",
        "tests/skills/apple/test_reminders.py",
        "tests/tui_gateway/test_headless_auth.py",
        "tests/hermes_cli/test_desktop_cron_ticker_profiles.py",
        "tests/scripts/install/test_core_install.py",
        "tests/pm/test_generation_lifetime.py",
    }
    omitted = {
        "tests/gateway/test_matrix_voice.py",
        "tests/plugins/platforms/matrix/test_event_size.py",
        "tests/plugins/test_a2a_plugin.py",
        "tests/gateway/test_teams.py",
        "tests/scripts/desktop_update/test_posix_handoff.py",
        "tests/hermes_cli/test_desktop_source_build.py",
    }
    assert _select(tmp_path, kept | omitted) == kept


def test_every_exclusion_names_a_path_in_the_tree():
    # A stale line excludes nothing and hides that the suite it named moved or was removed.
    stale = []
    for line in _policy_lines():
        flag, _, value = line.partition("=")
        if flag == "--ignore-glob":
            live = any(ROOT.glob(value))
        elif flag in ("--ignore", "--deselect"):
            live = (ROOT / value.split("::")[0]).exists()
        else:
            pytest.fail(f"unexpected exclusion flag: {line}")
        if not live:
            stale.append(line)
    assert not stale, stale


@pytest.mark.parametrize("suite", ["e2e", "integration", "docker"])
def test_native_expensive_suite_opt_ins_remain_effective(tmp_path, suite):
    kept = {"tests/cron/test_schedule.py"}
    assert _select(tmp_path, kept | {f"tests/{suite}/test_qualification.py"}) == kept


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("full", [False, True])
def test_workflow_full_qualification_restores_excluded_plugin_suites(tmp_path, full):
    workflow = yaml.safe_load(CI.read_text())
    if full:
        workflow = yaml.safe_load((ROOT / workflow["jobs"]["tests"]["uses"]).read_text())
        command = next(step["run"] for step in workflow["jobs"]["test"]["steps"] if step.get("name") == "Run tests")
    else:
        command = _headless_step(workflow)["run"]
    if command.strip() == "just test-all":  # the broad lane runs the justfile recipe
        recipe = (ROOT / "justfile").read_text().split("\ntest-all:\n", 1)[1]
        command = recipe.splitlines()[0].strip()
    policy = tmp_path / "scripts/ci/headless-test-exclusions.txt"
    policy.parent.mkdir(parents=True)
    policy.write_text(POLICY.read_text())
    capture = _fake_runner(tmp_path)
    subprocess.run(["bash", "-c", command], cwd=tmp_path, check=True,
                   env={"PATH": os.environ["PATH"], "SLICE": "3"}, capture_output=True, text=True)
    recorded = json.loads(capture.read_text())
    if not full:
        assert recorded["slice"] == "3/14"
    kept = {"tests/cron/test_schedule.py"}
    plugins = {"tests/gateway/test_matrix_voice.py", "tests/plugins/test_a2a_plugin.py",
               "tests/plugins/test_chronos_cron.py", "tests/gateway/test_teams.py"}
    assert _select(tmp_path, kept | plugins, recorded["argv"]) == (kept | plugins if full else kept)


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}).stdout.strip()


@pytest.mark.platforms("linux")
def test_fork_slice_runs_only_test_files_changed_since_the_upstream_base(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q")
    for name in ("tests/test_untouched.py", "tests/test_edited.py", "tests/test_deleted.py"):
        (upstream / name).parent.mkdir(parents=True, exist_ok=True)
        (upstream / name).write_text("def test_x():\n    pass\n")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-qm", "upstream")
    base = _git(upstream, "rev-parse", "HEAD")

    fork = tmp_path / "fork"
    _git(tmp_path, "clone", "-q", str(upstream), str(fork))
    (fork / "tests/test_edited.py").write_text("def test_y():\n    pass\n")
    (fork / "tests/gateway").mkdir()
    (fork / "tests/gateway/test_fork_feature.py").write_text("def test_z():\n    pass\n")
    (fork / "tests/gateway/test_matrix_fork.py").write_text("def test_m():\n    pass\n")
    (fork / "tests/gateway/helper.py").write_text("")
    # The suites discovery skips stay out of the fork slice too: it has none of their setup.
    for suite in ("e2e/core", "integration", "docker"):
        (fork / "tests" / suite).mkdir(parents=True)
        (fork / "tests" / suite / "test_fork_suite.py").write_text("def test_s():\n    pass\n")
    (fork / "tests/test_deleted.py").unlink()
    (fork / "scripts/ci").mkdir(parents=True)
    (fork / "scripts/ci/headless-test-exclusions.txt").write_text(POLICY.read_text())
    (fork / "scripts/ci/fork-upstream-base").write_text(f"{base} upstream\n# comment\n")
    _git(fork, "add", "-A")
    _git(fork, "commit", "-qm", "fork")
    capture = _fake_runner(fork)

    command = _headless_step(yaml.safe_load(CI.read_text()))["run"]
    subprocess.run(["bash", "-c", command], cwd=fork, check=True,
                   env={"PATH": os.environ["PATH"], "SLICE": "fork"}, capture_output=True, text=True)
    recorded = json.loads(capture.read_text())
    assert recorded["slice"] is None
    exclusions = _policy_lines()
    assert recorded["argv"][:len(exclusions)] == exclusions
    named = set(recorded["argv"][len(exclusions):]) - {"-q"}
    assert named == {"tests/test_edited.py", "tests/gateway/test_fork_feature.py", "tests/gateway/test_matrix_fork.py"}
    # The runner then drops the fork-changed files the policy excludes.
    assert _select(fork, (), recorded["argv"], named=sorted(named)) == {
        "tests/test_edited.py", "tests/gateway/test_fork_feature.py"}


@pytest.mark.platforms("linux")
def test_fork_slice_with_no_changed_test_files_passes_without_running(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "scripts/ci").mkdir(parents=True)
    (repo / "scripts/ci/headless-test-exclusions.txt").write_text(POLICY.read_text())
    (repo / "README").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "scripts/ci/fork-upstream-base").write_text(_git(repo, "rev-parse", "HEAD") + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fork")
    _git(repo, "remote", "add", "origin", str(repo))
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")  # the base is no branch tip here
    capture = _fake_runner(repo)
    done = subprocess.run(["bash", "-c", _headless_step(yaml.safe_load(CI.read_text()))["run"]], cwd=repo,
                          check=True, env={"PATH": os.environ["PATH"], "SLICE": "fork"}, capture_output=True, text=True)
    assert "No fork-changed test files." in done.stdout
    assert not capture.exists()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("slice_", ["3", "fork"])
def test_a_missing_exclusion_policy_fails_the_step_instead_of_running_everything(tmp_path, slice_):
    (tmp_path / "scripts/ci").mkdir(parents=True)
    (tmp_path / "scripts/ci/fork-upstream-base").write_text("0" * 40 + "\n")
    capture = _fake_runner(tmp_path)
    done = subprocess.run(["bash", "-c", _headless_step(yaml.safe_load(CI.read_text()))["run"]], cwd=tmp_path,
                          env={"PATH": os.environ["PATH"], "SLICE": slice_}, capture_output=True, text=True,
                          check=False)
    assert done.returncode != 0
    assert not capture.exists()


def test_fork_upstream_base_names_a_full_commit_sha():
    first = (ROOT / "scripts/ci/fork-upstream-base").read_text().split()[0]
    assert len(first) == 40 and all(c in "0123456789abcdef" for c in first), first


def test_headless_job_installs_everything_the_upstream_test_job_does():
    """Upstream's test job is where new test prerequisites land (v0.23.5 added pnpm); the
    headless job must follow or those tests fail on the fork only."""
    workflows = ROOT / ".github/workflows"

    def setup(job):
        step = next(s for s in job["steps"] if s.get("uses") == "./.github/actions/setup-pm")["with"]
        packages = {p.strip() for p in (step.get("packages") or "").split(",") if p.strip()}
        return packages, set(json.loads(step.get("extras") or "[]"))

    headless_job = yaml.safe_load(CI.read_text())["jobs"]["headless-tests"]
    upstream_job = yaml.safe_load((workflows / "tests.yml").read_text())["jobs"]["test"]
    headless, upstream = setup(headless_job), setup(upstream_job)
    assert upstream[0] <= headless[0], f"headless job lacks packages {sorted(upstream[0] - headless[0])}"
    assert upstream[1] <= headless[1], f"headless job lacks extras {sorted(upstream[1] - headless[1])}"
    # Upstream downloads ripgrep in a step of its own; the headless job takes PM's.
    if any("ripgrep" in str(step.get("name", "")).lower() for step in upstream_job["steps"]):
        assert "ripgrep" in headless[0]


@pytest.mark.platforms("linux")
def test_full_qualification_forces_python_and_plugin_suites_for_reusable_calls(tmp_path):
    workflow = yaml.safe_load(CI.read_text())
    gate = next(step for step in workflow["jobs"]["detect"]["steps"] if step.get("id") == "gate-lanes")
    output = tmp_path / "outputs.txt"
    lanes = {"python": "false", "frontend": "false", "e2e": "false", "e2e_upgrade": "false"}
    inputs = {"${{ inputs.release }}": "false", "${{ inputs.full_qualification }}": "true",
              "${{ github.event_name }}": "workflow_call", "${{ toJSON(steps.classify.outputs) }}": json.dumps(lanes)}
    env = {key: inputs[value] for key, value in gate["env"].items()}
    env.update(PATH=os.environ["PATH"], GITHUB_OUTPUT=str(output))
    subprocess.run(["bash", "-c", gate["run"]], check=True, capture_output=True, text=True,
                   env=env)
    selected = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert all(selected[lane] == "true" for lane in lanes)


@pytest.mark.parametrize("event", ["pull_request", "push", "workflow_dispatch"])
@pytest.mark.parametrize(("repository", "inputs", "headless"), [
    (FORK, {}, True),
    (FORK, {"full_qualification": True}, False),
    (FORK, {"release": True}, False),
    ("NousResearch/hermes-agent", {}, False),
    ("NousResearch/hermes-agent", {"full_qualification": True}, False),
    ("someone/hermes-agent", {}, False),
])
def test_only_the_forks_default_run_is_headless(event, repository, inputs, headless):
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    ctx = {"github": {"repository": repository, "event_name": event}, "inputs": inputs}
    assert gha.condition(jobs["headless-tests"]["if"], ctx) is headless
    assert gha.condition(jobs["detect"]["if"], ctx) is not headless
    gate = next(s for s in jobs["all-checks-pass"]["steps"] if s.get("id") == "evaluate")
    assert gha.to_string(gha.render(gate["env"]["HEADLESS_TESTS"], ctx)) == str(headless).lower()
    assert "headless-tests" in jobs["all-checks-pass"]["needs"]


def test_ci_runs_for_the_forks_dev_branches():
    document = yaml.safe_load(CI.read_text())
    triggers = document.get(True, document.get("on"))  # YAML 1.1 reads `on:` as True
    assert triggers["pull_request"] is None  # every base branch, dev/** included
    assert {"main", "dev/**"} <= set(triggers["push"]["branches"])
