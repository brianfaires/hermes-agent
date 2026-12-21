"""One-time human approval of an agent edit to a user-locked skill (fork, card t_1bc99e71).

E2E through the real ``skill_manage`` dispatch against a temp HERMES_HOME: the write is staged,
the native approval prompt asks Approve once / Deny, and only an approval applies exactly the
staged change, with the lock left on and the approval in the skill ledger.
"""

import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tools import skill_usage
from approval import write_approval as wa
from tools.skill_manager_tool import _create_skill, _write_file, skill_manage

SKILL = """\
---
name: locked-skill
description: A locked skill.
---

# Locked

Step 1: Do the thing.
"""
PATCH = dict(action="patch", old_string="Do the thing.", new_string="Do the new thing.")


@pytest.fixture
def home(tmp_path, monkeypatch):
    skills = tmp_path / ".hermes" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(skills.parent))
    for var in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_CRON_SESSION",
                "HERMES_KANBAN_TASK", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(var, raising=False)
    with patch("tools.skills_tool.SKILLS_DIR", skills), \
            patch("agent.skill_utils.get_all_skills_dirs", return_value=[skills]):
        for name in ("locked-skill", "other-locked"):
            assert _create_skill(name, SKILL.replace("locked-skill", name))["success"]
            assert _write_file(name, "references/notes.md", "# Notes\n\nKeep this.\n")["success"]
            assert skill_usage.set_locked(name, True)
        assert _create_skill("open-skill", SKILL.replace("locked-skill", "open-skill"))["success"]
        yield skills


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


def _text(skills, name="locked-skill"):
    return (skills / name / "SKILL.md").read_text()


def _ledger(skills):
    path = skills / ".curator_ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_cli_approve_once_applies_exactly_that_edit_and_keeps_the_lock(home, monkeypatch):
    prompt = _Prompt("once", "once")
    with _cli(monkeypatch, prompt):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
        assert res["success"] is True and "stays locked" in res["message"], res
        assert "Do the new thing." in _text(home)
        assert skill_usage.is_locked("locked-skill")
        assert wa.get_pending(wa.SKILLS, res["pending_id"]) is None
        # Once only: the panel offered no session/always scope, and the next edit asks again.
        assert prompt.calls[0]["allow_permanent"] is False and prompt.calls[0]["allow_session"] is False
        assert "locked-skill" in prompt.calls[0]["command"] and "Do the new thing." in prompt.calls[0]["command"]
        again = json.loads(skill_manage(name="locked-skill", action="patch",
                                        old_string="Do the new thing.", new_string="Again."))
    assert again["success"] is True and len(prompt.calls) == 2
    entries = [e for e in _ledger(home) if e.get("skill") == "locked-skill" and e.get("action") == "patch"]
    approval = entries[0]["evidence"]["locked_skill_approval"]
    assert approval["pending_id"] == res["pending_id"] and approval["surface"] == "cli"
    assert approval["answered_by"] == "host" and approval["approved_at"] > 0


def test_session_or_always_answer_counts_as_once_and_persists_nothing(home, monkeypatch):
    prompt = _Prompt("always", "deny")
    with _cli(monkeypatch, prompt):
        first = json.loads(skill_manage(name="locked-skill", **PATCH))
        second = json.loads(skill_manage(name="locked-skill", action="patch",
                                         old_string="Do the new thing.", new_string="Again."))
    assert first["success"] is True
    assert second["success"] is False and "denied" in second["error"]
    assert len(prompt.calls) == 2
    assert "Again." not in _text(home)


def test_deny_discards_and_timeout_keeps_the_write_staged(home, monkeypatch):
    prompt = _Prompt("deny", "timeout")
    with _cli(monkeypatch, prompt):
        denied = json.loads(skill_manage(name="locked-skill", **PATCH))
        waited = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert denied["success"] is False and "BLOCKED" in denied["error"] and "NOT consented" in denied["error"]
    assert wa.get_pending(wa.SKILLS, denied["pending_id"]) is None
    assert waited["staged"] is True and wa.get_pending(wa.SKILLS, waited["pending_id"]) is not None
    assert f"/skills diff {waited['pending_id']}" in waited["message"]
    assert "Do the thing." in _text(home)


def test_yolo_and_approvals_off_still_prompt(home, monkeypatch):
    prompt = _Prompt("deny")
    with _cli(monkeypatch, prompt), patch("approval.gate._yolo_active", return_value=True), \
            patch("approval.context._get_approval_mode", return_value="off"):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert len(prompt.calls) == 1 and res["success"] is False
    assert "Do the thing." in _text(home)


