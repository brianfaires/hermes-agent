# Bounded Desktop staged-regression correction

2026-11-28. Implementation only; uncommitted for Ang and independent same-card review.

## Identity and boundary

- C: `46258b5c1c7469fdaed9307443d0b202ead396c6`, tree `29e3aba58784dc66d8951435b186ff28a9b2a609`.
- G: `03d3d0f585c8920d8ef0d977680ee1c1c1d6cff0`, tree `a77a4462213b971574becb7eaaaa2e7abf7822c6`.
- The immutable G snapshot's `committed-reply.ts` matches that Git object's SHA256: `e6edd30c8b0dba2b840a05864bf52b16c91013ef6142c01c9cb12d779911f4d7`. G was not edited.
- Original supplied evidence: `resumed-2014/C-real-seam.log` fails expected 1 / actual -1; `G-real-seam.log` passes the identical direct seam. C failure was reproduced locally before editing.
- No scheduler/CI continuation changes, installs, builds, lifecycle, publication, commits, board actions, or shared dependency/cache edits.

## Cause and correction

The staged change in `632e3f27849647b119c04b27bdb36c168e8cb8e1` added a structural guard using paint equality. `chatPartsEquivalent` compares timeline timestamps and completion times, so a valid stored/wire clock difference prevents replacement of an otherwise identical committed reply.

`committed-reply.ts` now compares committed part content separately. For tools only, it ignores the two timeline clocks and normalizes the builders' absent/empty result metadata and default result tool name. All remaining fields, including structured arguments, actual results, error flags, clarify binding, and nested data, must agree. JSON comparison is conservative about nested key order: uncertainty retains both rows. Paint comparison is unchanged; start/end time changes still invalidate it. Existing prompt occurrence guards, exact answer text, stored-tail protection, and plain reply pairing remain intact.

## Source trace and supported usage

Consulted `apps/desktop/AGENTS.md`, `apps/desktop/src/AGENTS.md`, `apps/desktop/ENGINEERING.md` (identity and backend authority), and the runtime isolation reference required by the correction brief. No relevant shared ADR conflict identified.

- `lib/chat-messages/hydration.ts`: `toChatMessages` passes the assistant row timestamp to `toolPartFromStoredCall`, applies stored tool results, and folds the tool turn. Only text parts receive `sourceRowId`.
- `lib/chat-messages/tool-parts.ts`: `toolPartFromStoredCall` stamps stored start time; `applyStoredToolResultToParts` stamps the tool-result row time, result name and metadata. `upsertToolPart` retains the first event's start time and stamps completion with `occurredAt`; empty wire metadata is `{}` while history metadata is absent.
- `use-message-stream/gateway-event/index.ts`: finite event timestamp wins, otherwise `Date.now()/1000`; `use-message-stream/index.ts` passes this to `upsertToolPart`.
- `use-session-actions/utils.ts`: `overlayConcurrentMessageChanges` uses `pageReplyCommittingLiveRow` to choose replacement rather than appending the live row beside history.

This occurs through the intended history and streaming paths. No extension/configuration setting changes this internal comparison. The correction is confined to that staged renderer guard; changing the event clocks or globally weakening paint equality would alter supported behavior.

The direct fixture models these actual shapes with row times 2/3 and receipt times 2.125/3.25. It is not captured hosted A7 input, and the direct test does not execute hydration or the overlay. Importing the actual builders was attempted and failed collection at the same missing framework dependency; no substitute was introduced.

## Validation and limits

Evidence and exact commands: `.cache/post-ci-desktop/correction-report.md` and `correction-*.log`.

- Original direct seam: real behavioral RED on C.
- Source-derived fixture: real RED then GREEN.
- Final focused controls on unmodified C: 11 failed, 13 passed. Corrected source restored immediately afterward.
- Final direct run: **32 tests passed across 3 files** (24 committed identity controls plus 8 existing parts tests).
- Controls cover clocks, tool identity/name/arguments, result content/presence, errors, clarify binding, result metadata, other/nested content, durable and optimistic prompt occurrences, short live tails, and existing plain reply pairing.
- Full-overlay candidate `committed-reply-timing.test.ts` predates this correction and remains unchanged. It and the existing committed-reply/tool-overlay suites fail collection at `@assistant-ui/core/internal`: no behavioral result.
- No local full UI/overlay or hosted qualification is claimed. Hosted A7 duplicate-render status remains UNKNOWN. Full suite, build and typecheck were not run under the bounded no-install/no-build contract.
