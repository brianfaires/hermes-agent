"""``skills.cron_only``: out of the prompt's skill index, still loadable everywhere else."""
import json
from types import SimpleNamespace

from agent import prompt_builder as pb
from agent.skills_index_delta import stage_skills_index_note
from agent.turn_context import consume_skills_index_note


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("nightly-audit", "docker-ops"):
        path = tmp_path / "skills" / "devops" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: About {name}.\n---\nBody of {name}.\n", encoding="utf-8")
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)


def _hide(tmp_path, value="[nightly-audit]"):
    (tmp_path / "config.yaml").write_text(f"skills:\n  cron_only: {value}\n", encoding="utf-8")


def test_cron_only_skill_leaves_the_index_and_still_loads(tmp_path, monkeypatch):
    from cron.scheduler_prompt import _load_cron_skill_parts
    from tools.skills_tool import skill_view, skills_list

    _home(tmp_path, monkeypatch)
    listed = pb.build_skills_system_prompt()
    assert "- nightly-audit:" in listed and "only scheduled jobs use" not in listed

    _hide(tmp_path)
    hidden = pb.build_skills_system_prompt()
    assert "nightly-audit" not in hidden and "- docker-ops:" in hidden
    assert "find it with skills_list" in hidden
    assert "nightly-audit" in {s["name"] for s in json.loads(skills_list())["skills"]}
    assert "Body of nightly-audit." in json.loads(skill_view("nightly-audit"))["content"]
    assert "Body of nightly-audit." in "\n".join(_load_cron_skill_parts({"id": "j", "name": "j"}, ["nightly-audit"]))


def test_hiding_a_skill_is_not_announced_as_its_removal(tmp_path, monkeypatch):
    """A running conversation whose prompt still lists the skill hears "No longer available" when the
    skill is gone, not when it is hidden, whichever of its names the config uses."""
    _home(tmp_path, monkeypatch)
    skill = tmp_path / "skills" / "devops" / "nightly-audit" / "SKILL.md"
    skill.write_text("---\nname: audit\ndescription: About the audit.\n---\nBody.\n", encoding="utf-8")
    agent = SimpleNamespace(valid_tool_names={"skills_list", "skill_view"}, platform="cli", provider="openrouter",
                            api_mode="chat_completions", session_id="s1",
                            _session_db=SimpleNamespace(db_path=str(tmp_path / "state.db")))
    prompt = "Identity.\n\n" + pb.build_skills_system_prompt()
    for name in ("audit", "nightly-audit"):  # declared name, directory name
        _hide(tmp_path, f"[{name}]")
        assert "- audit:" not in pb.build_skills_system_prompt()
        assert not stage_skills_index_note(agent, prompt, [])

    skill.unlink()
    assert stage_skills_index_note(agent, prompt, [])
    assert consume_skills_index_note(agent).endswith("No longer available: audit]")
    assert not stage_skills_index_note(agent, prompt, [])
