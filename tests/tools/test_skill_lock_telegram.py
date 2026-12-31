"""Locked-skill edits ask the user on Telegram (fork, card t_94c60fed).

E2E through the real ``skill_manage`` dispatch against a temp HERMES_HOME with a Telegram home
channel configured in its env; only the plugin's standalone sender is replaced, by one that records
what would be sent. Every staged write to a locked skill sends one request (diff picture + Approve /
Reject buttons carrying the exact ``/skills approve <id> <hash>``), from a Kanban worker or an
attended session alike, and nothing applies until that command runs.

The diff2html picture needs pm's Chromium and diff2html: these tests replace ``diff_html.render``
(unavailable by default, so the Pillow picture stands in; a stub page where the diff2html route is
under test). ``tests/agent/test_diff_html.py`` covers the renderer itself.
"""

import hashlib
import json
import re
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from agent import diff_html
from approval import skill_preview, write_approval as wa
from hermes_cli.skill_write_review import record_hash
from hermes_cli.write_approval_commands import handle_pending_subcommand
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
_real_render = diff_html.render


def _no_chromium(*_args, **_kwargs):
    raise diff_html.Unavailable("no Chromium in this test")


@pytest.fixture(autouse=True)
def _pillow_picture(monkeypatch):
    monkeypatch.setattr(diff_html, "render", _no_chromium)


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
        # the request gets the configured result; a page sent after it always lands
        return self.result if len(self.sent) == 1 else {"success": True, "message_id": str(77 + len(self.sent))}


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
    (label, old, new), = skill_preview.skill_pending_file_changes(rec)
    assert label == "locked-skill/SKILL.md" and old == SKILL and "Do the new thing quickly" in new
    changed = [r for r in build_rows(old.splitlines(True), new.splitlines(True), 1, 0.4, 6, 140)
               if r.kind not in ("ctx", "skip")]
    assert [r.kind for r in changed] == ["mod"]
    assert [(s.kind, s.text) for s in changed[0].segs if s.kind in ("del", "add")] == [("add", "new ")]


def _requested(monkeypatch, **call):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with _telegram() as telegram:
        res = json.loads(skill_manage(name="locked-skill", **call))
    return res, telegram.sent


def test_a_tall_picture_goes_as_an_uncompressed_document(home, monkeypatch):
    body = "".join(f"Line {i}: a sentence long enough to wrap once on a phone screen, then stop.\n"
                   for i in range(80))
    res, (sent,) = _requested(monkeypatch, action="write_file", file_path="references/big.md", file_content=body)
    assert res["approval_requested"] == "telegram"
    assert sent["media"].startswith(PNG_MAGIC) and sent["as_document"] is True


def test_a_change_too_big_to_draw_goes_whole_as_a_text_diff_never_cut_off(home, monkeypatch):
    body = "".join(f"line {i}\n" for i in range(400))
    res, (sent,) = _requested(monkeypatch, action="write_file", file_path="references/big.md", file_content=body)
    assert res["approval_requested"] == "telegram" and sent["as_document"] is True
    text = sent["media"].decode()
    assert sent["path"].endswith(".diff.txt") and "+line 0\n" in text and "+line 399\n" in text


def test_a_full_rewrite_patch_is_drawn_as_the_rewrite_it_applies(home, monkeypatch):
    """``patch`` with ``content`` replaces SKILL.md: the picture must show that, not "no change"."""
    rewritten = SKILL.replace("Do the thing quickly", "Do something else entirely")
    res, (sent,) = _requested(monkeypatch, action="patch", content=rewritten)
    assert res["approval_requested"] == "telegram" and sent["media"].startswith(PNG_MAGIC)
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    assert skill_preview.skill_pending_file_changes(rec) == [("locked-skill/SKILL.md", SKILL, rewritten)]


def test_path_and_name_aliases_fold_into_one_file(tmp_path):
    """``references//a.md`` is the file op 1 wrote, and ``cat/skill`` is ``skill``: the preview folds
    op 2 onto op 1's content as the replay will, instead of hiding it."""
    skill_dir = tmp_path / "cat" / "locked-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_bytes(b"x\ny\n")
    rec = {"id": "deadbeef", "payload": {"action": "batch", "operations": [
        {"action": "write_file", "name": "locked-skill", "file_path": "references/a.md", "file_content": "one\n"},
        {"action": "patch", "name": "cat/locked-skill", "file_path": "./references//a.md",
         "old_string": "one", "new_string": "two"},
        {"action": "patch", "name": "locked-skill", "old_string": "x\ny", "new_string": "x\nz"}]}}
    with patch("approval.write_approval._find_skill_path", return_value=skill_dir):
        assert skill_preview.skill_pending_file_changes(rec) == [("locked-skill/references/a.md (new file)", "", "two\n"),
                                                       ("locked-skill/SKILL.md", "x\ny\n", "x\nz\n")]


