"""Local check runs stay bounded: checker children die with their runner, and the fan-out is capped.

Behaviour contracts for ``scripts/code_health/bounded.py`` (process-group ownership, the
re-exec into the host's ``run-bounded-check`` scope) and for ``scripts/check``'s scheduling
(at most ``_PARALLEL`` checkers at once, the ty gate alone before the rest). The ty orphans these
guard against were ``lint_baseline`` grandchildren left running at 2.7 GB each after their
parent died.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.code_health import bounded
from tests.waiting import kill_if_alive, pid_gone, wait_until

REPO = Path(__file__).resolve().parents[2]


def _assert_gone(pid_file: Path, what: str) -> None:
    pid = int(pid_file.read_text())
    try:
        wait_until(lambda: pid_gone(pid), what=what)
    finally:
        kill_if_alive(pid)


_SPAWN_GRANDCHILD = (
    "import subprocess, sys; "
    "p = subprocess.Popen(['sleep', '300'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
    "open(sys.argv[1], 'w').write(str(p.pid)); "
    "{tail}"
)


@pytest.mark.platforms("linux")
def test_timeout_kills_the_grandchildren_too(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    code = _SPAWN_GRANDCHILD.format(tail="import time; time.sleep(300)")
    with pytest.raises(subprocess.TimeoutExpired):
        bounded.run_owned([sys.executable, "-c", code, str(pid_file)], timeout=3)
    _assert_gone(pid_file, "the timed-out check's grandchild to die")


@pytest.mark.platforms("linux")
def test_a_normal_exit_takes_what_the_child_left_behind(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    code = _SPAWN_GRANDCHILD.format(tail="print('done')")
    result = bounded.run_owned([sys.executable, "-c", code, str(pid_file)], timeout=60)
    assert (result.returncode, result.stdout.strip()) == (0, "done")
    _assert_gone(pid_file, "the finished check's leftover to die")


@pytest.mark.platforms("linux")
def test_reexec_runs_the_command_under_the_wrapper_with_stdin(tmp_path: Path) -> None:
    # Stands in for run-bounded-check: it holds its lock on fd 9, closes that for the command,
    # and starts the command as a background job (stdin /dev/null), as the real wrapper does.
    wrapper = tmp_path / "run-bounded-check"
    wrapper.write_text(
        '#!/usr/bin/env bash\nexec 9>>"$0.lock"\necho "caps $1 $2" >&2\nshift 3\n'
        '"$@" </dev/null 9>&- &\nwait $!\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    # Descriptors 3-8 in use, so a naive dup of stdin would land on the wrapper's fd 9.
    driver = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); "
        "from scripts.code_health import bounded\n"
        "while os.open(os.devnull, os.O_RDONLY) < 8: pass\n"
        "bounded.reexec_bounded([sys.executable, '-c', 'import sys; print(sys.stdin.read().upper())'],"
        " timeout_s=77, wrapper=sys.argv[2]); print('not re-executed')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", driver, str(REPO), str(wrapper)],
        input="refs on stdin", capture_output=True, text=True, timeout=60, check=False,
    )
    assert (proc.returncode, proc.stdout.strip(), proc.stderr.strip()) == (0, "REFS ON STDIN", "caps --timeout 77")


@pytest.mark.platforms("linux")
def test_a_stop_signal_kills_the_running_checks_groups(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    driver = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from scripts.code_health import bounded\n"
        "bounded.kill_owned_groups_on_signals()\n"
        f"bounded.run_owned([sys.executable, '-c', {_SPAWN_GRANDCHILD.format(tail='import time; time.sleep(300)')!r},"
        " sys.argv[2]], timeout=300)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", driver, str(REPO), str(pid_file)])
    try:
        wait_until(lambda: pid_file.exists() and pid_file.read_text(), what="the check's grandchild to start")
        proc.terminate()
        assert proc.wait(timeout=30) == 128 + 15
    finally:
        kill_if_alive(proc.pid)
    _assert_gone(pid_file, "the stopped check's grandchild to die")


@pytest.mark.platforms("linux")
def test_a_stop_signal_ends_a_forked_worker_even_inside_a_finalizer(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    driver = (
        "import multiprocessing, pathlib, sys, time; sys.path.insert(0, sys.argv[1])\n"
        "from scripts.code_health import bounded\n"
        "class Slow:\n"
        "    def __del__(self):\n"
        "        pathlib.Path(sys.argv[2]).touch(); time.sleep(300)\n"
        "def work():\n"
        "    Slow()\n"
        "    time.sleep(300)\n"
        "bounded.kill_owned_groups_on_signals()\n"
        "worker = multiprocessing.get_context('fork').Process(target=work)\n"
        "worker.start()\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
        "worker.terminate(); worker.join(20)\n"
        "print(worker.exitcode); worker.kill()\n"
    )
    proc = subprocess.run([sys.executable, "-c", driver, str(REPO), str(ready)],
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.stdout.strip() == str(128 + 15), proc.stderr


@pytest.mark.platforms("linux")
def test_guard_pool_workers_do_not_keep_the_callers_stop_handler() -> None:
    # A worker holding a Python SIGTERM handler can sleep through terminate(), hanging scripts/check.
    driver = (
        "import pathlib, signal, sys; sys.path.insert(0, sys.argv[1])\n"
        "from scripts.code_health import bounded, guard_runner\n"
        "def disposition(_root, _index):\n"
        "    return 0, str(signal.getsignal(signal.SIGTERM) is signal.SIG_DFL)\n"
        "guard_runner.IN_PROCESS_GUARDS.update(a=disposition, b=disposition)\n"
        "guard_runner._can_fork_parallel = lambda _count: True\n"
        "bounded.kill_owned_groups_on_signals()\n"
        "results = guard_runner.run_guards(['a', 'b'], pathlib.Path(sys.argv[1]))\n"
        "print(results['a'][1], results['b'][1], signal.getsignal(signal.SIGTERM) is signal.SIG_DFL)\n"
    )
    proc = subprocess.run([sys.executable, "-c", driver, str(REPO)],
                          capture_output=True, text=True, timeout=120, check=False)
    assert proc.stdout.split() == ["True", "True", "False"], proc.stderr


def test_inside_the_scope_nothing_re_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_BOUNDED_CHECK_SCOPE", "hermes-bounded-check-1-2.scope")
    assert bounded.wrapper_for_this_run() is None


@pytest.mark.platforms("posix")
def test_the_wrapper_is_found_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = tmp_path / "run-bounded-check"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert bounded._find_wrapper() == str(wrapper)


def _fake_host(tmp_path: Path, *, manager_answers: bool) -> Path:
    """A PATH dir holding a wrapper stand-in that refuses like the real one (70, nothing run)
    when there is no user manager, plus systemd-run and a systemctl that answers or not."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "run-bounded-check": "echo wrapper-refused >&2\nexit 70\n",
        "systemd-run": "exit 0\n",
        "systemctl": f"exit {0 if manager_answers else 1}\n",
    }.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    return bin_dir


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("manager_answers", [True, False])
def test_the_wrapper_is_used_only_where_a_user_manager_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager_answers: bool,
) -> None:
    # An agent sandbox (Codex workspace-write) sees the wrapper on disk but cannot reach systemd.
    bin_dir = _fake_host(tmp_path, manager_answers=manager_answers)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(bounded, "inside_bounded_scope", lambda: False)
    expected = str(bin_dir / "run-bounded-check") if manager_answers else None
    assert bounded.wrapper_for_this_run() == expected


