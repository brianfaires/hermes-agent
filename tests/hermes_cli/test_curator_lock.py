"""`hermes curator lock|unlock` (#25083, #140332): a per-profile user declaration that the
autonomous passes may not change a skill's content. The flag lives beside ``pinned`` in the
active profile's ``skills/.usage.json``; ``curator status`` lists it."""

from __future__ import annotations

import importlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest


def _make_skill(skills_dir: Path, name: str) -> Path:
    d = skills_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n# {name}\n", encoding="utf-8")
    return d


@pytest.fixture
def lock_env(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with freshly reloaded modules (same shape as test_curator_pin_visibility)."""
    home = tmp_path / ".hermes"
    skills = home / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from tools import skill_usage
    importlib.reload(skill_usage)
    from agent import curator
    importlib.reload(curator)
    monkeypatch.setattr(curator, "_load_config", dict)
    monkeypatch.setattr(skill_usage, "_prune_builtins_enabled", lambda: False)
    from hermes_cli import curator as curator_cli
    importlib.reload(curator_cli)
    # `lock` resolves the name through skill_manage's finder; pin its search roots to this profile.
    monkeypatch.setattr("agent.skill_utils.get_all_skills_dirs", lambda: [skills])
    monkeypatch.setattr("tools.skills_tool.SKILLS_DIR", skills)
    return {"home": home, "skills": skills, "usage": skill_usage, "cli": curator_cli}


def _run(cli, *argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.cli_main(list(argv))
    return code, buf.getvalue()


def _sidecar(skills: Path) -> dict:
    path = skills / ".usage.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_lock_then_unlock_round_trip_on_a_hand_written_skill(lock_env):
    env = lock_env
    _make_skill(env["skills"], "coding-standards")

    code, out = _run(env["cli"], "lock", "coding-standards")
    assert code == 0, out
    assert "locked 'coding-standards'" in out
    assert "hermes curator unlock coding-standards" in out
    assert env["usage"].is_locked("coding-standards") is True
    rec = _sidecar(env["skills"])["coding-standards"]
    assert rec["locked"] is True
    assert rec["pinned"] is True

    code, out = _run(env["cli"], "unlock", "coding-standards")
    assert code == 0, out
    assert "unlocked 'coding-standards'" in out
    assert env["usage"].is_locked("coding-standards") is False
    assert _sidecar(env["skills"])["coding-standards"]["pinned"] is True  # unpinning is a separate step
    assert _run(env["cli"], "unpin", "coding-standards")[0] == 0
    assert _sidecar(env["skills"])["coding-standards"]["pinned"] is False


def test_lock_refuses_a_name_that_does_not_resolve(lock_env):
    env = lock_env
    code, out = _run(env["cli"], "lock", "no-such-skill")
    assert code == 1
    assert "no skill named 'no-such-skill'" in out
    assert "no-such-skill" not in _sidecar(env["skills"])  # a typo never forges a record


def test_lock_resolves_a_categorized_path_and_records_the_directory_name(lock_env):
    env = lock_env
    _make_skill(env["skills"] / "ops", "deploy-runbook")
    code, out = _run(env["cli"], "lock", "ops/deploy-runbook")
    assert code == 0, out
    assert "locked 'deploy-runbook'" in out
    assert env["usage"].is_locked("deploy-runbook") is True


def test_status_lists_locked_skills(lock_env):
    env = lock_env
    _make_skill(env["skills"], "coding-standards")
    assert _run(env["cli"], "lock", "coding-standards")[0] == 0
    code, out = _run(env["cli"], "status")
    assert code == 0, out
    assert "locked (1): coding-standards" in out


def test_lock_commands_refuse_to_rewrite_a_damaged_record(lock_env):
    """A damaged record still holds locks nobody can read: unlock and pin must not save over it, and
    their errors name the damage, not another cause (#147986)."""
    env = lock_env
    _make_skill(env["skills"], "coding-standards")
    record = env["skills"] / ".usage.json"
    record.write_text('{"coding-standards": {"locked": true}', encoding="utf-8")
    for verb in ("unlock", "pin"):
        code, out = _run(env["cli"], verb, "coding-standards")
        assert code == 1, (verb, out)
        assert "damaged" in out, (verb, out)
    assert record.read_text(encoding="utf-8") == '{"coding-standards": {"locked": true}'


_IDLE = {"created_by": "agent", "use_count": 3, "last_used_at": "2020-01-01T00:00:00+00:00",
         "created_at": "2020-01-01T00:00:00+00:00", "state": "active", "pinned": False}


def _locked_before_locks_pinned(env) -> Path:
    """Two long-idle curator-managed skills; ``frozen`` carries a lock with no pin stored beside it."""
    frozen = _make_skill(env["skills"], "frozen")
    _make_skill(env["skills"], "idle")
    (env["skills"] / ".usage.json").write_text(
        json.dumps({"frozen": {**_IDLE, "locked": True}, "idle": _IDLE}), encoding="utf-8")
    return frozen


def test_an_existing_lock_counts_as_a_pin_everywhere(lock_env):
    env = lock_env
    frozen = _locked_before_locks_pinned(env)
    assert "pinned (1): frozen" in _run(env["cli"], "status")[1]
    for verb in ("archive", "unpin"):
        code, out = _run(env["cli"], verb, "frozen")
        assert code == 1 and "hermes curator unlock frozen" in out, (verb, out)
    code, out = _run(env["cli"], "prune", "--days", "30", "--yes")
    assert code == 0 and "archived 1/1" in out and "frozen" not in out, out
    assert frozen.is_dir() and not (env["skills"] / "idle").exists()

    assert _run(env["cli"], "unlock", "frozen")[0] == 0
    code, out = _run(env["cli"], "archive", "frozen")
    assert code == 1 and "pinned" in out and "unlock" not in out, out
    assert _run(env["cli"], "unpin", "frozen")[0] == 0
    assert _run(env["cli"], "archive", "frozen")[0] == 0
    assert not frozen.exists()


def test_a_lock_pins_the_name_the_curator_uses(lock_env):
    """Locks are keyed by the directory, pins and curator rows by the frontmatter name."""
    env = lock_env
    skill = _make_skill(env["skills"], "dir-name")
    (skill / "SKILL.md").write_text("---\nname: shown-name\ndescription: x\n---\n# x\n", encoding="utf-8")
    (env["skills"] / ".usage.json").write_text(json.dumps({"shown-name": _IDLE}), encoding="utf-8")
    assert _run(env["cli"], "lock", "shown-name")[0] == 0
    assert env["usage"].get_record("shown-name")["pinned"] is True
    assert "pinned (1): shown-name" in _run(env["cli"], "status")[1]
    for name in ("shown-name", "dir-name"):
        assert _run(env["cli"], "unpin", name)[0] == 1
        assert _run(env["cli"], "archive", name)[0] == 1
    assert "nothing to prune" in _run(env["cli"], "prune", "--days", "30", "--yes")[1]
    assert skill.is_dir()
    assert _run(env["cli"], "unlock", "shown-name")[0] == 0
    assert _run(env["cli"], "unpin", "shown-name")[0] == 0
    assert not any(rec["pinned"] for rec in _sidecar(env["skills"]).values())


def test_a_skill_the_curator_never_manages_is_pinned_by_its_lock_and_can_be_unpinned(lock_env):
    env = lock_env
    _make_skill(env["skills"], "shipped")
    (env["skills"] / ".bundled_manifest").write_text("shipped:abc\n", encoding="utf-8")
    assert _run(env["cli"], "pin", "shipped")[0] == 1  # a pin on its own still needs an eligible skill
    assert _run(env["cli"], "lock", "shipped")[0] == 0
    assert "pinned (1): shipped" in _run(env["cli"], "status")[1]
    assert _run(env["cli"], "unlock", "shipped")[0] == 0
    assert "pinned (1): shipped" in _run(env["cli"], "status")[1]
    assert _run(env["cli"], "unpin", "shipped")[0] == 0
    assert "pinned (" not in _run(env["cli"], "status")[1]


def test_unlocking_a_skill_that_was_not_locked_pins_nothing(lock_env):
    env = lock_env
    _make_skill(env["skills"], "plain")
    assert _run(env["cli"], "unlock", "plain")[0] == 0
    assert _sidecar(env["skills"])["plain"]["pinned"] is False


def test_archiving_refuses_a_locked_skill_and_an_unreadable_lock_record(lock_env):
    """Every archive goes through archive_skill, so it refuses on its own, whatever its caller checked."""
    env = lock_env
    frozen = _locked_before_locks_pinned(env)
    ok, message = env["usage"].archive_skill("frozen")
    assert not ok and "locked" in message
    (env["skills"] / ".usage.json").write_text("{damaged", encoding="utf-8")
    ok, message = env["usage"].archive_skill("frozen")
    assert not ok and "unreadable" in message
    assert frozen.is_dir()


def _shown(skill_dir: Path, name: str) -> Path:
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n# x\n", encoding="utf-8")
    return skill_dir


def test_an_existing_lock_on_a_differently_named_directory_is_skipped_by_prune(lock_env):
    env = lock_env
    skill = _shown(env["skills"] / "accel", "hf-accel")
    (env["skills"] / ".usage.json").write_text(
        json.dumps({"accel": {"locked": True}, "hf-accel": _IDLE}), encoding="utf-8")
    assert "pinned (1): hf-accel" in _run(env["cli"], "status")[1]
    code, out = _run(env["cli"], "prune", "--days", "30", "--yes")
    assert code == 0 and "nothing to prune" in out, out
    assert _run(env["cli"], "archive", "hf-accel")[0] == 1
    assert skill.is_dir()


def test_a_lock_pins_every_skill_its_directory_name_covers(lock_env):
    env = lock_env
    skills = [_shown(env["skills"] / cat / "foo", f"foo-{cat}") for cat in ("a", "b")]
    assert _run(env["cli"], "lock", "foo-b")[0] == 0
    assert "pinned (2): foo-a, foo-b" in _run(env["cli"], "status")[1]
    assert _run(env["cli"], "unlock", "foo-b")[0] == 0
    for name in ("foo-a", "foo-b"):
        assert _run(env["cli"], "archive", name)[0] == 1
    assert all(skill.is_dir() for skill in skills)