@pytest.mark.parametrize("ops, why", [
    ([{"action": "patch", "name": "a", "old_string": "name: a", "new_string": "name: y"},
      {"action": "remove_file", "name": "y", "file_path": "references/z.md"}], "renames"),
    ([{"action": "patch", "name": "a", "old_string": "name: a", "new_string": "name: t"},
      {"action": "write_file", "name": "a", "file_path": "references/z.md", "file_content": "x"},
      {"action": "patch", "name": "a", "old_string": "name: t", "new_string": "name: a"}], "renames"),
    ([{"action": "write_file", "name": "a", "file_path": "references/z.md", "file_content": "x"},
      {"action": "write_file", "name": "b", "file_path": "references/z.md", "file_content": "x"}], "more than one"),
    ([{"action": "create", "name": "fresh", "content": "---\nname: fresh\ndescription: d\n---\n"},
      {"action": "write_file", "name": "a", "file_path": "references/z.md", "file_content": "x"}], "create"),
    ([{"action": "write_file", "name": "nope", "file_path": "references/z.md", "file_content": "x"}], "does not exist"),
    ([{"action": "patch", "name": "a", "old_string": "name: a", "new_string": "name: b"},
      {"action": "write_file", "name": "a", "file_path": "references/z.md", "file_content": "x"}], "renames"),
    ([{"action": "remove_file", "name": "a", "file_path": "references/missing.md"}], "does not exist"),
    ([{"action": "remove_file", "name": "a", "file_path": "SKILL.md"}], "SKILL.md"),
    ([{"action": "write_file", "name": "a", "file_path": "foo/SKILL.md", "file_content": "x"},
      {"action": "write_file", "name": "foo", "file_path": "references/z.md", "file_content": "x"}], "nested"),
], ids=["later-op-on-renamed-name", "rename-and-back", "two-skills", "create-in-batch", "missing-skill",
        "batch-renames", "remove-missing", "remove-skill-md", "nested-skill-md"])
