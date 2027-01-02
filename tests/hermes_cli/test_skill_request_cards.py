"""The user's answer to a locked-skill request reaches the waiting Kanban card (fork, card t_7d794ce7).

Real staging, ``kanban_block``, ``/skills approve|reject`` and board, all in a temp home.
"""

import json
from unittest.mock import patch

import pytest

from approval import write_approval as wa
from hermes_cli import kanban_db as kb
from hermes_cli import skill_request_cards as cards
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.skill_write_review import record_hash
from hermes_cli.write_approval_commands import handle_pending_subcommand
from tools import skill_usage
from tools.kanban_tools import _handle_block
from tools.skill_manager_tool import _create_skill, skill_manage

SKILL = "---\nname: {}\ndescription: d\n---\n\nDo the thing.\n"


@pytest.fixture
def skills(tmp_path, monkeypatch):
    root = tmp_path / ".hermes" / "skills"
    root.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root.parent))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban"))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    with patch("tools.skills_tool.SKILLS_DIR", root), \
            patch("agent.skill_utils.get_all_skills_dirs", return_value=[root]):
        for name in ("one", "two"):
            assert _create_skill(name, SKILL.format(name))["success"]
            assert skill_usage.set_locked(name, True)
        yield root


def _card() -> str:
    with connect_closing() as conn:
        return kb.create_task(conn, title="card", assignee="ang", workspace_kind="scratch")


def _stage(monkeypatch, card: str, skill: str = "one") -> str:
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    staged = json.loads(skill_manage(name=skill, action="patch", old_string="the thing", new_string="the new thing"))
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert f"'Resumes on tap: {staged['pending_id']}'" in staged["message"]
    return staged["pending_id"]


def _block(monkeypatch, card: str, reason: str) -> dict:
    """What a dispatched worker's own kanban_block call answers."""
    with connect_closing() as conn:
        assert kb.claim_task(conn, card)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.latest_run(conn, card).id))
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    result = json.loads(_handle_block({"reason": reason, "kind": "needs_input"}))
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert "error" not in result, result
    return result


def _approve(pid: str) -> str:
    return handle_pending_subcommand(wa.SKILLS, ["approve", pid, record_hash(wa.get_pending(wa.SKILLS, pid))])


def _status(card: str) -> str:
    with connect_closing() as conn:
        return kb.get_task(conn, card).status


def _comments(card: str) -> list[str]:
    with connect_closing() as conn:
        return [c.body for c in kb.list_comments(conn, card)]


@pytest.mark.parametrize("approve", [True, False])
def test_one_answer_resumes_the_card_and_its_next_question_still_reaches_the_user(skills, monkeypatch, approve):
    card = _card()
    pid = _stage(monkeypatch, card)
    assert _block(monkeypatch, card, f"**Needs you:** tap.\n**Resumes on tap:** `{pid}`")["status"] == "blocked"
    out = _approve(pid) if approve else handle_pending_subcommand(wa.SKILLS, ["reject", pid])
    assert out.endswith("\nThe card waiting on this continues by itself.")
    assert ("the new thing" in (skills / "one" / "SKILL.md").read_text()) is approve
    assert _status(card) == "ready"
    answer, resumed = _comments(card)
    assert answer.startswith(f"Skill request {pid} answered: {'approved and applied' if approve else 'rejected'}.")
    assert resumed.startswith("Resumed:")
    # A separate decision right after is a new question, not a block loop sent to triage.
    assert _block(monkeypatch, card, "**Needs you:** merge?")["status"] == "blocked"