@pytest.mark.platforms("linux")
def test_an_empty_runtime_dir_gets_the_wrappers_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # run-bounded-check reads ${XDG_RUNTIME_DIR:-/run/user/<uid>}: empty means unset, and the
    # probe must agree, or a normal host's checks would run unbounded.
    bin_dir = _fake_host(tmp_path, manager_answers=True)
    (bin_dir / "systemctl").write_text(
        '#!/bin/sh\n[ "$XDG_RUNTIME_DIR" = "/run/user/$(id -u)" ] && '
        '[ "$DBUS_SESSION_BUS_ADDRESS" = "unix:path=$XDG_RUNTIME_DIR/bus" ]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "")
    monkeypatch.setattr(bounded, "inside_bounded_scope", lambda: False)
    assert bounded.wrapper_for_this_run() == str(bin_dir / "run-bounded-check")


@pytest.mark.platforms("linux")
def test_the_shell_twin_runs_directly_where_no_user_manager_answers(tmp_path: Path) -> None:
    bin_dir = _fake_host(tmp_path, manager_answers=False)
    cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    if "/hermes-bounded-check-" in cgroup:
        pytest.skip("already inside a bounded scope, where bounded-run never looks for the wrapper")
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/bounded-run"), "--", "echo", "ran"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert (proc.returncode, proc.stdout.strip()) == (0, "ran"), proc.stderr
    assert "running unbounded" in proc.stderr


def _load_check():
    loader = importlib.machinery.SourceFileLoader("_scripts_check_bounded", str(REPO / "scripts/check"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    try:
        loader.exec_module(mod)
    finally:
        sys.modules.pop(loader.name, None)
    return mod


_RECORD = (
    "import sys, time; "
    "t0 = time.time(); time.sleep(0.4); "
    "open(sys.argv[1], 'w').write(f'{t0} {time.time()}')"
)


def test_check_caps_concurrent_checkers_and_runs_ty_alone(tmp_path: Path) -> None:
    check = _load_check()
    names = [f"c{i}" for i in range(9)] + ["ty"]
    jobs = {
        name: check._Job([sys.executable, "-c", _RECORD, str(tmp_path / name)], tmp_path)
        for name in names
    }
    results = check._run_jobs(jobs, tmp_path)
    assert {name: code for name, (code, _) in results.items()} == dict.fromkeys(names, 0)
    spans = {name: tuple(map(float, (tmp_path / name).read_text().split())) for name in names}
    others = [span for name, span in spans.items() if name != "ty"]
    peak = max(sum(1 for s, e in others if s <= t < e) for t, _ in others)
    assert peak <= check._PARALLEL
    assert spans["ty"][1] <= min(start for start, _ in others), "ty overlapped another checker"