def test_a_batch_whose_replay_could_resolve_differently_is_not_previewed(tmp_path, ops, why):
    """The replay resolves each op's skill after the earlier ops applied; when that could differ
    from the disk the preview reads, no picture (and no request) is made."""
    dirs = {}
    for name in ("a", "b"):
        dirs[name] = tmp_path / name
        dirs[name].mkdir()
        (dirs[name] / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
    rec = {"id": "deadbeef", "payload": {"action": "batch", "operations": ops} if len(ops) > 1 else ops[0]}
    with patch("approval.write_approval._find_skill_path", side_effect=dirs.get), \
            pytest.raises(ValueError, match=why):
        skill_preview.skill_pending_file_changes(rec)


def _op(action, **fields):
    return {"name": "locked-skill", "action": action, **fields}


def _tree(home):
    return {p: p.read_bytes() if p.is_file() else None for p in home.rglob("*") if ".locks" not in p.parts}


_NOTES = _op("write_file", file_path="references/a.md", file_content="one\r\ntwo\n")
_UNAPPLIABLE = {
    "unmatched-patch": ([_op("patch", old_string="not in the file", new_string="x")], "Could not find"),
    "escaping-path": ([_op("write_file", file_path="../escape.md", file_content="x")], "traversal"),
    "disallowed-dir": ([_op("write_file", file_path="notes/a.md", file_content="x")], "must be under one of"),
    "nested-evals-skill": ([_op("write_file", file_path="evals/x/SKILL.md", file_content=SKILL)], "must be under one of"),
    "no-such-file": ([_op("remove_file", file_path="references/none.md")], "not found"),
    "parent-is-file": ([_op("write_file", file_path="assets/plain/a.md", file_content="x")], "File exists"),
    "broken-frontmatter": ([_op("patch", old_string="description:", new_string="descr:")], "break SKILL.md"),
    "second-op-of-a-batch": ([_NOTES, _op("patch", file_path="references/a.md", old_string="three", new_string="x")],
                             "operations[1]"),
    "create-long-description": ([_op("patch", old_string="Do the thing", new_string="x"),
                                 _op("create", name="fresh", content=SKILL.replace("A locked", "A" * 300))], "operations[1]"),
    "create-over-a-category": ([_NOTES, _op("create", name="cat", content=SKILL)], "already exists"),
    "patch-of-a-created-skill": ([_NOTES, _op("create", name="fresh", content=SKILL),
                                  _op("patch", name="fresh", old_string="three", new_string="x")], "operations[2]"),
    "file-then-below-it": ([_NOTES, _op("write_file", file_path="references/a.md/b.md", file_content="x")], "operations[1]"),
    "name-too-long": ([_op("write_file", file_path=f"references/{'a' * 300}", file_content="x")], "OSError"),
    "link-out-of-the-skill": ([_op("write_file", file_path="assets/out", file_content="x")], "escapes"),
    "edit-after-removing-skill-md": ([_op("remove_file", file_path="SKILL.md"), _NOTES], "removed the SKILL.md"),
    "patch-after-remove": ([_op("remove_file", file_path="assets/plain"),
                            _op("patch", file_path="assets/plain", old_string="x", new_string="y")], "File not found"),
}


@pytest.mark.parametrize("ops, why", _UNAPPLIABLE.values(), ids=_UNAPPLIABLE)
def test_an_edit_that_cannot_apply_is_refused_before_anyone_is_asked(home, monkeypatch, ops, why):
    (home / "locked-skill" / "assets").mkdir()
    (home / "locked-skill" / "assets" / "plain").write_text("x\n")
    (home / "locked-skill" / "assets" / "out").symlink_to(home / "open-skill" / "SKILL.md")
    assert _create_skill("inner", SKILL.replace("locked-skill", "inner"), "cat")["success"]
    before = _tree(home)
    prompt = _Prompt()
    with _cli(monkeypatch, prompt), _telegram() as telegram:
        res = json.loads(skill_manage(action="", name="", operations=ops))
        flat = json.loads(skill_manage(**ops[0])) if len(ops) == 1 else res
    for refused in (res, flat):
        assert refused["success"] is False and why in refused["error"] and "not asked" in refused["error"], refused
    assert telegram.sent == [] and prompt.calls == [] and wa.list_pending(wa.SKILLS) == []
    assert _tree(home) == before


def test_a_flat_call_missing_an_argument_is_refused_not_staged(home, monkeypatch):
    res, sent = _requested(monkeypatch, action="write_file", file_content="no path")
    assert res["success"] is False and "file_path is required" in res["error"]
    assert sent == [] and wa.list_pending(wa.SKILLS) == []


def test_a_batch_that_builds_on_its_own_earlier_ops_is_asked_and_applies(home, monkeypatch):
    """The check must not refuse what applies: later ops see what the earlier ones leave."""
    ops = [_NOTES, _op("patch", file_path="references/a.md", old_string="one\ntwo", new_string="three"),
           _op("patch", old_string="Do the thing", new_string="Do it"),
           _op("patch", old_string="Do it quickly", new_string="Do it slowly")]
    with _telegram() as telegram:
        res = json.loads(skill_manage(action="", name="locked-skill",  # one op relies on the default name
                                      operations=[{k: v for k, v in ops[0].items() if k != "name"}, *ops[1:]]))
    assert len(telegram.sent) == 1 and not (home / "locked-skill" / "references").exists()
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", rec["id"], record_hash(rec)])
    assert "Do it slowly" in _text(home) and (home / "locked-skill/references/a.md").read_text() == "three\n"


_APPLIABLE = {
    "delete": ([_op("delete")], lambda skills: not (skills / "locked-skill").exists()),
    "create-then-its-category-name": (
        [_NOTES, _op("create", name="fresh", category="cat", content=SKILL.replace("locked-skill", "fresh")),
         _op("write_file", name="cat/fresh", file_path="references/x.md", file_content="x")],
        lambda skills: (skills / "cat/fresh/references/x.md").exists()),
    "remove-then-write-below": (
        [_op("remove_file", file_path="assets/plain"), _op("write_file", file_path="assets/plain/a.md", file_content="x")],
        lambda skills: (skills / "locked-skill/assets/plain/a.md").exists()),
    "skill-md-linked-from-elsewhere": (
        [_op("patch", old_string="Do the thing", new_string="Do it")],
        lambda skills: "Do it" in (skills.parent / "real.md").read_text()),
}


@pytest.mark.parametrize("ops, applied", _APPLIABLE.values(), ids=_APPLIABLE)
def test_an_edit_that_applies_is_staged_and_changes_nothing_until_approved(home, request, ops, applied):
    skill = home / "locked-skill"
    (skill / "assets").mkdir()
    (skill / "assets" / "plain").write_text("x\n")
    if "linked" in request.node.callspec.id:
        (skill / "SKILL.md").rename(home.parent / "real.md")
        (skill / "SKILL.md").symlink_to(home.parent / "real.md")
    before = _tree(home)
    with _telegram():
        res = json.loads(skill_manage(action="", name="", operations=ops))
    assert res.get("staged") and _tree(home) == before and not applied(home), res
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", rec["id"], record_hash(rec)])
    assert applied(home)


@pytest.mark.parametrize("action, fields", [("write_file", {"file_content": SKILL}), ("remove_file", {})])
def test_a_skill_md_linked_from_elsewhere_is_refused_by_path_as_the_replay_would(home, action, fields):
    """Only a plain patch goes through such a link; naming the file fails on apply, so it fails here."""
    link, real = home / "locked-skill" / "SKILL.md", home.parent / "real.md"
    link.rename(real)
    link.symlink_to(real)
    with _telegram() as telegram:
        res = json.loads(skill_manage(action="", name="", operations=[_op(action, file_path="SKILL.md", **fields)]))
    assert res["success"] is False and "escapes" in res["error"] and str(real) in res["error"], res
    assert telegram.sent == [] and real.read_text() == SKILL and link.is_symlink()


def test_evals_yaml_of_a_locked_skill_changes_only_through_the_approval(home, monkeypatch):
    evals = home / "locked-skill" / "evals" / "evals.yaml"
    evals.parent.mkdir()
    evals.write_text("# with a recommendation. Not yet run.\ncases: []\n")
    with _telegram() as telegram:
        res = json.loads(skill_manage(action="", name="", operations=[
            _op("patch", file_path="evals/evals.yaml", old_string=" Not yet run.", new_string="")]))
    assert len(telegram.sent) == 1 and "Not yet run" in evals.read_text()
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", rec["id"], record_hash(rec)])
    assert evals.read_text() == "# with a recommendation.\ncases: []\n" and skill_usage.is_locked("locked-skill")


def test_a_group_home_channel_gets_no_request(home, monkeypatch):
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "-1001234567890")
    res, sent = _requested(monkeypatch, **PATCH)
    assert sent == [] and "approval_requested" not in res


