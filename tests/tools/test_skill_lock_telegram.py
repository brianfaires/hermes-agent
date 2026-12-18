"""Locked-skill edits ask the user on Telegram (fork, card t_94c60fed).

E2E through the real ``skill_manage`` dispatch against a temp HERMES_HOME with a Telegram home
channel configured in its env; only the plugin's standalone sender is replaced, by one that records
what would be sent. Every staged write to a locked skill sends one request (diff picture + Approve /
Reject buttons carrying the exact ``/skills approve <id> <hash>``), from a Kanban worker or an
attended session alike, and nothing applies until that command runs.
"""

import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from approval import write_approval as wa
from hermes_cli.write_approval_commands import handle_pending_subcommand, record_hash
from tools import skill_usage
from tools.skill_manager_tool import _create_skill, skill_manage

SKILL = """\
---
name: locked-skill
description: A locked skill.
---

# Locked

Step 1: Do the thing quickly and carefully.
"""
PATCH = dict(action="patch", old_string="Do the thing", new_string="Do the new thing")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    skills = tmp_path / ".hermes" / "skills"
    skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(skills.parent))
    for var in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_CRON_SESSION",
                "HERMES_KANBAN_TASK", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-bot-token")
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "4242")
    with patch("tools.skills_tool.SKILLS_DIR", skills), \
            patch("agent.skill_utils.get_all_skills_dirs", return_value=[skills]):
        for name in ("locked-skill", "open-skill"):
            assert _create_skill(name, SKILL.replace("locked-skill", name))["success"]
        assert skill_usage.set_locked("locked-skill", True)
        yield skills


class _Telegram:
    """Stands in for the Telegram plugin's standalone sender; keeps what each send carried."""

    def __init__(self, result=None):
        self.sent, self.result = [], result or {"success": True, "message_id": "77"}

    async def __call__(self, pconfig, chat_id, message, *, thread_id=None, media_files=None, buttons=None, **kw):
        (path, _voice), = media_files
        media = Path(path).read_bytes()  # the picture only lives for the duration of the send
        self.sent.append({"chat_id": chat_id, "caption": message, "media": media, "path": path,
                          "buttons": buttons, "as_document": kw.get("force_document")})
        return self.result


@contextmanager
def _telegram(result=None):
    sender = _Telegram(result)
    with patch("gateway.outbound.senders._plugin_standalone_sender", return_value=(sender, None)):
        yield sender


class _Prompt:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, command, description, **kwargs):
        self.calls.append(command)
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


def test_kanban_worker_edit_sends_one_request_and_applies_only_on_the_exact_approve(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with _telegram() as telegram:
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert res["staged"] is True and res["approval_requested"] == "telegram", res
    assert "Do the thing quickly" in _text(home)
    (sent,) = telegram.sent
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    pid, digest = rec["id"], record_hash(rec)
    assert sent["chat_id"] == "4242" and sent["media"].startswith(PNG_MAGIC)
    assert f"/skills approve {pid} {digest}" in sent["caption"] and "Kanban card t_worker" in sent["caption"]
    assert [data for _label, data in sent["buttons"][0]] == [f"sk:a:{pid}:{digest}", f"sk:r:{pid}"]
    assert sent["as_document"] is False  # a small picture goes as a photo

    assert "Failed" in handle_pending_subcommand(wa.SKILLS, ["approve", "all"])
    assert "Failed" in handle_pending_subcommand(wa.SKILLS, ["approve", pid, "0" * 12])
    assert "Do the thing quickly" in _text(home)
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", pid, digest])
    assert "Do the new thing quickly" in _text(home)
    assert skill_usage.is_locked("locked-skill")


def test_attended_session_asks_on_telegram_instead_of_inline(home, monkeypatch):
    prompt = _Prompt("once")
    with _cli(monkeypatch, prompt), _telegram() as telegram:
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert prompt.calls == [] and len(telegram.sent) == 1
    assert res["staged"] is True and "Telegram" in res["message"]
    assert "From: local session" in telegram.sent[0]["caption"]
    assert "Do the thing quickly" in _text(home)


def test_undelivered_request_falls_back_to_the_inline_prompt(home, monkeypatch):
    prompt = _Prompt("once")
    with _cli(monkeypatch, prompt), _telegram({"error": "Telegram send failed: Forbidden"}) as telegram:
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert len(telegram.sent) == 1 and len(prompt.calls) == 1
    assert res["success"] is True and "Do the new thing quickly" in _text(home)


def test_no_home_channel_sends_nothing_and_keeps_the_staged_result(home, monkeypatch):
    monkeypatch.delenv("TELEGRAM_HOME_CHANNEL")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with _telegram() as telegram:
        res = json.loads(skill_manage(name="locked-skill", **PATCH))
    assert telegram.sent == [] and "approval_requested" not in res
    assert f"/skills diff {res['pending_id']}" in res["message"]


def test_unlocked_skill_edit_sends_no_request(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with _telegram() as telegram:
        res = json.loads(skill_manage(name="open-skill", **PATCH))
    assert res["success"] is True and telegram.sent == []
    assert "Do the new thing quickly" in _text(home, "open-skill")


def test_the_picture_shows_the_change_inline_not_as_whole_lines(home):
    """One changed line renders as one row with the old words struck and the new ones added."""
    from agent.diff_image import build_rows
    rec = {"id": "deadbeef", "payload": {"name": "locked-skill", **PATCH}}
    (label, old, new), = wa.skill_pending_file_changes(rec)
    assert label == "locked-skill/SKILL.md" and old == SKILL and "Do the new thing quickly" in new
    changed = [r for r in build_rows(old.splitlines(True), new.splitlines(True), 1, 0.4, 6, 140)
               if r.kind not in ("ctx", "skip")]
    assert [r.kind for r in changed] == ["mod"]
    assert [(s.kind, s.text) for s in changed[0].segs if s.kind in ("del", "add")] == [("add", "new ")]


def test_a_tall_picture_goes_as_an_uncompressed_document(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    body = "".join(f"Line {i}: a fairly long sentence that keeps going so it wraps on a phone screen.\n"
                   for i in range(200))
    with _telegram() as telegram:
        res = json.loads(skill_manage(name="locked-skill", action="write_file", file_path="references/big.md",
                                      file_content=body))
    assert res["approval_requested"] == "telegram"
    (sent,) = telegram.sent
    assert sent["media"].startswith(PNG_MAGIC) and sent["as_document"] is True