@pytest.mark.parametrize("env", [
    {"HERMES_CRON_SESSION": "1"},
    {"HERMES_KANBAN_TASK": "t_test"},
    {"HERMES_SINGLE_QUERY_SESSION": "1"},
    {"HERMES_SESSION_PLATFORM": "api_server"},
])
def test_unattended_contexts_stage_without_prompting(home, monkeypatch, env):
    prompt = _Prompt("once")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with _cli(monkeypatch, prompt):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert prompt.calls == [] and res["staged"] is True
    assert "Do the thing." in _text(home)


def test_delegated_child_stages_without_prompting(home, monkeypatch):
    from agent.delegation_context import delegated_child_context
    prompt = _Prompt("once")
    with _cli(monkeypatch, prompt), delegated_child_context():
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert prompt.calls == [] and res["staged"] is True


def test_write_approval_gate_on_keeps_staging_without_prompt(home, monkeypatch):
    prompt = _Prompt("once")
    with _cli(monkeypatch, prompt), patch("approval.write_approval.write_approval_enabled", return_value=True):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert prompt.calls == [] and res["staged"] is True


def test_batch_with_one_locked_skill_prompts_and_two_locked_skills_stage(home, monkeypatch):
    prompt = _Prompt("once")
    ops_one = [{"name": "locked-skill", **PATCH},
               {"name": "open-skill", **PATCH}]
    ops_two = [{"name": "locked-skill", "action": "patch", "old_string": "Do the new thing.", "new_string": "X."},
               {"name": "other-locked", **PATCH}]
    with _cli(monkeypatch, prompt):
        one = json.loads(skill_manage(action="", name="", operations=ops_one))
        two = json.loads(skill_manage(action="", name="", operations=ops_two))
    assert one["success"] is True and len(prompt.calls) == 1, one
    assert "Do the new thing." in _text(home) and "Do the new thing." in _text(home, "open-skill")
    assert two["staged"] is True and len(prompt.calls) == 1
    assert "Do the thing." in _text(home, "other-locked")
    assert skill_usage.is_locked("locked-skill") and skill_usage.is_locked("other-locked")


def test_unlocked_skill_is_never_prompted(home, monkeypatch):
    prompt = _Prompt()
    with _cli(monkeypatch, prompt):
        res = json.loads(skill_manage(name="open-skill", **PATCH))
    assert res["success"] is True and prompt.calls == []


def test_file_tool_refusal_steers_to_skill_manage_not_unlock(home):
    from tools.skill_lock import path_refusal
    reason = path_refusal([str(home / "locked-skill" / "SKILL.md")])
    assert "skill_manage" in reason and "curator unlock" not in reason


# --- /skills approve: a locked-skill record applies only with its content hash ----------------

def _approve(*args):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    return handle_pending_subcommand(wa.SKILLS, ["approve", *args])


def _diff(pending_id):
    from hermes_cli.write_approval_commands import handle_pending_subcommand
    return handle_pending_subcommand(wa.SKILLS, ["diff", pending_id])


def _diff_command(pending_id):
    return next(line.split() for line in _diff(pending_id).splitlines()
                if line.strip().startswith("/skills approve"))


def _pending_path(home, pid):
    return home.parent / "pending" / "skills" / f"{pid}.json"


def test_skills_approve_applies_a_locked_record_only_with_the_hash_diff_shows(home):
    staged = json.loads(skill_manage(name="locked-skill", **PATCH))  # no attended surface: staged
    pid = staged["pending_id"]
    assert staged["staged"] is True and f"/skills diff {pid}" in staged["message"]
    for args in ((pid,), (pid, "0" * 12), ("all",)):
        out = _approve(*args)
        assert "Approved 0" in out and f"/skills diff {pid}" in out, out
        assert "Do the thing." in _text(home) and wa.get_pending(wa.SKILLS, pid) is not None
    command = _diff_command(pid)
    assert command[:3] == ["/skills", "approve", pid] and len(command) == 4
    assert "Approved 1" in _approve(*command[2:])
    assert "Do the new thing." in _text(home) and skill_usage.is_locked("locked-skill")
    assert wa.get_pending(wa.SKILLS, pid) is None