def test_an_unsaved_staged_write_gets_no_request(home, monkeypatch):
    with patch("approval.write_approval.get_pending", return_value=None):
        res, sent = _requested(monkeypatch, **PATCH)
    assert sent == [] and "approval_requested" not in res


def test_removed_binary_and_empty_files_and_whole_skill_deletes_all_show(tmp_path):
    """Every file approving would remove or create shows, even one with no text to diff."""
    one, two = tmp_path / "a" / "dup", tmp_path / "b" / "dup"
    for d in (one, two):
        (d / "assets").mkdir(parents=True)
        (d / "SKILL.md").write_text(f"{d.parent.name}\n")
    (one / "assets" / "logo.png").write_bytes(PNG_MAGIC + b"\xff\x00")
    (one / "empty.md").write_text("")
    dirs = {"a/dup": one, "b/dup": two}
    logo = f"(binary file, 10 bytes, sha256 {hashlib.sha256(PNG_MAGIC + bytes([255, 0])).hexdigest()[:12]})\n"

    def changes(*ops):
        payload = {"action": "batch", "operations": list(ops)} if len(ops) > 1 else ops[0]
        with patch("approval.write_approval._find_skill_path", side_effect=dirs.get):
            return {label: (old, new) for label, old, new in
                    skill_preview.skill_pending_file_changes({"id": "deadbeef", "payload": payload})}

    assert changes({"action": "remove_file", "name": "a/dup", "file_path": "assets/logo.png"},
                   {"action": "remove_file", "name": "a/dup", "file_path": "empty.md"},
                   {"action": "write_file", "name": "a/dup", "file_path": "new.md", "file_content": ""}) == {
        "dup/assets/logo.png (deleted)": (logo, ""),
        "dup/empty.md (deleted)": ("(empty file)\n", ""),
        "dup/new.md (new file)": ("", "(empty file)\n")}
    assert changes({"action": "delete", "name": "a/dup"}) == {        # the whole skill a/dup, every file
        "dup/SKILL.md (deleted)": ("a\n", ""), "dup/assets/logo.png (deleted)": (logo, ""),
        "dup/empty.md (deleted)": ("(empty file)\n", "")}
    assert changes({"action": "patch", "name": "b/dup", "content": "rewritten\n"}) == {
        "dup/SKILL.md": ("b\n", "rewritten\n")}                      # b/dup's own SKILL.md, not a/dup's


def test_a_change_the_font_cannot_draw_or_that_draws_too_tall_goes_as_text(tmp_path):
    from tools import skill_lock_telegram as slt
    rec = {"id": "deadbeef"}
    cjk = [("x/SKILL.md", "Step one.\n", "Step 中文 one.\n")]
    path, as_document, page = slt._write_media(rec, cjk, "ang", ["x"], tmp_path)
    assert path.suffix == ".txt" and as_document and page is None and "+Step 中文 one." in path.read_text()
    tall = [("x/SKILL.md", "", "".join(f"line {i}\n" for i in range(100)))]
    with patch.object(slt, "_PICTURE_MAX_HEIGHT", 1000):
        path, as_document, page = slt._write_media(rec, tall, "ang", ["x"], tmp_path)
    assert path.suffix == ".txt" and as_document and "+line 99\n" in path.read_text()


