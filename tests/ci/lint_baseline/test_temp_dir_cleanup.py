"""lint_baseline's temp dirs (a full base checkout each) are removed even when a run is killed."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.ci import lint_baseline
from tests.ci.lint_baseline.helpers import REPO, _git, _init_repo, _make_failing_tool, _make_fake_tools

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals and flock")


@pytest.fixture
def temp_root(tmp_path, monkeypatch):
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setenv("TMPDIR", str(root))
    monkeypatch.setattr(lint_baseline.tempfile, "tempdir", None)
    return root


def _leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir() if p.name.startswith(("hermes-lint-base-", "hermes-ty-env-")))


def test_owned_tempdir_is_removed_on_success_and_on_error(temp_root):
    with lint_baseline._owned_tempdir(lint_baseline._BASE_PREFIX) as tmp:
        assert (tmp / lint_baseline._OWNER_LOCK).exists()
        (tmp / "data").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError), lint_baseline._owned_tempdir(lint_baseline._TY_ENV_PREFIX):
        raise RuntimeError("scan failed")
    assert _leftovers(temp_root) == []


def test_sweep_removes_orphans_and_keeps_live_unlocked_and_foreign_entries(temp_root, tmp_path):
    repo, base_sha = _init_repo(tmp_path)
    # An orphan: a killed run's base worktree, still registered in the repo, lock not held.
    orphan = temp_root / "hermes-lint-base-orphan"
    orphan.mkdir()
    (orphan / lint_baseline._OWNER_LOCK).touch()
    _git(repo, "worktree", "add", "--detach", str(orphan / "base"), base_sha)
    ty_orphan = temp_root / "hermes-ty-env-orphan"
    (ty_orphan / "empty-venv").mkdir(parents=True)
    (ty_orphan / lint_baseline._OWNER_LOCK).touch()
    # Not ours to remove: no lock yet (being created, or an older version's), a symlink, another prefix.
    unlocked = temp_root / "hermes-lint-base-nolock"
    unlocked.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / lint_baseline._OWNER_LOCK).touch()
    (temp_root / "hermes-lint-base-link").symlink_to(target)
    (temp_root / "hermes-other-x").mkdir()

    with lint_baseline._owned_tempdir(lint_baseline._BASE_PREFIX) as live:
        swept = lint_baseline._sweep_orphaned_tempdirs(repo)
        assert sorted(p.name for p in swept) == ["hermes-lint-base-orphan", "hermes-ty-env-orphan"]
        assert live.is_dir(), "a dir whose owner still holds its lock is kept"

    assert not orphan.exists() and not ty_orphan.exists()
    assert unlocked.is_dir() and target.is_dir() and (temp_root / "hermes-other-x").is_dir()
    assert str(orphan) not in _git(repo, "worktree", "list", "--porcelain")


def test_sigterm_mid_scan_removes_the_base_checkout(temp_root, tmp_path):
    """A timed-out scripts/check SIGTERMs the gate mid-scan; the base checkout must go with it."""
    repo, base_sha = _init_repo(tmp_path)
    (repo / "pkg/mod.py").write_text("def ok() -> int:\n    return 2\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "head")
    ruff_bin, _ = _make_fake_tools(tmp_path)
    started = tmp_path / "ty-started"
    ty_bin = _make_failing_tool(
        tmp_path, "slow-ty",
        "import pathlib, sys, time\n"
        "if '--version' in sys.argv:\n    print('ty 1.1.0'); sys.exit(0)\n"
        f"pathlib.Path({str(started)!r}).write_text('1')\n"
        "time.sleep(60)\n",
    )
    env = {**os.environ, "HERMES_BOUNDED_CHECK_SCOPE": "1", "TMPDIR": str(temp_root),
           "PYTHONPATH": str(REPO)}
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "scripts/ci/lint_baseline.py"), "--repo", str(repo),
         "--ruff-bin", ruff_bin, "--ty-bin", ty_bin, "diff", "--base-sha", base_sha,
         "--out-dir", str(tmp_path / "out")],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 60
        while not started.exists():
            assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
            assert time.monotonic() < deadline, "ty never started"
            time.sleep(0.1)
        assert any(n.startswith("hermes-lint-base-") for n in _leftovers(temp_root))
        # As scripts/check's timeout and the bounded scope stop it: SIGTERM to the whole group.
        os.killpg(proc.pid, signal.SIGTERM)  # windows-footgun: ok — module skipped on Windows
        assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # windows-footgun: ok — module skipped on Windows
        except ProcessLookupError:
            pass
        proc.wait()
    assert _leftovers(temp_root) == []
    assert "hermes-lint-base-" not in _git(repo, "worktree", "list", "--porcelain")
