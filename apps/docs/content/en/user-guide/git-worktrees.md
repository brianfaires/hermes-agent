---
sidebar_position: 3
sidebar_label: "Git Worktrees"
title: "Git Worktrees"
description: "Run multiple Hermes agents safely on the same repository using git worktrees and isolated checkouts"
---

# Git Worktrees

Hermes Agent is often used on large, long‑lived repositories. When you want to:

- Run **multiple agents in parallel** on the same project, or
- Keep experimental refactors isolated from your main branch,

Git **worktrees** are the safest way to give each agent its own checkout without duplicating the entire repository.

This page shows how to combine worktrees with Hermes so each session has a clean, isolated working directory.

## Why Use Worktrees with Hermes?

Hermes treats the **current working directory** as the project root:

- CLI: the directory where you run `hermes` or `hermes chat`
- Messaging gateways: the directory set by `terminal.cwd` in `~/.hermes/config.yaml`

If you run multiple agents in the **same checkout**, their changes can interfere with each other:

- One agent may delete or rewrite files the other is using.
- It becomes harder to understand which changes belong to which experiment.

With worktrees, each agent gets:

- Its **own branch and working directory**
- Its **own Checkpoint Manager history** for `/rollback`

See also: [Checkpoints and /rollback](./checkpoints-and-rollback.md).

## Quick Start: Creating a Worktree

### From inside a session: `/worktree new`