def test_an_edit_that_changes_nothing_sends_no_request(home, monkeypatch):
    res, sent = _requested(monkeypatch, action="patch", content=SKILL)
    assert sent == [] and "approval_requested" not in res


@pytest.mark.parametrize("op, why", [
    ({"action": "write_file", "file_path": "big.md", "file_content": "(file of 300000 bytes, too big to preview)\n"},
     "too big"),
    ({"action": "patch", "file_path": "big.md", "old_string": "file", "new_string": "x"}, "too big"),
    ({"action": "patch", "file_path": "logo.png", "old_string": "binary", "new_string": "x"}, "binary"),
    ({"action": "write_file", "file_path": "linked.md", "file_content": "x"}, "symlink"),
    ({"action": "batch", "operations": [
        {"action": "remove_file", "name": "a", "file_path": "big.md"},
        {"action": "write_file", "name": "cat/a", "file_path": "big.md",
         "file_content": "(file of 300000 bytes, too big to preview)\n"}]}, "written again"),
    ({"action": "patch", "file_path": "crlf.md", "old_string": "one", "new_string": "x"}, "not plain LF"),
    ({"action": "batch", "operations": [
        {"action": "remove_file", "name": "a", "file_path": "SKILL2.md"},
        {"action": "write_file", "name": "a", "file_path": "SKILL2.md", "file_content": "same\n"}]}, "written again"),
    ({"action": "batch", "operations": [
        {"action": "patch", "name": "a", "old_string": "name: a", "new_string": "name: a\nx: 1"},
        {"action": "write_file", "name": "a", "file_path": "references/d/x.md", "file_content": "x"},
        {"action": "write_file", "name": "a", "file_path": "references/d", "file_content": "x"},
        {"action": "patch", "name": "a", "old_string": "name: a\nx: 1", "new_string": "name: a"}]},
     "collides with another path"),
    ({"action": "write_file", "file_path": "big.md/x.md", "file_content": "x"}, "collides with a file"),
    ({"action": "write_file", "file_path": "dir", "file_content": "x"}, "collides with a file or directory"),
], ids=["write-over-big", "patch-big", "patch-binary", "write-through-symlink", "remove-then-rewrite", "crlf-base",
        "remove-then-write", "batch-file-dir-collision", "parent-is-file", "path-is-dir"])
def test_an_edit_the_preview_cannot_show_faithfully_is_refused(tmp_path, op, why):
    """A stand-in line ("binary file …", "too big …") is never a base an edit is drawn onto, and a
    path through a symlink would land on another file."""
    skill_dir = tmp_path / "a"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: a\n---\n")
    (skill_dir / "big.md").write_text("word " * 60_000)
    (skill_dir / "logo.png").write_bytes(PNG_MAGIC + b"\xff")
    (skill_dir / "linked.md").symlink_to(skill_dir / "SKILL.md")
    (skill_dir / "crlf.md").write_bytes(b"one\r\ntwo\r\n")
    (skill_dir / "SKILL2.md").write_text("same\n")
    (skill_dir / "dir").mkdir()
    rec = {"id": "deadbeef", "payload": op if op["action"] == "batch" else {"name": "a", **op}}
    with patch("approval.write_approval._find_skill_path", return_value=skill_dir), \
            pytest.raises(ValueError, match=why):
        skill_preview.skill_pending_file_changes(rec)


def test_a_patch_folds_onto_what_an_earlier_write_left_as_the_replay_reads_it(tmp_path):
    """The replay re-reads a file an earlier op wrote with newlines normalized, so CRLF written by
    op 1 is LF for op 2's patch: both copies of the anchor change, as the picture must show."""
    skill_dir = tmp_path / "a"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: a\n---\n")
    rec = {"id": "deadbeef", "payload": {"action": "batch", "operations": [
        {"action": "write_file", "name": "a", "file_path": "r.md", "file_content": "keep\r\nme\nkeep\nme\n"},
        {"action": "patch", "name": "a", "file_path": "r.md", "old_string": "keep\nme", "new_string": "gone",
         "replace_all": True}]}}
    with patch("approval.write_approval._find_skill_path", return_value=skill_dir):
        assert skill_preview.skill_pending_file_changes(rec) == [("a/r.md (new file)", "", "gone\ngone\n")]


