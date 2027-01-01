"""Lock a skill from a live session (fork, card t_2893adf0).

E2E through the real ``skill_manage`` dispatch against a temp Hermes root holding the default
profile and a named ``ang`` profile: the agent's ``lock`` op asks the human (Approve once / Deny),
and only an approval records the lock ``hermes -p <profile> curator lock`` records, on the named
profile only. Lock direction only; unattended contexts never prompt and never lock.
"""

import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import skill_usage
from tools.skill_manager_tool import skill_manage

SKILL = "---\nname: {name}\ndescription: A skill.\n---\n\n# {name}\n\nStep 1: Do the thing.\n"


def _make_skill(skills: Path, name: str) -> None:
    (skills / "ops" / name).mkdir(parents=True)
    (skills / "ops" / name / "SKILL.md").write_text(SKILL.format(name=name))


@pytest.fixture
def root(tmp_path, monkeypatch):
    """``<tmp>/.hermes`` (default profile, the session's) plus ``profiles/ang``; HOME is ``<tmp>``."""
    home = tmp_path / ".hermes"
    ang = home / "profiles" / "ang"
    for h in (home, ang):
        (h / "skills").mkdir(parents=True)
        (h / "config.yaml").write_text("{}\n")
    _make_skill(home / "skills", "release-execution")
    _make_skill(home / "skills", "already")
    _make_skill(ang / "skills", "release-execution")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_CRON_SESSION",
                "HERMES_KANBAN_TASK", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_PLATFORM",
                "HERMES_PROFILE", "HERMES_PROFILE_NAME"):
        monkeypatch.delenv(var, raising=False)
    assert skill_usage.set_locked("already", True)
    return home


def _lock(name, profile=None):
    op = {"action": "lock", "name": name, **({"profile": profile} if profile is not None else {})}
    return json.loads(skill_manage(action="", name="", operations=[op]))


def _locked(home: Path) -> list[str]:
    path = home / "skills" / ".usage.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    return sorted(k for k, v in data.items() if v.get("locked"))