The fastest path (inspired by Copilot CLI's `/worktree new`): from an
interactive CLI session, run

```
/worktree new my-experiment
```

Hermes creates `.worktrees/my-experiment/` inside the repo (branch
`hermes/my-experiment`, based on the freshly-fetched remote tip unless
`worktree_sync: false`), and retargets the session's terminal and file tools
into it — no restart needed. Omit the name to get a random `hermes-<id>`
tree. `/worktree` alone shows the active tree; `/worktree list` lists all of
them. On exit a clean, pushed tree is removed; a tree with uncommitted changes
or unpushed commits triggers the same keep / archive / remove question as
`hermes -w`. On a nearly full disk it refuses instead (see
[When the disk is nearly full](#when-the-disk-is-nearly-full)); `/worktree new --anyway [name]` creates the tree regardless.

### Manually with git

From your main repository (containing `.git/`), create a new worktree for a feature branch:

```bash
# From the main repo root
cd /path/to/your/repo

# Create a new branch and worktree in ../repo-feature
git worktree add ../repo-feature feature/hermes-experiment
```

This creates:

- A new directory: `../repo-feature`
- A new branch: `feature/hermes-experiment` checked out in that directory

Now you can `cd` into the new worktree and run Hermes there:

```bash
cd ../repo-feature

# Start Hermes in the worktree
hermes
```

Hermes will:

- See `../repo-feature` as the project root.
- Use that directory for context files, code edits, and tools.
- Use a **separate checkpoint history** for `/rollback` scoped to this worktree.

## Running Multiple Agents in Parallel

You can create multiple worktrees, each with its own branch:

```bash
cd /path/to/your/repo

git worktree add ../repo-experiment-a feature/hermes-a
git worktree add ../repo-experiment-b feature/hermes-b
```

In separate terminals:

```bash
# Terminal 1
cd ../repo-experiment-a
hermes

# Terminal 2
cd ../repo-experiment-b
hermes
```

Each Hermes process:

- Works on its own branch (`feature/hermes-a` vs `feature/hermes-b`).
- Writes checkpoints under a different shadow repo hash (derived from the worktree path).
- Can use `/rollback` independently without affecting the other.

This is especially useful when:

- Running batch refactors.
- Trying different approaches to the same task.
- Pairing CLI + gateway sessions against the same upstream repo.

## Cleaning Up Worktrees Safely

When you are done with an experiment:

1. Decide whether to keep or discard the work.
2. If you want to keep it:
   - Merge the branch into your main branch as usual.
3. Remove the worktree:

```bash
cd /path/to/your/repo

# Remove the worktree directory and its reference
git worktree remove ../repo-feature
```

Notes:

- `git worktree remove` will refuse to remove a worktree with uncommitted changes unless you force it.
- Removing a worktree does **not** automatically delete the branch; you can delete or keep the branch using normal `git branch` commands.
- Hermes checkpoint data under `~/.hermes/checkpoints/` is not automatically pruned when you remove a worktree, but it is usually very small.

## Best Practices

- **One worktree per Hermes experiment**
  - Create a dedicated branch/worktree for each substantial change.
  - This keeps diffs focused and PRs small and reviewable.
- **Name branches after the experiment**
  - e.g. `feature/hermes-checkpoints-docs`, `feature/hermes-refactor-tests`.
- **Commit frequently**
  - Use git commits for high‑level milestones.
  - Use [checkpoints and /rollback](./checkpoints-and-rollback.md) as a safety net for tool‑driven edits in between.
- **Avoid running Hermes from the bare repo root when using worktrees**
  - Prefer the worktree directories instead, so each agent has a clear scope.

## Using `hermes -w` (Automatic Worktree Mode)

Hermes has a built‑in `-w` flag that **automatically creates a disposable git worktree** with its own branch. You don't need to set up worktrees manually — just `cd` into your repo and run:

```bash
cd /path/to/your/repo
hermes -w
```

Hermes will:

- Create a temporary worktree under `.worktrees/` inside your repo.
- Check out an isolated branch (e.g. `hermes/hermes-<hash>`).
- Run the full CLI session inside that worktree.

Hermes checks the worktree out without running the repository's own git configuration: its hooks, `core.fsmonitor` and clean/smudge filters are off for that checkout, as they are for the worktrees Hermes creates for kanban tasks and subagents. A repository that stores files through Git LFS gets pointer files there; run `git lfs pull` inside the worktree if the session needs their contents.

This is the easiest way to get worktree isolation. You can also combine it with a single query:

```bash
hermes -w -z "Fix issue #123"
```

For parallel agents, open multiple terminals and run `hermes -w` in each — every invocation gets its own worktree and branch automatically.

### When the disk is nearly full

Hermes does not create a new worktree when the disk holding `.worktrees/` would be left with less
than `worktree_min_free_gb` (default 2 GB) free plus twice the checkout's size. It says how much is
free and what a new tree needs, then lists the ways past it. Measuring downloads nothing: in a
partial clone (`--filter=blob:none`) a file whose contents were never fetched is counted at the
average size of the files that were. Below `worktree_min_free_gb` alone it refuses without
measuring.

- `hermes -w` and `hermes --tui -w` on a terminal ask what to do: **[1] Free space now** runs
  `hermes worktree prune --emergency` (below) and measures again, **[2] Create the worktree anyway**
  (this time only), **[3] Cancel** (also Enter, Ctrl-C and end of input). Without a terminal the
  launch prints the refusal and exits with status 1.
- A resume that recreates a `-w` tree a quit removed (`hermes --resume`, `-c`) goes through the
  same check and the same choice on a terminal; without one it prints the refusal and the `git
  worktree add` command that recreates the tree by hand, and the session resumes without it.
- The check measures the branch the new tree checks out (an existing branch, or the base a new
  branch starts from), not the current one.
- `/worktree new` inside a session prints the refusal; `/worktree new --anyway [name]` creates the
  tree regardless.
- A subagent asked for its own worktree runs in the parent's directory instead, and a warning is
  logged.

`hermes config set worktree_min_free_gb 0` turns the check off; a smaller number lowers the margin.

### Leaving a session with unfinished work

When an interactive `hermes -w` session (classic CLI or `--tui`) exits and its
worktree has uncommitted changes or unpushed commits, Hermes asks:

- **Keep the worktree** (default, also what Enter/Esc picks) — nothing changes.
- **Archive and remove it** — the full working state is archived (see below)
  and the tree is removed before the session finishes exiting, so a large tree
  is never cut short; Hermes prints the `hermes worktree restore` command. If
  the archive fails, the tree is kept.
- **Remove it and discard the changes** — only when you pick it explicitly.

One-shot runs (`-q`, `-z`), cron jobs, gateway sessions and any exit without a
terminal never ask: the tree is kept and the stale-worktree sweep handles it
later. A clean tree whose commits are pushed is removed without asking.

## Stale worktree sweep and restore

Every repository Hermes creates a worktree in (`hermes -w`, `/worktree new`,
subagent worktree isolation, the desktop app's git pane) is recorded in
`<HERMES_HOME>/worktree_repos.json` for the active agent. At `hermes -w`
startup and every 6 hours from the cron ticker, Hermes sweeps each of those
repositories' `.worktrees/`:

| Tree | Decision |
|---|---|
| Idle past its tier (`hermes-*`/`subagent-*` 24 h, named trees 72 h), clean and merged or pushed | removed |
| Idle past its tier with uncommitted changes or unpushed commits | **archived, then removed** |
| A live hermes lock owner, or any live process whose cwd (Linux: or an open file) is inside | never touched |
| File, `HEAD` or reflog activity younger than its tier (a deleted file counts through its folder) | never touched |
| Kanban task trees (`t_<hex>`) | never touched (the Kanban GC owns them) |
| Any submodule: a gitlink in the index, or a submodule repository kept under the tree's `modules/` (even after `git submodule deinit`) | kept (`keep-submodule-work`: an archive records only the submodule pointer). A clean merged tree is removed only if its submodules were never initialized |
| An embedded repository anywhere inside, gitignored or not (e.g. `build/tool/.git`) | kept (`keep-unarchivable`) |
| A commit held only by a per-worktree ref (`refs/worktree/*`, `refs/bisect/*`, `refs/rewritten/*`) | kept (`keep-worktree-refs`: those refs are deleted with the tree) |
| An untracked file larger than `worktrees.archive_max_file_mb` | kept (`keep-large-untracked`) |

**Ignored files.** Ignored files (`.env` copies, caches, build and test output)
are not archived and are deleted with the tree. A nested git repository inside
an ignored folder is the one exception: it keeps the tree, also inside `node_modules` or
`.venv` (`pip install -e git+...` clones into `.venv/src/<pkg>`). A folder too big to search
fully (over 200,000 entries) or one that cannot be read keeps the tree too.

The same checks run on clean merged trees, and every dirty check counts files
that `status.showUntrackedFiles=no` would hide and skip-worktree /
assume-unchanged files whose bytes differ from the index.

An archive is a commit stored at `refs/hermes/archive/<tree>` holding the
tree's `HEAD`, staged changes, unstaged changes and untracked files (files your
`.gitignore` excludes, such as `node_modules/` or `.venv/`, are not captured).
It is built with a temporary index, so the tree itself is never modified; if
the archive cannot be built, the tree is kept. If the tree is entered or its
staged changes move (`git add`, `git apply --cached`) while the archive is
being built, the archive is saved and the tree is kept too. File bytes are stored and
restored exactly: no `.gitattributes`, `info/attributes`, `core.attributesFile`
line-ending or filter rule is applied. Untracked files larger than
`worktrees.archive_max_file_mb` are left out and listed in the archive, and the
tree is then kept: exit **Archive** and the subagent result say so. A
branch that exists on a remote (an open PR) is kept; otherwise the archive
holds its commits and the local branch is deleted.

```bash
hermes worktree list                 # trees plus archives (name, age, branch, reason)
hermes worktree prune --dry-run      # every archive/remove/skip decision and why; changes nothing
hermes worktree restore lane-x       # recreate .worktrees/lane-x with its branch, staged and untracked files
hermes worktree restore lane-x --path ../lane-x-review
```

| Command | Options |
|---------|---------|
| `hermes worktree list` (aliases `ls`, `audit`; also the default when you run `hermes worktree` alone) | `--repo <path>` audits another repository instead of the current one. `--json` prints machine-readable output (trees, external trees, branches). `--older-than DAYS` reports trees younger than DAYS as keep. |
| `hermes worktree prune` | `--repo <path>` and `--json` as above. `--dry-run` shows the plan without changing anything. `--older-than DAYS` only reaps trees idle for at least DAYS days (the safety gates still apply). `--trees-only` removes worktrees and leaves local branches alone; `--branches-only` deletes merged local branches and leaves worktrees alone. `--emergency` is described [below](#emergency-reclaim-on-a-full-disk). |
| `hermes worktree restore <name>` | `--path <dir>` restores somewhere other than the original path. `--repo <path>` picks the repository. |

Restore puts the branch back when it is missing or still points at the
archived `HEAD`; otherwise the tree comes back detached at that commit.
Archives older than `worktrees.archive_retention_days` are deleted by the
sweep.

```yaml
worktrees:
  archive_dirty: true          # false = never remove dirty/unpushed trees (the old behaviour)
  archive_max_file_mb: 50      # untracked files above this are not archived; their tree is kept
  archive_retention_days: 30   # 0 keeps archives forever
  max_total_gb: 0              # optional budget for idle trees; oldest are archived + removed first
  install_state_retention_days: 14  # dependency state of a missing checkout outside .worktrees/ and
                               # the data root, unused this long, is reclaimed; 0 keeps it forever.
                               # Read from the root profile's config: its profiles share installs/
  install_state_keep_recent: 2 # dependency state of checkouts that still exist: besides the live
                               # install, the 2 most recently used idle ones are kept and older idle
                               # ones reclaimed (rebuilt on next use); 0 = off. Also root config.
  install_state_checkout_roots: [] # absolute dirs (no ~) where you keep worktrees outside the data
                               # root: a checkout missing from one that exists counts as deleted,
                               # so its dependency state goes at once, like one under .worktrees/
  install_state_trash: true    # false = reclaimed dependency state is deleted, not moved to the trash
  lane_close_cleanup: false    # true = when a Kanban card completes or is archived, a detached pass
                               # deletes the assignee's scratch entries named with the card id
                               # (t_1a2b3c4d-*, rev-t_1a2b3c4d) and reclaims orphan dependency state.
                               # Entries in use by a live process, or holding uncommitted or
                               # unpushed git work, are kept for the hourly idle prune. Root config.
```

There is no limit on how many trees may exist: hundreds of parallel subagents
each keep their tree for as long as they work in it. `max_total_gb` only ever
evicts idle trees past their tier.

Subagent worktrees (`delegation.worktree_isolation: true`) follow the same
rule when the child finishes: a clean tree is removed, and a tree with commits
or edits is archived and removed with its branch kept for the parent to merge.

### Emergency reclaim on a full disk

Every worktree carries its own `node_modules`, `.venv` and caches, so worktrees are usually
where the space went. Archiving a tree needs free space, which a full disk does not have, so
the emergency mode starts with what can simply be deleted:

```bash
hermes worktree prune --emergency --dry-run   # what would go, with sizes; changes nothing
hermes worktree prune --emergency
```

1. In every repository Hermes has made a worktree in (not only the one you are standing in),
   it deletes the git-ignored dependency directories of each idle tree: `node_modules`,
   `.venv`, `venv`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.tox`,
   `.next`, `.turbo`, `.cache` and `.gradle`. A reinstall or the next run rebuilds them.
   One that holds a git repository (an editable install's clone, say) is kept and listed,
   as is one that cannot be searched fully.
   Tracked files, untracked files and every other ignored file are left alone, so no work
   is touched, whatever the tree's age.
2. With that space back, it runs the regular tree prune described above, as `--trees-only`:
   trees are removed exactly as in a regular prune (a merged tree's branch goes with it);
   only the separate sweep of merged local branches is skipped. There is no `--json` output.

Trees in use are skipped: one whose session is still running, one a live process is working
in (including the shell you run the command from), one a resumable subagent owns, and Kanban
`t_<hex>` trees. A dependency directory that is a symlink into the main checkout is never
followed. When the disk is completely full, Hermes first deletes its
[emergency disk reserve](./configuration.mdx#emergency-disk-reserve) so this command has room to run.

## Putting It All Together

- Use **git worktrees** to give each Hermes session its own clean checkout.
- Use **branches** to capture the high‑level history of your experiments.
- Use **checkpoints + `/rollback`** to recover from mistakes inside each worktree.

This combination gives you:

- Strong guarantees that different agents and experiments do not step on each other.
- Fast iteration cycles with easy recovery from bad edits.
- Clean, reviewable pull requests.

## Developing the UI surfaces across worktrees

The TypeScript surfaces (`ui-tui/`, `apps/desktop/`) each need a `node_modules`, which a fresh `pnpm install` per worktree repeats for every branch. If you hack on the TUI or desktop app from multiple worktrees, see [TUI & Desktop from Worktrees](../developer-guide/worktree-ui-dev.md) for the `htui` / `hgui` helpers that share one install by symlink.

## Task checkout custody

Native Kanban worktree dispatch records its actual linked checkout before launching a
worker. Execution scratch remains independent. Completion, archive and genuine park
(blocked/scheduled) record a disposition and cleanup owner in the same board transaction.
They retain the checkout until explicit reconciliation. Legacy tasks can still complete;
legacy worktrees receive an undeclared-identity receipt naming the responsible task/board.
Unmapped scratch tasks have no checkout disposition. If declared custody is unreadable,
completion/park still commits with a retained, unknown-custody receipt and the read error.
The automatic cleaner retains these trees, including adopted checkouts inside task scratch.
Task status or age alone never authorizes lifecycle retirement.

When a card closes (completion or archive) and its owner never chose a disposition, the
checkout defaults to `--physical trash --source retire` only if it holds nothing
unrecoverable, its branch has landed on both `main` and `origin/main`, and the card carries
no active hold line (below). Otherwise it stays retained, and every later `reconcile` report
retries the default first, so a checkout whose PR merged after its card closed is still
retired. The default only requests retirement: the reconciler re-verifies every gate,
retains with `owner-preservation-over-default` if the owner card carries an active hold, and
lets the default answer only the owner card's own earlier words, never another card's hold.

Words such as "preserve", "keep" or "don't touch" in card prose are not holds. A hold is one
line on a card (body, result, comment, run summary or event) naming the object, an owner
and, optionally, an expiry:

```text
hold: wt/t_example owner=ops until=2027-01-15 Brian reviews the screenshots first
```

Without `until=` the hold lapses 24 hours after it was written. With it, the hold lasts
through that local date. Renew by writing a new line.

All commands below run in a controller/Ops context. A delegated or task-pinned worker
cannot run cross-board reconciliation or custody CLI commands. Paths are absolute, and
board DB inputs must already exist. Commands print JSON; successful commands return 0,
errors and apply skips return 1. Parser errors return 2.

```sh
hermes worktree adopt --db /boards/kanban.db --task t_example --path /trees/feature
hermes worktree disposition --db /boards/kanban.db --task t_example \
  --revision 1 --physical retain --source retain --reason 'Review evidence owned by Ops' \
  --physical-hold 'Review pending'
hermes worktree transfer --db /boards/kanban.db --task t_example \
  --revision 2 --to-db /other/kanban.db --successor t_successor \
  --reason 'Successor owns continued work'
```

Use `transfer --share` to add a holder while keeping the cleanup owner. Transfer reuses
the same checkout and feature identity; it does not create a successor tree. Both operations
retain both resources and preserve holds. A holder continues blocking retirement even
after completing or archiving its task. Transferring cleanup ownership to that holder
removes its separate holder entry; former owners and their unresolved holds remain visible.
Ambiguous or conflicting ownership refuses adoption instead of creating another checkout.

`disposition` requires the current `--revision`, `--physical retain|trash`,
`--source retain|retire` and a nonempty `--reason`. Omitted `--source-hold` and
`--physical-hold` preserve existing values. Passing an explicit empty string clears that
structured hold with the supplied reason. Source retention and physical retention are
independent: `--physical trash --source retain` can retire an unused clean checkout while
keeping its exact feature branch. An active owner or worker still blocks physical removal.

A report includes `card-hold:DB#TASK:DIGEST` for a card with active hold lines that mentions
the checkout. Its owner can acknowledge that exact digest using
`disposition --resolve-legacy-hold DIGEST` with a concrete reason. This neither edits the
card nor releases another task's hold. A new hold line invalidates the acknowledgment.
An owner's explicit trash disposition also answers holds and path mentions from done or
archived cards whose every word predates it (ordered by the owner board's event log;
across boards, a strictly earlier second). Words written after it retain again, and
structured holders always block.

### Report, then select eligible candidates

```sh
hermes worktree reconcile --repo /repos/project --root /trees \
  --board-root /boards --board-db /nonstandard/kanban.db \
  --receipt /ops/receipts/report-001.json
hermes worktree reconcile --repo /repos/project --root /trees \
  --board-root /boards --board-db /nonstandard/kanban.db \
  --receipt /ops/receipts/report-001.json --apply \
  --select /trees/feature --fingerprint REPORT_FINGERPRINT --actor ops-owner
```

Repeat `--root`, `--board-root`, `--board-db` and `--select` as needed. Report mode is the
default. Besides its requested receipt, outside every candidate, it writes only the retried
closeout default above. Ledger records whose checkout, registration, admin directory and
branch are all gone protect nothing and are left out of the report. It refuses to
overwrite an existing receipt. It does not fetch, deepen, migrate boards, populate merge
caches, archive content or expire archives. A fresh filename produces a new report.

Inventory includes every Git registration, including external and missing paths, plus
directories and symlinks under explicit roots. Only registered, adopted descendants of a
selected root can be eligible. Missing and unregistered paths retain actionable reasons.
Board discovery includes the native Kanban home and named/archived board stores independently
of a pinned `HERMES_KANBAN_DB`, that pinned DB itself, explicit inputs and all recorded
owners/holders/former owners. `--board-root` means a native Kanban home containing
`kanban.db` and/or `kanban/boards/*/kanban.db`. Supply nonstandard locations explicitly.

Apply requires exact eligible selections, the saved fingerprint and an accountable actor.
It rechecks scope, boards, custody revision, registration, filesystem identity, source tips
and consumers. Any drift retains the candidate. A lifecycle Git lock protects the registration
from older clients; existing foreign locks remain blockers. Old cleaners cannot unlock,
remove or delete refs owned by the lifecycle ledger.

The strict gates retain dirty/staged/untracked content, ignored content other than
regenerable caches (`__pycache__`/`*.pyc`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`,
`.hypothesis`, `node_modules`, `test_durations.json`, and at the checkout root `venv`,
`.venv`, `.tox`, `.nox` and the PM `.hermes/bin` launchers), any
assume-unchanged/skip-worktree entry, private worktree refs, nested repositories, submodule
work, protected/history/archive/backup branches, physical holds and unknown state. Expose
hidden index entries and review their bytes before requesting a new report. This strict
policy does not change ignored-file policy for unrelated legacy worktrees.

Live process cwd/executable/open files and path references, session/delegate state,
recorded worker PIDs, installation/job metadata and launcher references also block apply.
The reconciler's own open files (its lifecycle lock) are not consumers. Where the kernel
hides a process's cwd and files (another user namespace, as under the gateway sandbox, or
a process with capabilities), world-readable facts bound it: argv naming the checkout
blocks, and a process in this user's terminal session, or one whose terminal session
leader is gone, retains as unknown for 24 hours from its start (the default hold expiry; a
forgotten SSH shell otherwise blocked every candidate for days). A daemon leading its own
tty-less session or another user's console does not block. Residual: a hidden same-UID
tty-less process with a live session leader (an editor server, a non-pty `ssh host cmd`, a
`setsid`/`systemd-run` job), or a terminal process older than 24 hours, is not seen unless
its argv names the checkout; run the reconciler outside the sandbox for
full visibility, and weigh this before automating apply. Other unreadable process or
store state fails closed. Session retention uses authoritative cwd
bindings and the native maintenance predicates: history in a bound interactive session
remains resumable; an ended Kanban or subagent session does not bind its cwd;
nonterminal admissions, open sessions and active loop/heartbeat/goal state also retain it.
Transcript text mentioning a checkout from an unrelated session is not a live binding.
Pinned resumable/running delegates retain their structured checkout paths. Each profile's
explicit store is read without migration or writes.

Board inventory selects matching task IDs in SQLite from custody, structural references and
all historical prose locations before loading their complete related history. Unrelated
historical bodies do not consume the materialized-entry budget. Checkout events remain
excluded as historical prose. Session inventory selects compact cwd-bound rows once for
all candidate paths, using the native maintenance predicates without reading transcripts.
Each board is read in one SQLite transaction. Main-database path/device/inode custody is
checked around the read; ordinary DB/WAL/journal size or timestamp changes and checkpointing
are not replacement evidence. Board identity fingerprints the relevant table/index/trigger
schema and every field of all selected tasks and their complete related history, including
timestamps. Unrelated heartbeats, comments and history writes can leave this identity unchanged.
Apply rediscovers boards and reselects all relevance against current custody records at its
existing phase gates. Newly relevant owners, holds, prose references or runs invalidate the
saved report, as do relevant row/schema changes, replacement, missing stores and discovery changes.

Snapshots are bounded per store, not a global freeze of board writers. Device/inode checks
detect replacement present at the read boundaries; they cannot certify a path swapped away
and restored between checks or raw file tampering outside SQLite's locking protocol.
Cooperative lifecycle locking and repeated phase checks remain necessary; this does not add
serialization with arbitrary external writers. Unknown or incomplete reads still fail closed.

Relevant board rows and consumer metadata scans stop at 10,000 entries, 16 MiB aggregate content,
or a five-second cooperative deadline per inventory budget; SQLite values and individual metadata files are limited
to 1 MiB. SQLite execution has a progress deadline; filesystem syscalls are not preempted. Exhaustion or unreadable/schema-unknown
state retains candidates with an error; inspect the named store and narrow inventory before
retrying. Install scanning reads PM metadata levels (including inputs and environment selection),
not dependency/generation payload trees. The running installation and controller cwd are protected too; run Ops
from outside the candidate. No process is stopped by this command.

Source retirement additionally requires an eligible feature-ref prefix (`wt/`, `ang/`,
`hermes/`, `pr-`, `feature/`), no source hold, complete nongrafted local history, and that
the tip has landed in **both** local `main` and local `origin/main`: it is an ancestor; or,
with no merge commit on the branch, every commit is patch-equivalent (`git cherry`); or a
conflict-free `merge-tree` of the tip into main, with merge attributes off, returns main's
own tree (a squash merge). A conflicted merge, or a repository whose config or
`info/attributes` could select a merge driver, is not proof.
Their observed tips are fingerprinted and rechecked. These are offline refs, not a remote
freshness assertion. No remote branch is deleted. Use source retention when this proof
is unavailable.

### Version 1 records and receipts

The additive repository ledger is `hermes-worktree-lifecycle.json` in Git's common directory,
protected by `hermes-worktree-lifecycle.lock`. Existing board schemas remain compatible;
native `task_events` carry adoption, requested disposition, transfer/share, recovery and
terminal/park receipts. Event GC preserves custody-task provenance.

The ledger envelope is `{version: 1, checkouts: {ABSOLUTE_PATH: RECORD}}`. A record contains:

| Fields | Meaning |
| --- | --- |
| `version`, `revision`, `state` | Schema, optimistic revision, `pending/ready/trashed/retired/failed` custody state |
| `common`, `path`, `admin` | Exact common repository, checkout and registration directory |
| `common_identity`, `path_identity`, `admin_identity` | Device/inode pairs; replaced paths are not accepted |
| `branch`, `tip`, `feature`, `managed_lock` | Full source ref, recorded commit, stable original DB/task identity, Git lock reason |
| `owner`, `holders`, `former_owners` | `{db, task_id}` identities; owner is accountable for cleanup |
| `physical`, `source`, `reason` | Requested `retain/trash`, `retain/retire`, concrete explanation |
| `physical_hold`, `source_hold`, `legacy_releases` | Structured holds and exact acknowledged prose fingerprints |

A report has `version`, `scope` (`repo/roots/board_roots/board_dbs`), `common`, sorted
`boards` (`db/identity`), sorted `targets`, `errors` and `fingerprint`. Each target has `path`,
`registration`, nullable `checkout`, `source_proof`, sorted `reasons`, `action`
(`retain/trash-checkout`) and `errors`. Global discovery failures disable every apply action.
The fingerprint excludes report-generation timestamps; selected board timestamps are
included because they can affect run and retention state. Reports made with the earlier
file-timestamp identity must be regenerated before apply. The receipt envelope is
`{version: 1, report: REPORT, actions: []}`.

Apply appends durable phases before and after effects: `checkout-intent`, `checkout-trashed`,
`registration-intent`, `registration-trashed`, optional `source-intent`, and `complete`.
Both checkout and registration acquisition add `acquisition-intent`, `acquired`,
`trash-intent` and `acquired-trashed`, or `acquisition-restored`/`acquisition-retained`.
Acquisition entries include exact `original`/`staging` paths, expected and acquired device/inode
pairs, and pinned parent/staging identities. `skip` and `failure` include the reason.
Intent records include actor and exact identity;
completion records include verified checkout and registration Trash custody paths and source
outcome. JSON writes are atomic with directory synchronization. Metadata becomes pending
before physical effects. Replaying a completed selection is a byte-identical no-op; an
unresolved intent refuses replay.

### Recovery and rollback

Physical retirement first pins the source directory and every parent without following
symlinks, then atomically acquires the entry into an exclusively created mode-0700 directory
under the trusted common Git directory (`hermes-retirement-UUID/payload`). It durably records
intent before the rename and synchronizes directory metadata. A kernel no-clobber rename
(`renameat2(RENAME_NOREPLACE)`) is required; unsupported primitives or cross-filesystem moves
retain the case explicitly. There is no destructive fallback.

The acquired inode must match the pinned source. The acquired checkout is rechecked for
cleanliness before `gio trash` receives only its private staging pathname. Source or parent
replacement cannot redirect Trash to the new original-path entry. Acquisition mismatch or
failed validation restores the moved entry only without clobbering; otherwise it remains in
explicit recovery custody. The registration uses the same acquisition helper. Common-Git
custody is trusted controller storage, not protection against arbitrary malicious same-UID
code. Empty staging directories remain as recovery evidence.

`gio trash` retires the acquired checkout and then its acquired Git registration directory. It never broadly prunes registrations. Both payloads must be
verified in freedesktop `$XDG_DATA_HOME/Trash` (or its home default). If a mount uses a
different Trash or custody cannot be verified, the operation stops with its durable intent;
later registration/source steps do not proceed. Preserve the receipt and inspect custody.

For an interrupted operation, first inspect the last durable phase, original paths, ledger
and private staging/Trash metadata. Do not rerun an unresolved intent or overwrite a
replacement directory. An `acquired` record without a confirmed Trash result can still name
a payload in private staging; check its recorded identity. An acquisition mismatch may name
a moved replacement, not the authorized checkout: preserve it and locate the pinned original.
Restore the exact original payload and, if moved, registration to their original paths using
the recorded staging or Trash custody, only when those destination names are free. If source retirement completed, explicitly restore the recorded
branch at the recorded tip only if the ref is absent. A moved source ref requires separate
operator resolution; recovery never overwrites it. Preserve receipts throughout.

```sh
hermes worktree recover --db /boards/kanban.db --task t_example \
  --revision CURRENT_REVISION --reason 'Restored exact evidence after interrupted retirement'
```

`recover` validates the restored path, common repository, registration, branch, exact tip,
device/inode identities and lifecycle lock. It creates a new retained revision and board
event; it does not move files, reconstruct missing content or clear holds. Partial adoption
can also be resumed by repeating the same `adopt`; cross-board partial transfer remains
pending until the successor explicitly adopts the recorded checkout. Unknown identities
require inspection, not a forced apply. A failed metadata write is likewise retained/pending.

Operational rollback is to stop applying receipts and record retained dispositions. Keep
the ledger, native Git locks, board events and receipts. Rolling back software does not
authorize clearing these protections; older cleaners must not be permitted to bypass them.
Deployment, real-board adoption and Ops activation are separate owner-controlled steps.
