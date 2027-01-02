---
title: "Task checkout custody"
description: "How Kanban task checkouts are recorded, retained, reconciled and retired"
---

# Task checkout custody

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

## Report, then select eligible candidates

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
A checkout's own install (`installs/<key>`, keyed to and recorded for exactly that checkout)
is not a consumer of it. Anything else using that install is: a process running on it, a
session or job inside it, another install's metadata, a `hermes` launcher on `PATH`, or another
registered checkout whose `.venv`, `venv` or `.hermes/bin` launchers point at it. Retirement
leaves the install in place; PM's orphan collection reclaims it later.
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
all historical prose locations before loading their related history. Only checkouts
that still exist are matched: a record whose directory is gone is retained as `missing-path`
without reading its cards. Events without a payload, such as a heartbeat with no note, are not loaded; no gate reads
them. Unrelated historical bodies do not consume the materialized-entry budget. Checkout events remain
excluded as historical prose. Session inventory selects compact cwd-bound rows once for
all candidate paths, using the native maintenance predicates without reading transcripts.
Each board is read in one SQLite transaction. Main-database path/device/inode custody is
checked around the read; ordinary DB/WAL/journal size or timestamp changes and checkpointing
are not replacement evidence. Board identity fingerprints the relevant table/index/trigger
schema and every field of all selected tasks and their loaded related history, including
timestamps, except `last_heartbeat_at` and `claim_expires`: a running card's worker renews those
about every minute, and no gate reads them. Who holds the claim (`claim_lock`) still counts.
Unrelated heartbeats, comments and history writes can leave this identity unchanged.
Apply rediscovers boards and reselects all relevance against current custody records at its
existing phase gates. Newly relevant owners, holds, prose references or runs invalidate the
saved report, as do relevant row/schema changes, replacement, missing stores and discovery changes.

Snapshots are bounded per store, not a global freeze of board writers. Device/inode checks
detect replacement present at the read boundaries; they cannot certify a path swapped away
and restored between checks or raw file tampering outside SQLite's locking protocol.
Cooperative lifecycle locking and repeated phase checks remain necessary; this does not add
serialization with arbitrary external writers. Unknown or incomplete reads still fail closed.

Relevant board rows and consumer metadata scans stop at 10,000 entries, 16 MiB aggregate content,
or a cooperative deadline per inventory budget: five seconds for consumer metadata, and for a board
read 30 seconds plus one second per MiB of the board file. SQLite values and individual metadata files are limited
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

## Version 1 records and receipts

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

## Recovery and rollback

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