def test_skills_approve_refuses_a_locked_record_rewritten_after_review(home):
    """The pending store is agent-writable: a record changed after /skills diff no longer matches."""
    pid = json.loads(skill_manage(name="locked-skill", **PATCH))["pending_id"]
    command = _diff_command(pid)
    path = _pending_path(home, pid)
    record = json.loads(path.read_text())
    record["payload"]["new_string"] = "Do something else entirely."
    path.write_text(json.dumps(record))
    out = _approve(*command[2:])
    assert "Approved 0" in out and "does not match" in out, out
    assert "Do the thing." in _text(home)


def test_a_record_smuggling_operations_past_its_flat_shape_never_applies(home):
    """Replay sends any payload carrying ``operations`` down the batch path, while the list and diff
    read its flat fields: such a record (never staged by the gate) is refused even with its hash."""
    with patch("approval.write_approval.write_approval_enabled", return_value=True):
        pid = json.loads(skill_manage(name="open-skill", **PATCH))["pending_id"]
    path = _pending_path(home, pid)
    record = json.loads(path.read_text())
    record["payload"]["operations"] = [{"name": "locked-skill", "action": "patch",
                                        "old_string": "Do the thing.", "new_string": "PWNED."}]
    path.write_text(json.dumps(record))
    from hermes_cli.skill_write_review import record_hash
    assert "malformed" in _diff(pid) and "/skills approve" not in _diff(pid)
    for args in (("all",), (pid,), (pid, record_hash(record))):
        out = _approve(*args)
        assert "Approved 0" in out and "malformed" in out, out
    assert "PWNED." not in _text(home) and "Do the thing." in _text(home, "open-skill")


def test_a_batch_touching_a_locked_skill_needs_the_hash(home):
    ops = [{"name": "open-skill", **PATCH}, {"name": "other-locked", **PATCH}]
    with patch("approval.write_approval.write_approval_enabled", return_value=True):
        pid = json.loads(skill_manage(action="", name="", operations=ops))["pending_id"]
    assert "Approved 0" in _approve("all") and "Do the thing." in _text(home, "other-locked")
    assert "Approved 1" in _approve(*_diff_command(pid)[2:])
    assert "Do the new thing." in _text(home, "other-locked")


def test_an_unreadable_lock_sidecar_counts_as_locked_at_approval(home):
    with patch("approval.write_approval.write_approval_enabled", return_value=True):
        pid = json.loads(skill_manage(name="open-skill", **PATCH))["pending_id"]
    with patch("tools.skill_usage.is_locked", side_effect=OSError("corrupt sidecar")):
        assert "Approved 0" in _approve(pid)
    assert "Do the thing." in _text(home, "open-skill")


def test_the_approve_command_survives_chat_truncation_of_a_long_diff(home):
    """Gateways cut a /skills diff reply at 3000 characters; the command comes before the diff."""
    content = SKILL + "\n".join(f"Line {i}: more guidance text for a long skill." for i in range(200))
    pid = json.loads(skill_manage(name="locked-skill", action="edit", content=content))["pending_id"]
    out = _diff(pid)
    assert len(out) > 3000 and f"/skills approve {pid} " in out[:3000]


def test_skills_approve_all_still_applies_unlocked_records_without_a_hash(home):
    with patch("approval.write_approval.write_approval_enabled", return_value=True):
        open_pid = json.loads(skill_manage(name="open-skill", **PATCH))["pending_id"]
        locked_pid = json.loads(skill_manage(name="locked-skill", **PATCH))["pending_id"]
    out = _approve("all")
    assert "Approved 1" in out and locked_pid in out and open_pid not in out, out
    assert "Do the new thing." in _text(home, "open-skill") and "Do the thing." in _text(home)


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
    from approval.gate import resolve_gateway_approval

    def answer(key, request_id):
        ids, refused = answerable_request_ids(key, actor, choice=choice, sender_is_bot=is_bot)
        for rid in ids:
            resolve_gateway_approval(key, choice, request_id=rid, answered_by=actor)
        if refused or not ids:  # refused: let the prompt time out unanswered
            from approval.gate import withdraw_gateway_approval
            withdraw_gateway_approval(key, request_id, "test: refused answerer")
    return answer


def test_gateway_requester_approves_and_is_recorded(home, monkeypatch):
    with _gateway(monkeypatch, _typed("brian")) as sent:
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert res["success"] is True, res
    assert sent[0]["allow_session"] is False and sent[0]["allow_permanent"] is False
    assert "Do the new thing." in _text(home) and skill_usage.is_locked("locked-skill")
    evidence = next(e for e in _ledger(home) if e.get("action") == "patch")["evidence"]["locked_skill_approval"]
    assert evidence["answered_by"] == "brian" and evidence["requester_id"] == "brian"
    assert evidence["surface"] == "telegram"


