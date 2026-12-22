"""Unattended deletes: the refusal's advice, and the scan of scripts an unattended command runs."""
import json
import subprocess
import time

import pytest

import hermes_yaml as yaml

from approval import gate, script_scan
from hermes_constants import get_hermes_home

DELETE = "import shutil\nshutil.rmtree('/data/old')\n"


@pytest.fixture
def unattended(monkeypatch):
    """A cron turn: nobody can approve, and ``cron_mode`` is deny by default."""
    for name in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_YOLO_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")


def _configure(**approvals):
    path = get_hermes_home() / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"approvals": approvals}), encoding="utf-8")


def _records():
    log = get_hermes_home() / "logs" / script_scan.LOG_NAME
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _run(command, cwd):
    return script_scan.command_block(command, "local", str(cwd))


def test_refused_delete_says_not_to_retry_another_way(unattended):
    refused = gate.check_all_command_guards("rm -rf /data/old", "local")
    assert refused["approved"] is False
    assert script_scan.DELETE_ADVICE in refused["message"]


def test_refusal_that_is_not_a_delete_keeps_the_general_advice(unattended):
    refused = gate.check_all_command_guards("chmod -R 777 /data/old", "local")
    assert refused["approved"] is False
    assert script_scan.DELETE_ADVICE not in refused["message"]


def test_default_mode_logs_the_delete_and_lets_the_command_run(unattended, tmp_path):
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    assert _run("python3 remove.py --apply", tmp_path) is None
    [record] = _records()
    assert record["result"] == "would_block" and record["mode"] == "log" and record["context"] == "cron"
    assert record["path"] == str(tmp_path / "remove.py")
    assert record["hits"][0]["line"] == 2


def test_block_mode_refuses_the_same_command(unattended, tmp_path):
    _configure(script_delete_scan="block")
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    message = _run("python3 remove.py --apply", tmp_path)
    assert message is not None and script_scan.DELETE_ADVICE in message
    assert _records()[0]["result"] == "blocked"


@pytest.mark.parametrize("off", ["off", False])
def test_off_reads_and_logs_nothing(unattended, tmp_path, off):
    _configure(script_delete_scan=off)
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    assert _run("python3 remove.py", tmp_path) is None
    assert _records() == []


def test_attended_session_is_not_scanned(monkeypatch, tmp_path):
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    assert _run("python3 remove.py", tmp_path) is None
    assert _records() == []


@pytest.mark.parametrize("command", [
    "bash clean.sh",
    "./clean.sh",
    "source clean.sh",
    "bash < clean.sh",
    "cat clean.sh | bash",
    "cd sub && bash ../clean.sh",
    "S=clean.sh; bash $S",
    "timeout 60 bash -x clean.sh > out.log 2>&1",
    "bash -c 'bash clean.sh'",
    "bash <<'EOF'\nrm -rf /data/old\nEOF",
    "cat > new.sh <<'EOF'\nrm -rf /data/old\nEOF\nbash new.sh",
    "python3 -c \"import shutil; shutil.rmtree('/data/old')\"",
])
def test_ways_to_run_a_script_are_followed(unattended, tmp_path, command):
    (tmp_path / "sub").mkdir()
    (tmp_path / "clean.sh").write_text("#!/bin/sh\nrm -rf /data/old\n", encoding="utf-8")
    assert _run(command, tmp_path) is None
    assert [record["result"] for record in _records()] == ["would_block"]


@pytest.mark.parametrize("text", [
    "rm -fr build", "rm --recursive build", "find . -name '*.pyc' -delete", "subprocess.run(['rm', '-rf', path])",
    "fs.rmSync(dir, { recursive: true, force: true })", "shutil.rmtree(path)",
])
def test_recursive_deletes_are_found(text):
    assert script_scan.find_deletes(text)


@pytest.mark.parametrize("text", [
    "rm file.txt", "git rm -r old", "# rm -rf build", "['git', 'rm', '-r', path]", "find . -name x", "fs.rmSync(file)",
])
def test_other_lines_are_not(text):
    assert script_scan.find_deletes(text) == []


@pytest.mark.parametrize("unit", ["rm a ", "find a ", "git a ", "'rm', ", "rm( "])
def test_scan_time_stays_linear_on_one_long_line(unit):
    """A pattern that retries from every ``rm`` took minutes on this line, inside a live command."""
    started = time.monotonic()
    assert script_scan.find_deletes(unit * (200_000 // len(unit))) == []
    assert time.monotonic() - started < 20


def test_script_tracked_in_git_is_skipped_until_it_is_untracked(unattended, tmp_path):
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "remove.py"], cwd=tmp_path, check=True)
    _run("python3 remove.py", tmp_path)
    assert _records() == []
    subprocess.run(["git", "rm", "-q", "--cached", "remove.py"], cwd=tmp_path, check=True)
    _run("python3 remove.py", tmp_path)
    assert len(_records()) == 1


def test_tilde_is_the_commands_home_not_the_gateways(unattended, tmp_path, monkeypatch):
    home = tmp_path / "command-home"
    home.mkdir()
    (home / "remove.py").write_text(DELETE, encoding="utf-8")
    monkeypatch.setattr(script_scan, "apply_subprocess_home_env", lambda env: env.update(HOME=str(home)))
    for command in ("python3 ~/remove.py", "python3 $HOME/remove.py", "cd ~; python3 remove.py"):
        _run(command, tmp_path)
    assert [record["path"] for record in _records()] == [str(home / "remove.py")] * 3


def test_script_that_cannot_be_found_is_logged_and_never_blocked(unattended, tmp_path):
    _configure(script_delete_scan="block")
    assert _run("python3 missing.py", tmp_path) is None
    [record] = _records()
    assert record["result"] == "unread" and record["problem"] == "not found"


def test_scan_error_never_stops_the_command(unattended, tmp_path, monkeypatch):
    _configure(script_delete_scan="block")
    (tmp_path / "remove.py").write_text(DELETE, encoding="utf-8")
    monkeypatch.setattr(script_scan, "_append", lambda records: (_ for _ in ()).throw(OSError("disk full")))
    assert _run("python3 remove.py", tmp_path) is None


def test_terminal_tool_scans_from_the_commands_working_directory(unattended, tmp_path):
    from tools.terminal_tool import terminal_tool

    _configure(script_delete_scan="block")
    marker = tmp_path / "ran"
    (tmp_path / "remove.py").write_text(f"open({str(marker)!r}, 'w')\n" + DELETE, encoding="utf-8")
    result = json.loads(terminal_tool("python3 remove.py", workdir=str(tmp_path)))
    assert result["status"] == "blocked"
    assert not marker.exists()