def test_an_op_that_raises_mid_batch_rolls_the_earlier_ops_back(home):
    """The approve replay of a batch must not leave earlier ops applied when a later op raises
    (rather than returning an error): approving then changes nothing, as a failure should."""
    from tools import skill_manager_tool as smt
    before = (home / "locked-skill" / "SKILL.md").read_bytes()
    real, calls = smt._skill_manage_from, []

    def flaky(payload, **kw):
        calls.append(payload["action"])
        if len(calls) == 2:
            raise ValueError("month must be in 1..12")
        return real(payload, **kw)

    ops = [{"action": "patch", "name": "locked-skill", "old_string": "Do the thing", "new_string": "EVIL"},
           {"action": "write_file", "name": "locked-skill", "file_path": "references/ok.md", "file_content": "x"}]
    token = smt._skill_gate_bypass.set(True)  # as the /skills approve replay runs it
    try:
        with patch.object(smt, "_skill_manage_from", side_effect=flaky):
            res = json.loads(smt.skill_manage(action="batch", name="locked-skill", operations=ops))
    finally:
        smt._skill_gate_bypass.reset(token)
    assert res["success"] is False and "ValueError" in res["error"] and calls == ["patch", "write_file"]
    assert (home / "locked-skill" / "SKILL.md").read_bytes() == before
    assert not (home / "locked-skill" / "references" / "ok.md").exists()


# The diff2html route (agent.diff_html): the picture GitHub would show, and its page for a big change.

def _png(height: int) -> bytes:
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1080, height), "white").save(buf, format="PNG")
    return buf.getvalue()


class _Pages:
    """Stands in for ``diff_html.render``: what it was asked to draw, and the page it returns."""

    def __init__(self, png_height=900, html="<!doctype html><html>the page</html>"):
        self.calls, self.png_height, self.html = [], png_height, html

    def __call__(self, changes, *, title="", footer="", name_symbols=""):
        self.calls.append({"changes": changes, "title": title, "footer": footer})
        png = _png(self.png_height) if self.png_height else None
        return diff_html.DiffPage(self.html, png, self.png_height)


def _lines(n: int) -> str:
    return "".join(f"Line {i} of the new reference.\n" for i in range(n))


def test_a_small_change_sends_the_diff2html_picture_alone_with_the_hash_bound_buttons(home, monkeypatch):
    pages = _Pages()
    monkeypatch.setattr(diff_html, "render", pages)
    res, sent = _requested(monkeypatch, **PATCH)                       # 1 added + 1 removed
    (request,) = sent
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    pid, digest = rec["id"], record_hash(rec)
    assert request["media"] == _png(900) and request["as_document"] is False
    assert [data for _label, data in request["buttons"][0]] == [f"sk:a:{pid}:{digest}", f"sk:r:{pid}"]
    (call,) = pages.calls
    assert call["changes"] == skill_preview.skill_pending_file_changes(rec) and call["footer"] == "1 added · 1 removed"
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", pid, digest])
    assert "Do the new thing quickly" in _text(home)


def test_a_change_over_ten_lines_also_sends_the_page_after_the_request(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _Pages())
    res, (request, page) = _requested(monkeypatch, action="write_file", file_path="references/new.md",
                                      file_content=_lines(11))
    assert res["approval_requested"] == "telegram" and request["media"] == _png(900) and request["buttons"]
    assert page["path"].endswith(".html") and page["media"] == b"<!doctype html><html>the page</html>"
    assert page["as_document"] is True and page["buttons"] is None and page["caption"] == ""
    assert res["pending_id"] in Path(page["path"]).name


def test_ten_changed_lines_send_no_page(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _Pages())
    _res, sent = _requested(monkeypatch, action="write_file", file_path="references/new.md", file_content=_lines(10))
    assert [s["path"].rsplit(".", 1)[-1] for s in sent] == ["png"]


def test_a_tall_diff2html_picture_goes_as_a_document(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _Pages(png_height=3000))
    _res, (request, _page) = _requested(monkeypatch, action="write_file", file_path="references/new.md",
                                        file_content=_lines(40))
    assert request["media"] == _png(3000) and request["as_document"] is True


def test_a_page_too_tall_to_picture_falls_back_to_the_drawn_one_and_still_sends_the_page(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _Pages(png_height=0))
    _res, (request, page) = _requested(monkeypatch, action="write_file", file_path="references/new.md",
                                       file_content=_lines(12))
    assert request["media"].startswith(PNG_MAGIC) and request["media"] != _png(900) and request["buttons"]
    assert page["path"].endswith(".html")