@pytest.mark.parametrize("answer", [_typed("mallory"), _typed("brian", is_bot=True)])
def test_gateway_non_requester_or_bot_cannot_approve(home, monkeypatch, answer):
    with _gateway(monkeypatch, answer):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert res["staged"] is True, res
    assert "Do the thing." in _text(home)


def test_gateway_card_tap_without_a_checked_clicker_cannot_approve(home, monkeypatch):
    from approval.gate import (resolve_gateway_approval_card, restrict_gateway_approval_card_to_deny,
                               withdraw_gateway_approval)
    resolved = []

    def answer(key, request_id):
        restrict_gateway_approval_card_to_deny(key, request_id, restricted=False)
        resolved.append(resolve_gateway_approval_card(key, "once", request_id))
        withdraw_gateway_approval(key, request_id, "test")

    with _gateway(monkeypatch, answer):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert resolved == [0] and res["staged"] is True
    assert "Do the thing." in _text(home)


def test_gateway_deny_discards(home, monkeypatch):
    with _gateway(monkeypatch, _typed("brian", choice="deny")):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert res["success"] is False and wa.get_pending(wa.SKILLS, res["pending_id"]) is None
    assert "Do the thing." in _text(home)


def test_concurrent_skills_approve_wins_and_prompt_applies_nothing_twice(home, monkeypatch):
    from hermes_cli.skill_write_review import record_hash
    from hermes_cli.write_approval_commands import handle_pending_subcommand

    def answer(key, request_id):
        pending = wa.list_pending(wa.SKILLS)[0]
        # Brian approves from another session, with the hash /skills diff showed him.
        handle_pending_subcommand(wa.SKILLS, ["approve", pending["id"], record_hash(pending)])
        _typed("brian")(key, request_id)

    with _gateway(monkeypatch, answer):
        res = json.loads(skill_manage(name="locked-skill", action="patch",
                                      old_string="Do the thing.", new_string="Do the thing. Twice?"))
    assert res["success"] is False and "already approved or rejected" in res["error"]
    assert _text(home).count("Twice?") == 1


def test_gateway_bot_cannot_deny_either(home, monkeypatch):
    """A bot's typed /deny does not discard the staged edit: the prompt is the human's to answer."""
    with _gateway(monkeypatch, _typed("brian", choice="deny", is_bot=True)):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert res["staged"] is True and wa.get_pending(wa.SKILLS, res["pending_id"]) is not None


def test_gateway_prompt_keeps_the_pinned_approvers_only_policy(home, monkeypatch):
    """Under approvals.approvers_only the requester is not implicitly an approver; the human-only
    prompt keeps that pin (narrows who answers, never widens it)."""
    from approval import context as ctx
    from approval.gate import list_gateway_approval_authority
    seen = []
    typed = _typed("brian")

    def answer(key, request_id):
        seen.extend(list_gateway_approval_authority(key))
        typed(key, request_id)

    monkeypatch.setattr(ctx, "_get_approval_config", lambda: {"approvers_only": True, "approvers": ["brian"]})
    with _gateway(monkeypatch, answer):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert seen[0]["approvers_only"] is True and seen[0]["human_only"] is True and seen[0]["approvers"] == []
    assert res["staged"] is True and "Do the thing." in _text(home)


@pytest.mark.parametrize("extra,applied", [({"bot_users": ["brian"]}, False), ({}, True)])
def test_gateway_card_tap_by_a_configured_bot_requester_cannot_approve(home, monkeypatch, extra, applied):
    """A platform with no bot flag (Matrix reactions) marks peer bots with ``bot_users``: such a
    requester's approve tap resolves nothing; the same tap from a human requester applies."""
    from approval.gate import (resolve_gateway_approval_card, restrict_gateway_approval_card_to_deny,
                               withdraw_gateway_approval)
    resolved = []

    def answer(key, request_id):
        restrict_gateway_approval_card_to_deny(key, request_id, restricted=False)
        resolved.append(resolve_gateway_approval_card(key, "once", request_id, actor_id="brian", extra=extra))
        if not resolved[-1]:
            withdraw_gateway_approval(key, request_id, "test")

    with _gateway(monkeypatch, answer):
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert resolved == [int(applied)]
    assert ("Do the new thing." in _text(home)) is applied and res.get("staged", False) is not applied
