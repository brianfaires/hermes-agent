---
sidebar_position: 6
title: "Verifying a Change from a Coding Agent"
description: "The lint and focused-test path a Claude Code or Codex session runs on its own hermes-agent change, sandbox quirks included"
---

# Verifying a Change from a Coding Agent

A coding agent (Claude Code, Codex, a Hermes worker) working in a hermes-agent checkout can check
its own change in two steps: lint with `scripts/check`, then run the tests that cover the change
with `scripts/run_tests.sh`. Neither touches the live Hermes home, gateway or config. The full
suite and the other operating systems are CI's job.

## 1. Work in a worktree outside the Hermes home

```bash
git -C <hermes-agent clone> worktree add <path outside ~/.hermes> <branch or origin/main>
cd <that worktree>
```

A checkout under `~/.hermes` (for example `~/.hermes/hermes-agent/.worktrees/<name>`) fails tests
that are fine elsewhere: PM's install-layout probe reads `manifest.json` in the checkout's parent
directory, and `tests/home_io_guard.py` rejects any read inside the real Hermes home.

## 2. Build the test environment once per worktree

```bash
HERMES_HOME="${XDG_CACHE_HOME:-$HOME/.cache}/hermes-dev" \
  python3 -m pm.build_env --source . --out .venv --group dev --group test
```

Any `python3` 3.11 or newer can start PM, which fetches the pinned Python into that development
data home (never the live `~/.hermes`). The `.venv` holds pytest, the pinned ruff and ty, and an
editable install of this worktree, so it belongs to this worktree only. The first build takes about a
minute; later ones reuse the cache. After `uv.lock` changes, remove `.venv` and build again.

This step needs network access and writes outside the worktree. Run it before entering a
sandbox (Codex: in your own shell, or approve the escalation Codex asks for on this one command).

## 3. Lint

```bash
.venv/bin/python scripts/check
```

This runs every blocking lint check CI runs, against the merge base with `origin/main`. It takes
three to five minutes and peaks around 4 GB. Use `.venv/bin/python` rather than a bare `python3`:
the venv carries the pinned ruff and ty.

## 4. Focused tests

```bash
HERMES_PYTHON="$PWD/.venv/bin/python" scripts/run_tests.sh tests/<area>/test_<behaviour>.py -q
HERMES_PYTHON="$PWD/.venv/bin/python" scripts/run_tests.sh tests/<area>/test_<behaviour>.py -k <name>
```

Pick the tests that cover what you changed:

- Tests mirror the source tree: `tools/foo.py` → `tests/tools/test_foo*.py`,
  `gateway/platforms/x.py` → `tests/gateway/` (see `tests/AGENTS.md` § Placement).
- Search `tests/` for the function or class you touched.
- Always include the test you added or changed for the fix.

Run a directory only when the change spans one. Don't run the full suite locally; CI runs it on the PR.

To test hermes-extensions code, run its tests through this checkout's runner:
`HERMES_PYTHON="$PWD/.venv/bin/python" scripts/run_tests.sh <extensions worktree>/plugins/tests/<file>`.

**Throwaway homes.** Any other command that needs its own `HERMES_HOME` (a proof, a probe, a
script exercising setup or a CLI) runs under `scripts/temp-home -- <command>`. It creates the home
in the temp dir (in `/var/tmp` when the temp dir is inside `~/.hermes`, where Hermes would use the
live `installs/` record), points `HERMES_RUNTIME_DIR` at the developer data home's tool store (the one
`.venv` was built from above) and removes the home when the command exits, fails or is stopped. A
hand-made `mktemp -d` home provisions its own ~1.5 GB tool store on first bootstrap and stays
behind whenever its cleanup is skipped. Never link `installs/` or a record in it into a throwaway
home: a sync there rebuilds and reselects the environment of the install it links to.

## 5. Isolated runtime smoke: not defined yet

Which isolated runtime an agent should use to exercise behaviour no test reaches is still open.
On the fork's maintainer host, the proposed design is a lean staging copy of Hermes
(`~/Documents/Hermes/staging-lean-copy-plan-2026-12-20.md`), not yet approved. Until one is
chosen, verify with tests, and don't start Hermes, a gateway or a staging runtime to check a change.

## Never

- Point `HERMES_HOME` or `HERMES_RUNTIME_DIR` at the live home (`~/.hermes`, a profile home) or
  its tool store, or copy the live home into a test home (it carries live secrets and state).
- Use the installed `hermes` launcher to verify a worktree; run `hermes setup`, `hermes update`,
  `hermes doctor --fix`, `setup-hermes.sh` or `source ./activate` against the live home.
- Start, stop or restart a gateway, call `systemctl`, or edit live config to make a check pass.
- Skip hooks (`--no-verify`) or run bare `pytest` instead of `scripts/run_tests.sh`.

## Committing

The pre-commit hook runs in the PM developer environment, which `.venv` does not replace: commit
from a shell that ran `source ./activate` under the isolated `HERMES_HOME`/`HERMES_RUNTIME_DIR` of
the [PM developer workflow](../reference/package-management.md#developer-workflow). A sandboxed
agent that cannot do that leaves the change uncommitted for the session owner.

## Agent and sandbox notes

**Bounded runs.** On a host that provides `run-bounded-check` (a capped systemd user scope that
runs one suite at a time host-wide and tears the whole scope down on exit, timeout or signal),
`scripts/check`, `scripts/run_tests.sh`, `scripts/ci/lint_baseline.py` and the `check-js`,
`check-js-ci` and `test-js` recipes re-run themselves inside it; a nested call or a host without it
(CI) runs directly. Anything else heavy goes through `scripts/bounded-run COMMAND...`. The pre-push
hook's changed-files pass stays outside it (`scripts/check --unbounded`), so a push never queues
behind a suite. `scripts/check` and the hook run at most four checkers at once and kill a stopped
or timed-out check's whole process group; the ty gate runs alone, before the rest.

Exit 75 means another suite holds the lock: wait for it (its holder is in
`/run/user/<uid>/hermes-bounded-check.lock.holder`), don't bypass it. A shell that cannot reach a
user systemd manager (an agent sandbox) prints `run-bounded-check: no user systemd manager
reachable here` and runs the check directly.

**Codex (`workspace-write` sandbox).** Commands may write only the worktree and the system temp
dir; network and Unix-socket connections are denied; `~/.cache`, the tool store, `/var/tmp` and the
repository's `.git` are read-only. With `.venv` built beforehand, steps 3 and 4 run inside the
sandbox unchanged: the checks run unbounded, test scratch moves from `/var/tmp` to the temp dir,
and bytecode pre-compiling is skipped with a one-line note. Tests that themselves need a
multiprocessing pool or a Unix socket fail there with `Operation not permitted`; leave those to CI
or run them outside the sandbox. Codex cannot commit in a linked worktree (its `.git` is
read-only), so leave the change uncommitted for the session owner.

**Claude Code.** An interactive session has no OS sandbox by default: commands run as you, with the
live Hermes home in reach, so the rules above are what keep it safe. Under Hermes's `claude-worker`
harness, the guard hook refuses `systemctl` and writes outside the worktree, the task directory and
the temp dir; the checks still run bounded where the user systemd manager answers, because the
entry points start the wrapper themselves.

Running unbounded in a sandbox also skips the wrapper's host-wide lock, so a sandboxed check can
overlap a bounded suite: prefer one focused test file over a directory there.