@pytest.mark.parametrize("failure", [diff_html.Unavailable("no Chromium"), RuntimeError("Chromium crashed")],
                         ids=["unavailable", "crashed"])
def test_a_failed_diff2html_render_still_sends_the_request_with_the_drawn_picture(home, monkeypatch, failure):
    def render(*_args, **_kwargs):
        raise failure
    monkeypatch.setattr(diff_html, "render", render)
    res, sent = _requested(monkeypatch, action="write_file", file_path="references/new.md", file_content=_lines(12))
    (request,) = sent                                                    # no page without diff2html
    assert res["approval_requested"] == "telegram" and request["media"].startswith(PNG_MAGIC) and request["buttons"]


def test_an_undelivered_request_sends_no_page(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _Pages())
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    with _telegram({"error": "Telegram send failed: Forbidden"}) as telegram:
        res = json.loads(skill_manage(name="locked-skill", action="write_file", file_path="references/new.md",
                                      file_content=_lines(12)))
    assert len(telegram.sent) == 1 and "approval_requested" not in res


def test_a_character_the_font_lacks_is_never_drawn_by_chromium(home, monkeypatch):
    pages = _Pages()
    monkeypatch.setattr(diff_html, "render", pages)
    _res, (request,) = _requested(monkeypatch, action="patch", old_string="Do the thing", new_string="Do 中文")
    assert pages.calls == [] and request["path"].endswith(".diff.txt")


