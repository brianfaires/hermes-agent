"""Keep local check and test runs bounded: a capped host scope, and children that die with us.

Two jobs:

* ``wrapper_for_this_run`` / ``reexec_bounded``: when the host provides ``run-bounded-check``
  (a capped systemd user scope with one host-wide lock and whole-scope teardown), an entry point
  re-executes itself inside it. A run already inside such a scope (a nested ``scripts/check``, a
  test under ``scripts/run_tests.sh``) runs directly; so does every host without the wrapper (CI)
  or without a user systemd manager to run it (an agent's sandbox).
  ``scripts/bounded-run`` is the shell twin, for shell entry points and ``just`` recipes.
* ``run_owned``: run a child in its own process group and kill the whole group on timeout, error
  or a signal to this process, so grandchildren (``lint_baseline`` -> ``ty``) cannot outlive it.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

if sys.platform != "win32":
    import fcntl
    import pwd

WRAPPER = "run-bounded-check"
# The wrapper's scope units are named hermes-bounded-check-<pid>-<time>.scope, and it exports
# HERMES_BOUNDED_CHECK_SCOPE to the command. cgroup membership survives env scrubbing (the
# test runner's ``env -i`` children), so it is the authoritative "already inside" signal.
_SCOPE_MARK = "/hermes-bounded-check-"
_STOP_GRACE_S = 5.0
# The wrapper holds its lock on fd 9 and closes it for the command: hand stdin over above that.
_HANDOVER_MIN_FD = 10

_live_groups: set[int] = set()
_live_lock = threading.RLock()  # re-entrant: the signal handler runs on the main thread
# Set by the signal handler: queued checks that have not started yet must not start.
_stopping = threading.Event()


def inside_bounded_scope() -> bool:
    if os.environ.get("HERMES_BOUNDED_CHECK_SCOPE"):
        return True
    try:
        return _SCOPE_MARK in Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return False


def _find_wrapper() -> str | None:
    found = shutil.which(WRAPPER)
    if found or sys.platform == "win32":
        return found
    # Agent shells run with a faked HOME and PATH; the OS account's ~/.local/bin still holds it.
    try:
        account_home = pwd.getpwuid(os.getuid()).pw_dir  # windows-footgun: ok — returned above on win32
    except KeyError:
        return None
    candidate = Path(account_home) / ".local" / "bin" / WRAPPER
    return str(candidate) if os.access(candidate, os.X_OK) else None


def _user_manager_reachable() -> bool:
    """What the wrapper needs before it can create a scope: ``systemd-run`` and a user manager
    that answers. A sandboxed agent shell (Codex's workspace-write sandbox denies AF_UNIX
    connects) has the wrapper on disk but no manager, and the wrapper then refuses with 70."""
    if not (shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    env = dict(os.environ)
    # `or`, not setdefault: an empty value means unset, as in the wrapper's ${VAR:-default}.
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"  # windows-footgun: ok — POSIX only
    env["XDG_RUNTIME_DIR"] = runtime
    env["DBUS_SESSION_BUS_ADDRESS"] = env.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus"
    try:
        probe = subprocess.run(
            ["systemctl", "--user", "show-environment"], env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def wrapper_for_this_run() -> str | None:
    """The wrapper to re-execute under, or None when this run must go on directly."""
    if sys.platform == "win32" or inside_bounded_scope():
        return None
    wrapper = _find_wrapper()
    if wrapper and not _user_manager_reachable():
        print(f"{WRAPPER}: no user systemd manager reachable here (an agent sandbox?); "
              "running unbounded", file=sys.stderr)
        return None
    return wrapper


def reexec_bounded(argv: Sequence[str], *, timeout_s: int, wrapper: str | None = None) -> None:
    """Replace this process with ``argv`` run inside the host's bounded scope; return if none.

    The wrapper starts the command as a background job, which gets /dev/null for stdin, so the
    caller's stdin is handed over on a spare descriptor and restored inside the scope.
    """
    wrapper = wrapper or wrapper_for_this_run()
    if wrapper is None:
        return
    command = list(argv)
    try:
        stdin_fd = fcntl.fcntl(0, fcntl.F_DUPFD, _HANDOVER_MIN_FD)  # windows-footgun: ok — POSIX only
    except OSError:  # stdin closed: nothing to hand over
        stdin_fd = None
    if stdin_fd is not None:
        os.set_inheritable(stdin_fd, True)
        command = ["bash", "-c", f'exec "$@" <&{stdin_fd} {stdin_fd}<&-', "bash", *command]
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(wrapper, [wrapper, "--timeout", str(timeout_s), "--", *command])


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)  # windows-footgun: ok — only reached on POSIX (run_owned)
    except (ProcessLookupError, PermissionError):
        pass


def _stop_group(proc: subprocess.Popen[str]) -> None:
    if os.name != "posix":
        proc.kill()
        return
    _signal_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=_STOP_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    _signal_group(proc.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only (returned above)


def run_owned(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run(capture_output=True, text=True)`` whose whole process group dies with it.

    The child leads a new process group; on timeout, on any exception (KeyboardInterrupt
    included) and after a normal exit, everything still in that group is killed. Raises
    ``subprocess.TimeoutExpired`` like ``subprocess.run``.
    """
    proc = subprocess.Popen(
        list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        start_new_session=os.name == "posix",
    )
    with _live_lock:
        _live_groups.add(proc.pid)
        stopping = _stopping.is_set()
    try:
        if stopping:  # a signal arrived while this child was starting: it must not run on
            _stop_group(proc)
            proc.wait(timeout=_STOP_GRACE_S)  # SIGKILLed: returns at once
            raise RuntimeError("stopped by a signal before the check could run")
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            _stop_group(proc)
            proc.wait(timeout=_STOP_GRACE_S)  # SIGKILLed: returns at once
            raise
        # The leader is gone; anything it left behind in its group goes with it.
        if os.name == "posix":
            _signal_group(proc.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX only
    finally:
        with _live_lock:
            _live_groups.discard(proc.pid)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def kill_owned_groups_on_signals() -> None:
    """On SIGTERM/SIGHUP/SIGINT, kill every live ``run_owned`` group, then exit 128+signal.

    Call from the main thread before starting children. Worker threads blocked in
    ``run_owned`` then see their child die and return, so the process exits promptly.
    """
    if os.name != "posix":
        return
    owner = os.getpid()

    def _handler(signum: int, _frame: object) -> None:
        if os.getpid() != owner:  # a forked guard worker inherited this handler
            # Not SystemExit: raised inside a finalizer it is discarded, and the pool then
            # waits forever for a worker that survived its terminate().
            os._exit(128 + signum)
        with _live_lock:
            _stopping.set()
            groups = list(_live_groups)
        for pgid in groups:
            _signal_group(pgid, signal.SIGKILL)  # windows-footgun: ok — POSIX only (returned above)
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):  # windows-footgun: ok — POSIX only
        signal.signal(sig, _handler)
