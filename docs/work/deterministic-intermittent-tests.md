# Deterministic intermittent tests

## Ask
Fix the pre-drain wake and CI-worker owner-roundtrip intermittent tests on card `t_2a62c8b6`. One PR, 50 retry-free local repetitions per named case, default CI and ordinary release.

## Plan
- [x] Diagnose and repair the Kanban test's wall-clock assumption.
- [ ] Verify gateway restart-race hypothesis through the real lifecycle and fix the appropriate layer.
- [ ] Complete 50 consecutive local runs of both named cases.
- [ ] Independent review, default CI, squash merge, ship-main.

## State
2026-11-29: partial checkpoint, not release ready. Kanban continuation already uses event IDs; later-second owner handoffs have independent authority. Pin the finalization test's clock and explicitly cover same/later-second handoffs before/after resume. Bounded Codex run reports 61 focused passes, no retries. No production changes.

Gateway hypothesis remains unverified: test initializes a successor while old authority work is still active, unlike shutdown's `settle_gateway_runtime` boundary. Gateway tests stall before admission because the restricted execution environment rejects asyncio self-pipe writes (`PermissionError: [Errno 1] Operation not permitted`). No gateway edits retained. Repetition, final review, CI and release are pending.

## Next
Ang resumes this branch on the same card after the gateway test runtime permits ordinary asyncio socketpair/self-pipe signaling. No unsandboxed retry, safety weakening, live source or launcher changes are authorized by this note. Full diagnostics and provenance are on the card attachment; the hypothesis is not a proven product/test classification.