class _Prompt:
    """CLI approval panel stand-in: records each ask, answers from a script."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, command, description, **kwargs):
        self.calls.append({"command": command, "description": description, **kwargs})
        return self.answers.pop(0)


@contextmanager
def _cli(monkeypatch, prompt):
    from tools.terminal_tool import set_approval_callback
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    set_approval_callback(prompt)
    try:
        yield
    finally:
        set_approval_callback(None)


def _curator_locked(home: Path) -> list[str]:
    """What ``hermes -p <profile> curator status`` lists as locked, read as that profile."""
    from agent.runtime_scope import bind_profile_scope
    with bind_profile_scope(home, hydrate_secrets=False):
        return list(skill_usage.locked_skill_names())


def test_approve_locks_the_named_skill_on_the_named_profile_only(root, monkeypatch):
    prompt = _Prompt("once")
    with _cli(monkeypatch, prompt):
        res = _lock("release-execution", "ang")
    assert res["success"] is True and res["locked"] is True, res
    assert res["profile"] == "ang" and "only the user can unlock" in res["message"]
    assert _locked(root / "profiles" / "ang") == ["release-execution"]
    assert _locked(root) == ["already"]  # the session's own profile is untouched
    call = prompt.calls[0]
    assert call["allow_permanent"] is False and call["allow_session"] is False
    assert "release-execution" in call["command"] and "'ang'" in call["command"]
    # The state `hermes -p ang curator lock release-execution` records: curator status lists it.
    assert _curator_locked(root / "profiles" / "ang") == ["release-execution"]
    stored = json.loads((root / "profiles" / "ang" / "skills" / ".usage.json").read_text(encoding="utf-8"))
    assert stored["release-execution"]["pinned"] is True  # a lock also pins
    # ...and every agent write path now refuses it, in that profile.
    ang = root / "profiles" / "ang"
    from agent.runtime_scope import bind_profile_scope
    from tools.skill_lock import path_refusal
    with bind_profile_scope(ang, hydrate_secrets=False):
        assert path_refusal([str(ang / "skills" / "ops" / "release-execution" / "SKILL.md")])


def test_no_profile_locks_on_the_sessions_own_profile(root, monkeypatch):
    with _cli(monkeypatch, _Prompt("once")):
        res = _lock("release-execution")
    assert res["success"] is True and res["profile"] == "default", res
    assert _locked(root) == ["already", "release-execution"]
    assert _locked(root / "profiles" / "ang") == []


@pytest.mark.parametrize("answer", ["deny", "timeout"])
def test_deny_or_no_answer_locks_nothing(root, monkeypatch, answer):
    with _cli(monkeypatch, _Prompt(answer)):
        res = _lock("release-execution", "ang")
    assert res["success"] is False and "nothing" in res["error"].lower(), res
    assert _locked(root / "profiles" / "ang") == []


def test_already_locked_is_a_no_op_without_a_prompt(root, monkeypatch):
    prompt = _Prompt()
    with _cli(monkeypatch, prompt):
        res = _lock("already", "default")
    assert res["success"] is True and res["already_locked"] is True and "already locked" in res["message"]
    assert prompt.calls == [] and _locked(root) == ["already"]


@pytest.mark.parametrize("name,profile,needle", [
    ("no-such-skill", "ang", "No skill named 'no-such-skill'"),
    ("already", "ang", "No skill named 'already'"),  # exists on default, not on ang
    ("release-execution", "nobody", "No profile named 'nobody'"),
    ("release-execution", "../ang", "No profile named"),
])
def test_unknown_skill_or_profile_is_refused_before_asking(root, monkeypatch, name, profile, needle):
    prompt = _Prompt()
    with _cli(monkeypatch, prompt):
        res = _lock(name, profile)
    assert res["success"] is False and needle in res["error"], res
    assert prompt.calls == [] and _locked(root / "profiles" / "ang") == [] and _locked(root) == ["already"]


def test_yolo_and_approvals_off_still_ask(root, monkeypatch):
    prompt = _Prompt("deny")
    with _cli(monkeypatch, prompt), patch("approval.gate._yolo_active", return_value=True), \
            patch("approval.context._get_approval_mode", return_value="off"):
        res = _lock("release-execution", "ang")
    assert len(prompt.calls) == 1 and res["success"] is False
    assert _locked(root / "profiles" / "ang") == []


@pytest.mark.parametrize("env", [
    {"HERMES_CRON_SESSION": "1"},
    {"HERMES_KANBAN_TASK": "t_test"},
    {"HERMES_SINGLE_QUERY_SESSION": "1"},
    {"HERMES_SESSION_PLATFORM": "api_server"},
])
def test_unattended_contexts_refuse_without_asking(root, monkeypatch, env):
    prompt = _Prompt("once")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with _cli(monkeypatch, prompt):
        res = _lock("release-execution", "ang")
    assert res["success"] is False and "live session" in res["error"], res
    assert prompt.calls == [] and _locked(root / "profiles" / "ang") == []


def test_delegated_child_and_background_review_refuse_without_asking(root, monkeypatch):
    from agent.delegation_context import delegated_child_context
    from tools.skill_provenance import (BACKGROUND_REVIEW, reset_current_write_origin,
                                        set_current_write_origin)
    prompt = _Prompt("once", "once")
    with _cli(monkeypatch, prompt):
        with delegated_child_context():
            child = _lock("release-execution", "ang")
        token = set_current_write_origin(BACKGROUND_REVIEW)
        try:
            review = _lock("release-execution", "ang")
        finally:
            reset_current_write_origin(token)
    assert child["success"] is False and review["success"] is False
    assert prompt.calls == [] and _locked(root / "profiles" / "ang") == []


def test_lock_must_be_the_sole_op_and_there_is_no_unlock(root, monkeypatch):
    prompt = _Prompt()
    with _cli(monkeypatch, prompt):
        mixed = json.loads(skill_manage(action="", name="", operations=[
            {"action": "lock", "name": "release-execution"},
            {"action": "patch", "name": "release-execution", "old_string": "Do", "new_string": "Did"}]))
        unlock = json.loads(skill_manage(action="", name="", operations=[{"action": "unlock", "name": "already"}]))
        flat_unlock = json.loads(skill_manage(action="unlock", name="already"))
    assert mixed["success"] is False and "SOLE" in mixed["error"]
    assert unlock["success"] is False and flat_unlock["success"] is False
    assert prompt.calls == [] and _locked(root) == ["already"]


def test_flat_legacy_shape_routes_to_the_same_lock(root, monkeypatch):
    with _cli(monkeypatch, _Prompt("once")):
        res = json.loads(skill_manage(action="lock", name="release-execution", profile="ang"))
    assert res["success"] is True and _locked(root / "profiles" / "ang") == ["release-execution"]


def test_damaged_lock_record_refuses(root, monkeypatch):
    (root / "profiles" / "ang" / "skills" / ".usage.json").write_text("{not json")
    prompt = _Prompt()
    with _cli(monkeypatch, prompt):
        res = _lock("release-execution", "ang")
    assert res["success"] is False and "damaged lock record" in res["error"] and prompt.calls == []


# --- gateway --------------------------------------------------------------------------------

@contextmanager
def _gateway(monkeypatch, answer):
    """A chat session whose requester is ``brian``; *answer(session_key, request_id)* runs when the
    card is sent, the way a person taps or types an answer."""
    from approval import gate as approval
    from approval.context import reset_current_session_key, set_current_session_key
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", "brian")
    monkeypatch.setenv("HERMES_SESSION_ACTOR_NAME", "Brian")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "dm")
    key = "agent:main:telegram:dm:1"
    sent = []

    def notify(data):
        sent.append(data)
        answer(key, data["request_id"])

    token = set_current_session_key(key)
    approval.register_gateway_notify(key, notify)
    try:
        yield sent
    finally:
        approval.unregister_gateway_notify(key)
        reset_current_session_key(token)


def _typed(actor, choice="once", is_bot=False):
    """The gateway's typed /approve: authority check first, then resolve exactly those ids."""
    from gateway.approval_actor import answerable_request_ids
    from approval.gate import resolve_gateway_approval, withdraw_gateway_approval

    def answer(key, request_id):
        ids, refused = answerable_request_ids(key, actor, choice=choice, sender_is_bot=is_bot)
        for rid in ids:
            resolve_gateway_approval(key, choice, request_id=rid, answered_by=actor)
        if refused or not ids:  # refused: let the prompt end unanswered
            withdraw_gateway_approval(key, request_id, "test: refused answerer")
    return answer


