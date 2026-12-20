"""Local check runs stay bounded: checker children die with their runner, and the fan-out is capped.

Behaviour contracts for ``scripts/code_health/bounded.py`` (process-group ownership, the
re-exec into the host's ``run-bounded-check`` scope) and for ``scripts/check``'s scheduling
(at most ``_PARALLEL`` checkers at once, the ty gate alone after the rest). The ty orphans these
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
    # Stands in for run-bounded-check: options, then the command as a background job, which
    # gets /dev/null for stdin as the real wrapper's does.
    wrapper = tmp_path / "run-bounded-check"
    wrapper.write_text(
        '#!/usr/bin/env bash\necho "caps $1 $2" >&2\nshift 3\n"$@" </dev/null &\nwait $!\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    driver = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from scripts.code_health import bounded; "
        "bounded.reexec_bounded([sys.executable, '-c', 'import sys; print(sys.stdin.read().upper())'],"
        " timeout_s=77, wrapper=sys.argv[2]); print('not re-executed')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", driver, str(REPO), str(wrapper)],
        input="refs on stdin", capture_output=True, text=True, timeout=60, check=False,
    )
    assert (proc.returncode, proc.stdout.strip(), proc.stderr.strip()) == (0, "REFS ON STDIN", "caps --timeout 77")


def test_inside_the_scope_nothing_re_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_BOUNDED_CHECK_SCOPE", "hermes-bounded-check-1-2.scope")
    assert bounded.wrapper_for_this_run() is None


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
    assert spans["ty"][0] >= max(end for _, end in others), "ty overlapped another checker"
