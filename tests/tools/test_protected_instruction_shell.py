"""A shell write to a protected agent-instruction file asks exactly as write_file does (terminal tool, real shell)."""
import json

import pytest

from approval import gate
from approval.context import reset_current_session_key, set_current_session_key
from tools.terminal_tool import set_approval_callback, terminal_tool


@pytest.fixture(autouse=True)
def _local_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    for name in ("HERMES_SINGLE_QUERY_SESSION", "HERMES_CRON_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    set_approval_callback(None)
    yield
    set_approval_callback(None)


def _run(command, tmp_path, **kwargs):
    return json.loads(terminal_tool(command, workdir=str(tmp_path), task_id="tshell", **kwargs))


def _answer(choice):
    asked = []
    set_approval_callback(lambda command, description, **kw: asked.append((command, description)) or choice)
    return asked


def test_deny_leaves_the_file_unwritten_and_approval_covers_one_command(tmp_path):
    target = tmp_path / "agents.md"
    asked = _answer("deny")
    refused = _run("printf hi > agents.md", tmp_path)
    assert refused["status"] == "blocked" and "denied by the user" in refused["error"]
    assert not target.exists()
    [(command, description)] = asked
    assert command == "printf hi > agents.md" and str(target) in description

    asked = _answer("always")
    assert _run("printf hi > agents.md", tmp_path)["exit_code"] == 0
    assert target.read_text(encoding="utf-8") == "hi"
    _run("printf again > agents.md", tmp_path)
    assert len(asked) == 2  # "always" is not remembered


@pytest.mark.parametrize("env", [{}, {"HERMES_YOLO_MODE": "1"}, {"HERMES_SINGLE_QUERY_SESSION": "1"}],
                         ids=["no channel", "yolo", "single query"])
def test_refused_when_nobody_can_answer(tmp_path, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    refused = _run("printf hi > SOUL.md", tmp_path, force=True)
    assert "no interactive user or gateway is present" in refused["error"]
    assert not (tmp_path / "SOUL.md").exists()


def test_a_background_command_is_asked_first(tmp_path):
    _answer("deny")
    for kwargs in ({"background": True}, {}):
        assert _run("printf hi > agents.md &", tmp_path, **kwargs)["status"] == "blocked"
    assert not (tmp_path / "agents.md").exists()


def test_the_file_set_is_the_editors(tmp_path):
    """An alias of a protected file and a project .hermes file ask; other files, config included, do not."""
    asked = _answer("deny")
    (tmp_path / ".hermes").mkdir()
    (tmp_path / "CLAUDE.md").write_text("rules", encoding="utf-8")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "CLAUDE.md")
    assert _run("echo x > alias.txt", tmp_path)["status"] == "blocked"
    assert _run("echo x > .hermes/settings.json", tmp_path)["status"] == "blocked"
    assert len(asked) == 2
    assert _run("echo x > settings.json && cat CLAUDE.md", tmp_path)["output"].strip() == "rules"
    assert len(asked) == 2


def test_the_setting_that_turns_the_gate_off_covers_the_shell(tmp_path, monkeypatch):
    from tools.builtin.files import guards
    monkeypatch.setattr(guards, "_protected_instruction_config", lambda: (False, []))
    assert _run("printf hi > agents.md", tmp_path)["exit_code"] == 0


@pytest.mark.parametrize(("choice", "written"), [("deny", False), ("once", True)])
def test_a_chat_session_is_asked_and_its_answer_decides(tmp_path, choice, written):
    session, requests = "agent:main:discord:voice:1", []

    def notify(data):
        requests.append(data)
        gate.resolve_gateway_approval(session, choice)

    token = set_current_session_key(session)
    gate.register_gateway_notify(session, notify)
    try:
        _run("printf hi > agents.md", tmp_path)
    finally:
        gate.unregister_gateway_notify(session)
        reset_current_session_key(token)
    [request] = requests
    assert request["command"] == "printf hi > agents.md" and not request["allow_session"]
    assert (tmp_path / "agents.md").exists() is written


def test_the_same_command_in_another_directory_is_another_request(tmp_path, monkeypatch):
    """Identical waiting requests share an answer, so the file must be part of what makes them identical."""
    from tools.builtin.files import guards
    identities = []
    monkeypatch.setattr(gate, "_gateway_notify_cb", lambda session_key: lambda data: None)
    monkeypatch.setattr("approval.gateway_wait._await_gateway_decision",
                        lambda *a, identity, **kw: identities.append(identity) or {"resolved": True, "choice": "deny"})
    for name in ("a", "b"):
        guards.check_protected_instruction_command("echo x > agents.md", {str(tmp_path / name / "agents.md"): "agents.md"})
    assert len(set(identities)) == 2