def test_a_card_that_also_waits_on_something_else_keeps_the_answer_and_stays_blocked(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Tap Approve on {pid}, and choose A or B.")
    assert _approve(pid) == "Approved 1 skills write(s)."
    assert _status(card) == "blocked" and len(_comments(card)) == 1


def test_a_card_waiting_on_two_requests_resumes_after_the_last_answer(skills, monkeypatch):
    """One of them was staged by another card: the weekly batch asks for several at once."""
    card, other = _card(), _card()
    first, second = _stage(monkeypatch, card, "one"), _stage(monkeypatch, other, "two")
    _block(monkeypatch, card, f"Resumes on tap: {first}, {second}")
    handle_pending_subcommand(wa.SKILLS, ["reject", first])
    assert _status(card) == "blocked"
    _approve(second)
    assert _status(card) == "ready" and _status(other) == "ready"
    assert any(c.startswith(f"Skill request {second} answered: approved") for c in _comments(card))


def test_an_answer_that_comes_before_the_block_is_not_lost_and_cannot_loop(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _approve(pid)
    result = _block(monkeypatch, card, f"Resumes on tap: {pid}")
    assert result["status"] == "ready" and "already answered" in result["note"]
    assert _block(monkeypatch, card, f"Resumes on tap: {pid}")["status"] == "ready"
    assert _block(monkeypatch, card, f"Resumes on tap: {pid}")["status"] == "triage"


def test_after_an_answer_that_came_first_the_next_question_reaches_the_user(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _approve(pid)
    assert _block(monkeypatch, card, f"Resumes on tap: {pid}")["status"] == "ready"
    assert _block(monkeypatch, card, "**Needs you:** merge?")["status"] == "blocked"


def test_a_card_that_blocks_after_another_cards_request_was_rejected_learns_that(skills, monkeypatch):
    stager, waiter = _card(), _card()
    first, second = _stage(monkeypatch, stager, "one"), _stage(monkeypatch, stager, "two")
    handle_pending_subcommand(wa.SKILLS, ["reject", first])
    assert _block(monkeypatch, waiter, f"Resumes on tap: {first}, {second}")["status"] == "blocked"
    _approve(second)
    bodies = _comments(waiter)
    assert _status(waiter) == "ready" and len(bodies) == 3
    assert bodies[0].startswith(f"Skill request {first} answered: rejected")


def test_an_approval_that_no_longer_applies_resumes_the_card_to_propose_again(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Resumes on tap: {pid}")
    skill_md = skills / "one" / "SKILL.md"
    skill_md.write_text(skill_md.read_text() + "\nEdited.\n")
    assert "was dropped" in _approve(pid)
    assert _status(card) == "ready" and "Stage it again" in _comments(card)[0]


def test_an_approval_that_fails_resumes_the_card_once_and_a_new_ask_waits(skills, monkeypatch):
    from tools import skill_manager_tool
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Resumes on tap: {pid}")
    monkeypatch.setattr(skill_manager_tool, "apply_skill_pending",
                        lambda *a, **k: json.dumps({"success": False, "error": "no match"}))
    assert "stays pending" in _approve(pid)
    assert _status(card) == "ready" and "no match" in _comments(card)[0]
    assert _block(monkeypatch, card, f"Resumes on tap: {pid}")["status"] == "blocked"


def test_a_refused_approval_tells_the_card_nothing(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Resumes on tap: {pid}")
    assert "hash does not match" in handle_pending_subcommand(wa.SKILLS, ["approve", pid, "f" * 12])
    assert _status(card) == "blocked" and _comments(card) == []


def test_an_unreachable_board_keeps_the_approval_and_says_so(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Resumes on tap: {pid}")
    monkeypatch.setattr(kb, "add_comment", lambda *a: (_ for _ in ()).throw(OSError("locked")))
    out = _approve(pid)
    assert out.startswith("Approved 1") and f"Kanban card {card} could not be told" in out
    assert "the new thing" in (skills / "one" / "SKILL.md").read_text() and wa.get_pending(wa.SKILLS, pid) is None


def test_an_answer_before_the_block_resumes_a_card_that_had_asked_something_earlier(skills, monkeypatch):
    card = _card()
    _block(monkeypatch, card, "A or B?")
    with connect_closing() as conn:
        assert kb.unblock_task(conn, card)
    pid = _stage(monkeypatch, card)
    _approve(pid)
    assert _block(monkeypatch, card, f"Resumes on tap: {pid}")["status"] == "ready"


def test_blocking_again_on_the_same_request_still_counts_as_a_loop(skills, monkeypatch):
    card = _card()
    assert _block(monkeypatch, card, "Resumes on tap: deadbeef")["status"] == "blocked"
    with connect_closing() as conn:
        assert kb.unblock_task(conn, card)
    assert _block(monkeypatch, card, "Resumes on tap: deadbeef")["status"] == "triage"


def test_a_card_parked_by_the_failure_breaker_is_not_resumed_by_its_old_reason(skills, monkeypatch):
    card = _card()
    pid = _stage(monkeypatch, card)
    _block(monkeypatch, card, f"Resumes on tap: {pid}")
    with connect_closing() as conn:
        assert kb.unblock_task(conn, card) and kb.claim_task(conn, card)
        kb._record_task_failure(conn, card, "boom", outcome="crashed", failure_limit=1, release_claim=True,
                                end_run=True)
    assert _status(card) == "blocked"
    _approve(pid)
    assert _status(card) == "blocked"


@pytest.mark.parametrize("reason", [
    "Resumes on tap: 0a1b2c3d (one)",
    "Tap Approve. Resumes on tap: 0a1b2c3d",
    "Also decide on the DB. (No 'Resumes on tap: 0a1b2c3d' line: I need your decision.)",
])
def test_an_ambiguous_wait_line_is_refused_not_guessed(skills, monkeypatch, reason):
    card = _card()
    with connect_closing() as conn:
        assert kb.claim_task(conn, card)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.latest_run(conn, card).id))
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    result = json.loads(_handle_block({"reason": reason, "kind": "needs_input"}))
    assert "can't tell what this card waits on" in result["error"] and _status(card) == "running"


@pytest.mark.parametrize("reason, ids", [
    ("Do it.\n- **Resumes on tap:** `0a1b2c3d`, 11111111 and 22222222.\nsee 33333333",
     ["0a1b2c3d", "11111111", "22222222"]),
    ("Also decide on the DB. (No 'Resumes on tap: 0a1b2c3d' line: I need your decision.)", []),
    ("## Resumes on tap : 0a1b2c3d", ["0a1b2c3d"]),
    ("1. Resumes on tap: 0a1b2c3d", ["0a1b2c3d"]),
    ("Resumes on tap: t_0a1b2c3d", []),
    ("Approve 0a1b2c3d", []),
    (None, []),
])
def test_only_ids_on_a_line_of_their_own_count(reason, ids):
    assert cards.waited_ids(reason) == ids
