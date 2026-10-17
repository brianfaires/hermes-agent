# TTS attachment-speech release evidence and held acceptance

## Ask

Preserve the original outcome and scope tracked by engineering/t_e295ef27.
This note is metadata maintenance under engineering/t_08c0dd35, not permission to resume product work.

## Plan

- [x] Identify original source and current lifecycle evidence.
- [x] Preserve the original tip under an annotated local recovery tag.
- [ ] Before any product resumption, reconcile current source, owner, task holds and valid review evidence.
- [ ] Qualify the exact new integration composition and any remaining acceptance through the owning task.

## State

As of 2026-10-17T13:40:24-07:00.

- Classification: held release ledger; local-only evidence snapshot.
- Original branch: `wt/t_e295ef27`.
- Original tip: `6d00b50d51200cd29e2510a93f015a2a0585a8a9`.
- Original recovery tag: `archive/20261017/pre-reconciliation/wt/t_e295ef27` (local only; peels to original tip).
- Intended current branch: `ang/tts-attachment-speech/t_e295ef27`.
- Evidence: engineering/t_e295ef27 comments354,625,723; main log contains a1a9b6cad5.
- Disposition rationale: Original source parent a1a9b6cad5 is integrated; branch snapshot retains local release evidence and open acceptance/incident constraints. Add note without publishing or claiming a new source candidate.
- This child adds only this branch note. Original feature, test and evidence bytes are unchanged.
- Source state and deployment are separate: this maintenance performs no integration, deployment, restart, feature testing or live acceptance. Prior review/CI belongs to its recorded original SHA; it does not qualify this documentation child as an exact-SHA release candidate.
- Existing manual, incident, privacy and release holds remain in force. Local-only evidence snapshots must not be published. No credential/config or remote changes are authorized here.

## Next

Rook reconciles owner-card branch/workspace pointers through supported interfaces; Ang owns any future authorized source work. Read the owning task and its latest durable handoff before resumption. Create a checkout only for active work; do not use this note as a release or recovery order.

Original-tip restoration (only if the original name is absent):

    git -C /home/brian/.hermes/hermes-agent branch 'wt/t_e295ef27' 'archive/20261017/pre-reconciliation/wt/t_e295ef27^{}'

Complete old-to-new mapping, initial/final inventories and verification live outside disposable worktrees at `/home/brian/.hermes/profiles/ang/state/branch-reconciliation-20261017/`. Historical references are not rewritten.
