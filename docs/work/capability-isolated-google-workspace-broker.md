# Capability-isolated Google Workspace broker

## Ask

Preserve the original outcome and scope tracked by operations/t_2d5377a6.
This note is metadata maintenance under engineering/t_08c0dd35, not permission to resume product work.

## Plan

- [x] Identify original source and current lifecycle evidence.
- [x] Preserve the original tip under an annotated local recovery tag.
- [ ] Before any product resumption, reconcile current source, owner, task holds and valid review evidence.
- [ ] Qualify the exact new integration composition and any remaining acceptance through the owning task.

## State

As of 2026-10-17T13:40:24-07:00.

- Classification: useful parked; source reviewed; dependency-held.
- Original branch: `ang/t_2d5377a6-current`.
- Original tip: `d859556c3afc462bd2444b9cfaa449d45f6efa81`.
- Original recovery tag: `archive/20261017/pre-reconciliation/ang/t_2d5377a6-current` (local only; peels to original tip).
- Intended current branch: `ang/google-workspace-broker/t_2d5377a6`.
- Evidence: operations/t_2d5377a6 comments3354,3355,3476; source-inspection.json.
- Disposition rationale: Significant unintegrated approved broker source; source PASS at original SHA, controller lifecycle prerequisite outstanding. No activation or credential change.
- This child adds only this branch note. Original feature, test and evidence bytes are unchanged.
- Source state and deployment are separate: this maintenance performs no integration, deployment, restart, feature testing or live acceptance. Prior review/CI belongs to its recorded original SHA; it does not qualify this documentation child as an exact-SHA release candidate.
- Existing manual, incident, privacy and release holds remain in force. Local-only evidence snapshots must not be published. No credential/config or remote changes are authorized here.

## Next

Rook reconciles owner-card branch/workspace pointers through supported interfaces; Ang owns any future authorized source work. Read the owning task and its latest durable handoff before resumption. Create a checkout only for active work; do not use this note as a release or recovery order.

Original-tip restoration (only if the original name is absent):

    git -C /home/brian/.hermes/hermes-agent branch 'ang/t_2d5377a6-current' 'archive/20261017/pre-reconciliation/ang/t_2d5377a6-current^{}'

Complete old-to-new mapping, initial/final inventories and verification live outside disposable worktrees at `/home/brian/.hermes/profiles/ang/state/branch-reconciliation-20261017/`. Historical references are not rewritten.
