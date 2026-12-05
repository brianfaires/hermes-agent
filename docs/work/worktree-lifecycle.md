# Worktree lifecycle

## Ask

Prevent task completion and older cleaners from losing checkout custody. Implement the
approved scope for operations/t_7a7f423f (approval recorded 2026-12-04), extending the
native workspace lifecycle and existing worktree CLI. Ang owns acceptance and release.

## Plan

Record the actual linked checkout separately from execution scratch. Capture native
creation, support explicit adoption and succession, and retain accountable dispositions
through completion and park. Reconcile with offline inventory, strict preservation gates,
explicit selection and durable receipts. Keep source-ref retirement separate from Trash.

## State

PR291 and PR292 shipped on 2026-12-05. Controller receipts 002/003 then retained all
targets with an empty board inventory because ordinary concurrent board writes could
trip the database/WAL/journal timestamp comparison despite a consistent SQLite snapshot.
The same-card candidate correction separates main-file path/device/inode custody from
logical snapshot identity. It fingerprints relevant schema and every selected row/field,
including timestamps, across tasks and their complete comments/events/runs history.
Unrelated writes and normal WAL checkpointing no longer invalidate that identity.

Apply still rediscovers all boards and reselects relevance from current custody records
at each existing board gate; it never reuses only the report's owner IDs. New owners,
holds, references, runs, relevant content/schema changes and replaced/missing stores
invalidate apply. Native discovery, consumer checks and the original entry, byte, time
and per-value limits remain intact. Deterministic disposable WAL regressions synchronize
a second connection's commit after the read snapshot begins, exercising both report and
apply. The old unrelated-write test now proves semantic drift by introducing a new
checkout reference into previously unrelated history.

These are bounded per-store snapshots, not a global write freeze. Path/device/inode
checks detect a replacement present at either boundary, not a rename-away-and-back
between observations or raw in-place tampering outside SQLite's locking protocol.
Existing cooperative lifecycle locking and phase rechecks remain the concurrency
contract; no new serialization guarantee is claimed. Focused qualification passed:
35 reconciliation and 36 preservation cases. Independent review, hosted exact-head CI
and live acceptance of this correction remain outstanding.

## Next

Ang owns checkpoint, independent review, exact-head CI qualification and corrective release,
followed by a new report-only live reconciliation and explicit owner-controlled checkout
closeout. Ops activation remains dependent on useful live acceptance. See the user guide's [checkout custody operations](../../website/docs/user-guide/git-worktrees.md#task-checkout-custody)
for commands, records, preservation gates and recovery.