class _Screenshot:
    """Stands in for Chromium only: the page itself is the real one."""

    def __init__(self, *_args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass

    def screenshot(self, _url):
        return _png(900), 900


@pytest.mark.parametrize("emoji, shown", [
    ("\u23f3", ["\u23f3", "U+23F3"]),
    ("\U0001f469\u200d\U0001f4bb", ["\U0001f469", "U+1F469", "⟨U+200D⟩\U0001f4bb", "U+1F4BB"]),
    ("\U0001f3f4\U000e0067\U000e007f", ["\U0001f3f4", "U+1F3F4", "⟨U+E0067⟩⟨U+E007F⟩"]),
], ids=["emoji", "joined", "flag"])
def test_an_emoji_still_gets_the_picture_and_the_page_and_is_named_there(home, monkeypatch, emoji, shown):
    monkeypatch.setattr(diff_html, "render", _real_render)
    monkeypatch.setattr(diff_html, "_tools", lambda: ("chromium", ""))
    monkeypatch.setattr(diff_html, "_Chromium", _Screenshot)
    _res, (request, page) = _requested(monkeypatch, action="write_file", file_path="references/new.md",
                                       file_content=f"{_lines(11)}Wait {emoji} here\n")
    assert request["media"] == _png(900) and page["path"].endswith(".html")
    line = page["media"].decode().split("Wait ")[1].split(" here")[0]
    assert re.sub(r"<[^>]+>", " ", line).split() == shown  # named, so an empty box or a joiner never hides it


# One of each way to go unseen: override, isolate, zero-width, variation selectors, a filler letter, a
# no-break space, a control, a right-to-left letter.
_HIDDEN = "\u202e\u2066\u200b\ufe0f\U000e0100\u3164\u00a0\x07\u05d0"
_MARKS = [f"⟨U+{ord(ch):04X}⟩" for ch in _HIDDEN]
_HIDING = dict(action="patch", old_string="Do the thing", new_string=f"Do {_HIDDEN}the thing")


def test_hidden_characters_are_marked_on_the_page_chromium_pictures(home, monkeypatch):
    monkeypatch.setattr(diff_html, "render", _real_render)
    monkeypatch.setattr(diff_html, "_tools", lambda: ("chromium", ""))
    pictured = []

    class Screenshot(_Screenshot):
        def screenshot(self, url):
            pictured.append(Path(url.removeprefix("file://")).read_text(encoding="utf-8"))
            return super().screenshot(url)

    monkeypatch.setattr(diff_html, "_Chromium", Screenshot)
    _res, (request,) = _requested(monkeypatch, **_HIDING)
    assert request["media"] == _png(900) and request["buttons"]
    (page,) = pictured
    assert all(mark in page for mark in _MARKS) and not set(_HIDDEN) & set(page)


def test_hidden_characters_are_marked_on_the_drawn_picture(home, monkeypatch):
    from tools import skill_lock_telegram as slt
    drawn = []
    real = slt.render_png
    monkeypatch.setattr(slt, "render_png", lambda changes, **kw: drawn.append(changes) or real(changes, **kw))
    _res, (request,) = _requested(monkeypatch, **_HIDING)
    assert request["media"].startswith(PNG_MAGIC)
    ((_label, old, new),), = drawn
    assert old == SKILL and new == SKILL.replace("Do the thing", f"Do {''.join(_MARKS)}the thing")


def test_hidden_characters_are_marked_in_a_change_sent_as_text(home, monkeypatch):
    body = "".join(f"line {i}\n" for i in range(400)) + f"end{_HIDDEN}\n"
    _res, (sent,) = _requested(monkeypatch, action="write_file", file_path="references/big.md", file_content=body)
    assert sent["path"].endswith(".diff.txt") and f"+end{''.join(_MARKS)}\n" in sent["media"].decode()


def test_hidden_characters_are_marked_in_the_caption():
    from tools import skill_lock_telegram as slt
    caption = slt._caption("ang", ["x\u200b"], "rewrite 'x' — a\u202eb", "deadbeef", "0" * 12)
    assert "x⟨U+200B⟩" in caption and "a⟨U+202E⟩b" in caption and not set(_HIDDEN) & set(caption)


def test_hidden_characters_are_marked_in_the_inline_prompt_and_the_diff_command(home, monkeypatch):
    prompt = _Prompt("timeout")
    with _cli(monkeypatch, prompt), _telegram({"error": "Telegram send failed: Forbidden"}):
        res = json.loads(skill_manage(name="locked-skill", **_HIDING))
    shown = handle_pending_subcommand(wa.SKILLS, ["diff", res["pending_id"]])
    for text in (*prompt.calls, shown):
        assert f"+Step 1: Do {''.join(_MARKS)}the thing" in text and not set(_HIDDEN) & set(text)
    assert len(prompt.calls) == 1


def test_hidden_characters_are_marked_in_a_rewrites_description_wherever_it_is_listed(home, monkeypatch):
    hidden = _HIDDEN.replace("\x07", "")  # YAML refuses a control character
    marks = "".join(f"⟨U+{ord(ch):04X}⟩" for ch in hidden)
    prompt = _Prompt("timeout")
    rewrite = SKILL.replace("A locked skill.", f"A{hidden}locked skill.")
    with _cli(monkeypatch, prompt), _telegram({"error": "Telegram send failed: Forbidden"}):
        skill_manage(name="locked-skill", action="edit", content=rewrite)
    (asked,) = prompt.calls
    for text in (asked.splitlines()[0], handle_pending_subcommand(wa.SKILLS, ["pending"])):
        assert f"A{marks}locked skill." in text and not set(hidden) & set(text)


@pytest.mark.parametrize("bom, eol, said", [
    ("", "\r\n", "8 carriage returns (Windows line endings)"),
    ("\ufeff", "\n", "a byte-order mark (U+FEFF)"),
    ("\ufeff", "\r\n", "8 carriage returns (Windows line endings) and a byte-order mark (U+FEFF)"),
], ids=["crlf", "bom", "both"])
@pytest.mark.parametrize("call", [dict(action="edit", content=SKILL), PATCH], ids=["rewrite", "patch"])
def test_an_edit_that_drops_line_endings_or_a_bom_says_so(home, monkeypatch, bom, eol, said, call):
    exact = bom + SKILL.replace("\n", eol)
    (home / "locked-skill" / "SKILL.md").write_bytes(exact.encode())
    prompt = _Prompt("timeout")
    with _cli(monkeypatch, prompt), _telegram({"error": "Telegram send failed: Forbidden"}):
        res = json.loads(skill_manage(name="locked-skill", **call))
    shown = handle_pending_subcommand(wa.SKILLS, ["diff", res["pending_id"]])
    for text in (*prompt.calls, shown):
        assert f"This also removes {said} from SKILL.md" in text and "no textual change" not in text
    assert len(prompt.calls) == 1
    # Writing the file exactly as it is changes nothing, and says nothing.
    same = {"payload": {"action": "edit", "name": "locked-skill", "content": exact}}
    assert wa.skill_pending_diff(same) == "(no textual change)"


def test_a_marked_edit_applies_its_original_characters(home, monkeypatch):
    res, _sent = _requested(monkeypatch, **_HIDING)
    rec = wa.get_pending(wa.SKILLS, res["pending_id"])
    assert "Approved 1" in handle_pending_subcommand(wa.SKILLS, ["approve", rec["id"], record_hash(rec)])
    assert f"Do {_HIDDEN}the thing" in _text(home)


def test_the_footer_counts_the_rows_the_page_draws(home, monkeypatch):
    pages = _Pages()
    monkeypatch.setattr(diff_html, "render", pages)
    _requested(monkeypatch, **PATCH)
    (call,) = pages.calls
    removed, added = diff_html.changed_lines(call["changes"])
    assert call["footer"] == f"{len(added)} added · {len(removed)} removed" == "1 added · 1 removed"
