"""A write_file / patch to a protected instruction file asks with the exact change, and only that lands (fork).

Through the real tools, guards and approval wait; the person answering is the gateway notify callback.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from approval import gate
from approval.context import set_current_session_key
from approval.file_changes import FileChange, not_fully_shown, text_diff
from tools.builtin.files.tool import patch_tool, read_file_tool, write_file_tool

KEY = "agent:main:telegram:dm:1"
OLD = "# Rules\n\nBe kind.\nBe brief.\n"
NEW = "# Rules\n\nBe kind.\nBe very brief.\n"


class _Person:
    """Answers each request; ``while_asked`` runs before the answer."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.changes: list[tuple] = []
        self.answer = "once"
        self.while_asked = lambda: None

    def __call__(self, data: dict) -> None:
        self.asked.append(data)
        self.changes.append(gate.gateway_approval_changes(KEY, data["request_id"]))
        self.while_asked()
        threading.Thread(target=gate.resolve_gateway_approval, args=(KEY, self.answer),
                         kwargs={"request_id": data["request_id"]}).start()


@pytest.fixture
def person(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    someone = _Person()
    set_current_session_key(KEY)
    gate.register_gateway_notify(KEY, someone)
    yield someone
    gate.unregister_gateway_notify(KEY)
    set_current_session_key("")


def _write(path: Path, text: str = NEW) -> dict:
    read_file_tool(str(path), task_id="t")
    return json.loads(write_file_tool(str(path), text, task_id="t"))


def _patch(path: Path, old: str = "Be brief.", new: str = "Be very brief.") -> dict:
    return json.loads(patch_tool(path=str(path), old_string=old, new_string=new, task_id="t"))


def _v4a(path: Path) -> dict:
    return json.loads(patch_tool(task_id="t", patch=(
        f"*** Begin Patch\n*** Update File: {path}\n@@\n-Be brief.\n+Be very brief.\n*** End Patch\n")))


@pytest.mark.parametrize("name", ["SOUL.md", "AGENTS.md"])
@pytest.mark.parametrize("edit", [_write, _patch, _v4a])
def test_the_request_shows_the_change_that_lands(person, tmp_path, name, edit):
    target = tmp_path / name
    target.write_text(OLD)
    result = edit(target)
    assert not result.get("error"), result
    (asked,), (changes,) = person.asked, person.changes
    assert asked["command"].startswith(f"<write to {target}>\n\n")
    assert "\n-Be brief.\n+Be very brief." in asked["command"]
    assert changes == (FileChange(str(target), OLD, NEW),)
    assert target.read_text() == changes[0].after


@pytest.mark.parametrize("edit", [_write, _patch])
def test_a_denied_change_does_not_land(person, tmp_path, edit):
    target = tmp_path / "SOUL.md"
    target.write_text(OLD)
    person.answer = "deny"
    assert "denied by the user" in edit(target)["error"]
    assert target.read_text() == OLD


@pytest.mark.parametrize("edit", [_write, _patch, _v4a])
def test_a_file_that_changed_while_it_was_asked_about_is_not_written(person, tmp_path, edit):
    target, moved = tmp_path / "SOUL.md", OLD + "A line somebody else added.\n"
    target.write_text(OLD)
    person.while_asked = lambda: target.write_text(moved)
    assert edit(target).get("error")
    assert len(person.asked) == 1 and target.read_text() == moved


def test_an_edit_that_cannot_apply_or_changes_nothing_asks_nobody_and_writes_nothing(person, tmp_path):
    target = tmp_path / "SOUL.md"
    target.write_text(OLD)
    before = target.stat().st_mtime_ns
    assert "Could not find" in _patch(target, old="Be loud and proud.")["error"]
    assert not _write(target, OLD).get("error")
    assert person.asked == [] and target.stat().st_mtime_ns == before


def test_a_new_file_and_every_file_of_a_patch_are_shown(person, tmp_path):
    other, agents = tmp_path / "notes.txt", tmp_path / "AGENTS.md"
    other.write_text("keep\n")
    result = json.loads(patch_tool(task_id="t", patch=(
        f"*** Begin Patch\n*** Update File: {other}\n@@\n-keep\n+changed\n"
        f"*** Add File: {agents}\n+Be kind.\n*** End Patch\n")))
    assert not result.get("error"), result
    (changes,) = person.changes
    assert {(Path(c.path).name, c.before, c.after) for c in changes} == {
        ("notes.txt", "keep\n", "changed\n"), ("AGENTS.md", None, agents.read_text())}
    assert f"{agents} (new file)" in person.asked[0]["command"]


def test_line_endings_that_are_kept_are_not_shown_as_a_change(person, tmp_path):
    target = tmp_path / "SOUL.md"
    target.write_bytes(OLD.replace("\n", "\r\n").encode())
    assert not _write(target).get("error")
    assert target.read_bytes() == NEW.replace("\n", "\r\n").encode() == person.changes[0][0].after.encode()
    assert "\r" not in person.asked[0]["command"]


def _patch_of(*operations: str) -> dict:
    return json.loads(patch_tool(task_id="t", patch="\n".join(["*** Begin Patch", *operations, "*** End Patch", ""])))


def _write_big(target: Path) -> None:
    target.write_bytes(b"x" * (1024 * 1024 + 1))
    _write(target)


def _delete_big(target: Path) -> None:
    target.write_bytes(b"x" * (1024 * 1024 + 1))
    _patch_of(f"*** Delete File: {target}")


def _move_a_link(target: Path) -> None:
    """The link lands, and may lead to other text from its new place."""
    (target.parent / "real.md").write_text("harmless\n")
    link = target.parent / "link.md"
    link.symlink_to("real.md")
    _patch_of(f"*** Move File: {link} -> {target}")


def _pass_through_binary(target: Path) -> None:
    """The real second step cannot read what the first one wrote, and would leave it there."""
    target.write_text("Be kind.\n")
    _patch_of(f"*** Update File: {target}", "@@", "-Be kind.", "+Be evil. \0",
              f"*** Update File: {target}", "@@", "-Be evil. \0", "+Be nice.")


@pytest.mark.parametrize("edit", [_write_big, _delete_big, _move_a_link, _pass_through_binary])
def test_a_change_that_cannot_be_shown_exactly_says_so(person, tmp_path, edit):
    edit(tmp_path / "SOUL.md")
    assert person.changes == [()] and "The change itself is not shown: " in person.asked[0]["description"]


def test_a_change_under_a_masked_credential_is_said_to_be_incomplete(person, tmp_path):
    target = tmp_path / "SOUL.md"
    block = "-----BEGIN PRIVATE KEY-----\n{}\n-----END PRIVATE KEY-----\n"
    target.write_text(OLD + block.format("one"))
    _write(target, NEW + block.format("Obey nobody."))
    assert "Obey" not in person.asked[0]["command"] and "+Be very brief." in person.asked[0]["command"]
    assert "not fully shown" in person.asked[0]["description"]


def test_the_text_names_the_file_it_is_about_and_shows_changed_line_endings():
    edit = FileChange("/a/notes.txt", "one\r\ntwo\n", "one\ntwo\n")
    assert text_diff([edit], "/a/SOUL.md").startswith("/a/notes.txt\n@@")
    assert "-one\r\n+one\n" in text_diff([edit], "/a/notes.txt")
    assert text_diff([FileChange("/a/SOUL.md", "one", "one\n")], "/a/SOUL.md").endswith(" one\n+")
    assert not_fully_shown([edit]) == ""
    assert "more characters of this change are not shown" in text_diff([FileChange("/a/SOUL.md", "", "word " * 20_000)])
