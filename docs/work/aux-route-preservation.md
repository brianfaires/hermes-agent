# Aux-route source preservation (2026-12-05)

## Ask
Preserve unfinished source without integration for operations/t_32ad4f85 checkout cleanup. Original feature: t_bfbae341; successor request: t_16b4cfc2.

## Plan
- Preserve the existing two-runner prerequisite as a quarantine/WIP checkpoint.
- Preserve fixture and diagnostic evidence externally; never publish raw evidence with source.
- Retire the unused checkout only after verified remote source custody and quiescence.

## State
This is NOT approved implementation, a passing feature candidate, shipment, or incident closure. The runner edits predate this cleanup and are retained with unresolved provenance/acceptance. Existing feature commit 3b6abc8d18b9969dec459361e1ed4b1448ac907a is unchanged below this checkpoint. No test or refused diagnostic was rerun for cleanup. Private fixture/evidence bytes remain outside source history in the restricted custody archive under Documents/Hermes/branch-worktree-cleanup-2026-12-04/custody/aux-wip/.

## Next
Ang/controller must re-evaluate value, placement, reproduction and independent review before using this source. The managed-executor self-pipe refusal is not cleared by preservation. Feature continuation and any integration remain separately gated.
