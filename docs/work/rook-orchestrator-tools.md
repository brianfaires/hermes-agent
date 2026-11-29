# Ask

Expose current Kanban controller operations and narrow context reads so a controller
can operate without terminal, file, or code execution tools. Controllers run in native
non-worker conversations; dispatcher workers retain their existing lifecycle fences.

# Plan

- Wrap existing edit, assign, promote, archive, subscription, specify, and diagnostic kernels.
- Allow omitted/null assignees on controller requests; keep worker assignees required.
- Add default-off `context_read` with operator-named complete documents and profile-local
  byte-paged spill archives. Preserve fixed conversation tool selection.
- Verify through registry dispatch against disposable homes and boards.

Extension evidence: `website/docs/developer-guide/adding-tools.md` and
`tools-runtime.md` document registry discovery and named toolsets;
`website/docs/user-guide/features/kanban.md` documents the existing board operations.
The current tool schemas omit these operations and require an assignee on every
creation. Shell-based skills cannot serve a controller without terminal access.
The approved built-in extension wraps those kernels without changing dispatch policy.
Existing file primitives follow directory symlinks or require a previously qualified
directory; narrow readers require a complete pinned directory walk instead.

# State

As of 2026-11-28, implementation and review corrections are committed on the
feature branch. Complete context reads survive both budget stages, result backfill
uses existing redactors, and secure reads pin real path components without opening
`/`. Symlink and ordinary-directory swaps preserve the original inode.

At source checkpoint `679308c267b`, the canonical runner completed 21 focused
files: 307 passed, 0 failed, 1 host-specific skip. All 14 repository checks passed.
Independent Standards and Spec review findings are closed by affected-behavior
re-review. The final regression run used a same-commit disposable clone with
external task scratch; no safety guards were bypassed. No live configuration,
deployment or normal-day acceptance has occurred.

# Next

As of 2026-11-29, CI exposed one contract mismatch: the active shared-metrics
v4 schema omitted the new `context_read` toolset and nine built-in tool names.
Added those enums without changing legacy schemas or runtime metrics policy;
the unchanged contract test reproduces both mismatches. The feature branch was
rebased onto current main `234078656f1`; publication retains prior remote ancestry
so no published ref rewrite is required.

Finish focused schema and integration verification, exact-head PR CI,
squash-merge to main and deploy with the release kit.
Ops then maps approved documents, enables replacement tools and removes broad
toolsets only after four-surface smoke checks, followed by a normal-day pilot.
Rollback: revert the source PR and have Ops restore the prior tool selection.
