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

Candidate implementation is committed at `6f3796206ef`; corrections remain
uncommitted on that unchanged HEAD. Complete context reads now survive both budget
stages, Kanban result backfill uses existing redactors, and secure reads pin real
path components without opening `/`. Ordinary-directory swaps are also covered.
On 2026-11-28 all correction tests passed after reproducing each defect RED.
The final focused run passed 121 tests; one existing storage housekeeping test hit
HomeIOguard on canonical `.git` state. Work stopped without retry or bypass.
Targeted lint and whitespace checks passed. No live configuration or deployment.

# Next

Ang must finish acceptance of the canonical-checkout-dependent storage regression
in the approved validation environment. See task artifacts `correction-evidence.md`,
`correction-commands.log`, and `correction-final-regressions.log` for evidence.
Ang owns checkpoint commit, independent review, CI and acceptance. Ops owns later
tool selection and document mapping, then pilot verification. Rollback: revert the
source change and restore the prior tool selection through Ops.
