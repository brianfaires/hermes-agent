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
    home, store = (tmp_path / "report").read_text(encoding="utf-8-sig").splitlines()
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
    while not started.exists() or not started.read_text(encoding="utf-8-sig").strip():
        assert proc.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    child = int(started.read_text(encoding="utf-8-sig"))
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    home, _ = _report(tmp_path)
    assert not home.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)  # windows-footgun: ok — module skipped on Windows


def test_ctrl_c_interrupts_the_command_and_removes_the_home(tmp_path):
    """The terminal sends SIGINT to the whole foreground group; COMMAND must not be immune to it."""
    started = tmp_path / "started"
    # Start from a shell where SIGINT is not ignored, as in a terminal: the bounded test runner
    # starts its tree as a background job, and bash cannot un-ignore an inherited ignore.
    unignore_int = ("import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_DFL); "
                    "os.execvp('bash', ['bash', *sys.argv[1:]])")
    proc = subprocess.Popen(
        [sys.executable, "-c", unignore_int, str(SCRIPT), sys.executable, "-c",
         "import os, pathlib, sys, time\n"
         f"pathlib.Path({str(tmp_path / 'report')!r}).write_text(os.environ['HERMES_HOME'] + '\\n-\\n')\n"
         f"pathlib.Path({str(started)!r}).write_text('1')\n"
         "try:\n    time.sleep(60)\nexcept KeyboardInterrupt:\n    sys.exit(42)\n"],
        env=_env(tmp_path), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while not started.exists():
        assert proc.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGINT)  # windows-footgun: ok — module skipped on Windows
    assert proc.wait(timeout=30) == 42, "COMMAND got KeyboardInterrupt once and its status is kept"
    home, _ = _report(tmp_path)
    assert not home.exists()


def test_live_tool_store_is_refused(tmp_path):
    live = tmp_path / "home/.hermes/tools"
    live.mkdir(parents=True)
    result = _run(tmp_path, "exit 0", HERMES_RUNTIME_DIR=str(live))
    assert result.returncode == 2 and "live tool store" in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_temp_dir_inside_the_live_home_still_gets_its_own_installs_dir(tmp_path):
    """An agent's scratch dir is under ~/.hermes, and every home there resolves to the live installs/."""
    scratch = tmp_path / "home/.hermes/profiles/w/cache/scratch"
    scratch.mkdir(parents=True)
    code = "import pm.environments as e; print(e.installs_root())"
    result = subprocess.run(["bash", str(SCRIPT), "bash", "-c", 'echo "$HERMES_HOME"; exec "$0" -c "$1"',
                             sys.executable, code], cwd=REPO, env={**_env(tmp_path), "TMPDIR": str(scratch)},
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    home, installs = map(Path, result.stdout.splitlines())
    assert installs == home / "installs"
    assert not home.exists() and list(scratch.iterdir()) == []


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
