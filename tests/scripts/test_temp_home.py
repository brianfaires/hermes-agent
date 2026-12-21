"""scripts/temp-home: a throwaway HERMES_HOME on a shared tool store, removed however the run ends."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "temp-home"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash script")

# Writes where the command ran and what it saw, then runs the rest of argv as a shell snippet.
_PROBE = 'printf "%s\\n%s\\n" "$HERMES_HOME" "$HERMES_RUNTIME_DIR" > "$REPORT"; mkdir "$HERMES_HOME/x"; '


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "HERMES_RUNTIME_DIR", "HERMES_KANBAN_TASK")}
    temp_root = tmp_path / "tmp"
    temp_root.mkdir(exist_ok=True)
    env.update(TMPDIR=str(temp_root), HOME=str(tmp_path / "home"), XDG_CACHE_HOME="",
               REPORT=str(tmp_path / "report"), **extra)
    return env


def _run(tmp_path: Path, snippet: str, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args, "bash", "-c", _PROBE + snippet],
                          env=_env(tmp_path, **extra), capture_output=True, text=True, timeout=60,
                          check=False)


def _report(tmp_path: Path) -> tuple[Path, str]:
    home, store = (tmp_path / "report").read_text(encoding="utf-8").splitlines()
    return Path(home), store


def test_normal_run_shares_the_dev_store_and_removes_the_home(tmp_path):
    result = _run(tmp_path, "exit 0", HERMES_KANBAN_TASK="t_abc")
    assert result.returncode == 0, result.stderr
    home, store = _report(tmp_path)
    assert home.parent == tmp_path / "tmp" and home.name.startswith("t_abc-home-")
    assert store == str(tmp_path / "home/.cache/hermes-dev/tools")
    assert not home.exists()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_failing_run_keeps_the_exit_status_and_removes_the_home_and_read_only_dirs(tmp_path):
    result = _run(tmp_path, 'touch "$HERMES_HOME/x/f"; chmod a-w "$HERMES_HOME/x"; exit 3',
                  HERMES_RUNTIME_DIR=str(tmp_path / "store"))
    assert result.returncode == 3
    home, store = _report(tmp_path)
    assert store == str(tmp_path / "store"), "an explicit HERMES_RUNTIME_DIR is kept"
    assert not home.exists()


def test_signal_stops_the_command_and_removes_the_home(tmp_path):
    started = tmp_path / "started"
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "--label", "sig", "bash", "-c",
         _PROBE + f'echo $$ > "{started}"; sleep 60'],
        env=_env(tmp_path), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    deadline = time.monotonic() + 30
    while not started.exists() or not started.read_text(encoding="utf-8").strip():
        assert proc.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    child = int(started.read_text(encoding="utf-8"))
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    home, _ = _report(tmp_path)
    assert not home.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_keep_leaves_the_home(tmp_path):
    result = _run(tmp_path, "exit 0", "--keep")
    home, _ = _report(tmp_path)
    assert result.returncode == 0 and home.is_dir()
    assert f"kept {home}" in result.stderr


@pytest.mark.parametrize("args", [[], ["--label", "a/b", "true"], ["--bogus", "true"], ["--label"]])
def test_usage_errors_exit_2_without_creating_a_home(tmp_path, args):
    result = subprocess.run(["bash", str(SCRIPT), *args], env=_env(tmp_path), capture_output=True,
                            text=True, timeout=30, check=False)
    assert result.returncode == 2, result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []
