# recent-completions-t_c49f65db

## Ask
- Outcome and scope: Native `kanban_list` read path for Rook's strict read-only daily summary — enumerate all current done-card completions in a supplied `[since,until)` Unix-second interval with bounded pages, deterministic order, explicit truncation, and keyset pagination that cannot silently omit. Preserve legacy clients, admission, board scope, redaction, and 200-row cap. No raised cap, no schema migration, no Rook config/cron changes.
- Origin: t_c49f65db (prerequisite repair for Ops acceptance t_890eefbe / feature t_c240272b); Brian-approved 2026-11-14 Rook native-Kanban rollout authority.

## Plan
- [x] Interval + cursor params on existing `kanban_list`
- [x] `connect_readonly` + query helper; no init/migrate/recompute
- [x] Focused tests (masking, pagination ties, zero mutation, admission)
- [ ] Independent review + PR CI
- [ ] Squash-merge + `ship-main` + LIVE readback on operations board
- [ ] Hand back to Ops on t_890eefbe (do not claim day proof)

## State
- As of: 2026-11-30
- Implemented: `tools/kanban_recent_completions.py`, `connect_readonly`, schema/docs wiring
- Verified: `scripts/run_tests.sh tests/tools/test_kanban_recent_completions.py` → 31 passed; unknown-args suite 3 passed; launcher unchanged
- Outstanding: independent review, PR/CI, release, live interval oracle on operations board
- Source completion: complete pending review/ship
- Deployment: not deployed

## Next
- Action or blocker: freeze candidate, independent review, ordinary PR release
- Owner: ang