def test_gateway_requester_approves(root, monkeypatch):
    with _gateway(monkeypatch, _typed("brian")) as sent:
        res = _lock("release-execution", "ang")
    assert res["success"] is True, res
    assert sent[0]["allow_session"] is False and sent[0]["allow_permanent"] is False
    assert _locked(root / "profiles" / "ang") == ["release-execution"]


@pytest.mark.parametrize("answer", [_typed("mallory"), _typed("brian", is_bot=True)])
def test_gateway_non_requester_or_bot_cannot_lock(root, monkeypatch, answer):
    with _gateway(monkeypatch, answer):
        res = _lock("release-execution", "ang")
    assert res["success"] is False, res
    assert _locked(root / "profiles" / "ang") == []


def test_gateway_deny_locks_nothing(root, monkeypatch):
    with _gateway(monkeypatch, _typed("brian", choice="deny")):
        res = _lock("release-execution", "ang")
    assert res["success"] is False and "declined" in res["error"]
    assert _locked(root / "profiles" / "ang") == []


def test_unwritable_lock_record_reports_nothing_locked(root, monkeypatch):
    with _cli(monkeypatch, _Prompt("once")), patch("tools.skill_usage.set_locked", return_value=False):
        res = _lock("release-execution", "ang")
    assert res["success"] is False and "Nothing was locked" in res["error"], res
    assert _locked(root / "profiles" / "ang") == []


def test_gateway_card_tap_without_a_checked_clicker_cannot_lock(root, monkeypatch):
    from approval.gate import (resolve_gateway_approval_card, restrict_gateway_approval_card_to_deny,
                               withdraw_gateway_approval)
    resolved = []

    def answer(key, request_id):
        restrict_gateway_approval_card_to_deny(key, request_id, restricted=False)
        resolved.append(resolve_gateway_approval_card(key, "once", request_id))
        withdraw_gateway_approval(key, request_id, "test")

    with _gateway(monkeypatch, answer):
        res = _lock("release-execution", "ang")
    assert resolved == [0] and res["success"] is False
    assert _locked(root / "profiles" / "ang") == []
