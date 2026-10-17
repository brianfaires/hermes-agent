# Bounded read-only doctor database diagnostics

## Ask

Preserve the original outcome and scope tracked by engineering/t_7afe48a8.
This note is metadata maintenance under engineering/t_08c0dd35, not permission to resume product work.

## Plan

- [x] Identify original source and current lifecycle evidence.
- [x] Preserve the original tip under an annotated local recovery tag.
- [ ] Before any product resumption, reconcile current source, owner, task holds and valid review evidence.
- [ ] Qualify the exact new integration composition and any remaining acceptance through the owning task.

## State

As of 2026-10-17T13:40:24-07:00.

- Classification: integrated staging; release dependency-held.
- Original branch: `wt/t_7afe48a8`.
- Original tip: `3a5b1f0d1e6dc1885f33b1a8614be46c851d927f`.
- Original recovery tag: `archive/20261017/pre-reconciliation/wt/t_7afe48a8` (local only; peels to original tip).
- Intended current branch: `ang/doctor-bounded-diagnostics/t_7afe48a8`.
- Evidence: engineering/t_7afe48a8 comments676,725; engineering/t_d05e2ca5; cleanup archive6e363de7f3bc.
- Disposition rationale: Original source is staging ancestor; release remains held through scheduled Rook coordinator. Retain useful branch with current source-versus-release note; no new permanent checkout.
- This child adds only this branch note. Original feature, test and evidence bytes are unchanged.
- Source state and deployment are separate: this maintenance performs no integration, deployment, restart, feature testing or live acceptance. Prior review/CI belongs to its recorded original SHA; it does not qualify this documentation child as an exact-SHA release candidate.
- Existing manual, incident, privacy and release holds remain in force. Local-only evidence snapshots must not be published. No credential/config or remote changes are authorized here.

## Next

Rook reconciles owner-card branch/workspace pointers through supported interfaces; Ang owns any future authorized source work. Read the owning task and its latest durable handoff before resumption. Create a checkout only for active work; do not use this note as a release or recovery order.

Original-tip restoration (only if the original name is absent):

    git -C /home/brian/.hermes/hermes-agent branch 'wt/t_7afe48a8' 'archive/20261017/pre-reconciliation/wt/t_7afe48a8^{}'

Complete old-to-new mapping, initial/final inventories and verification live outside disposable worktrees at `/home/brian/.hermes/profiles/ang/state/branch-reconciliation-20261017/`. Historical references are not rewritten.
