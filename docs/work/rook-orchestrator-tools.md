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

Implementation is uncommitted. All 51 new feature tests passed through the canonical
runner. Focused existing regressions are incomplete: the live-system guard rejected
a temporary Git fixture, and the home-I/O guard rejected notifier tests probing
canonical-checkout state. The regression run was interrupted at that boundary;
no guards were bypassed. Source lint, compilation, and whitespace checks passed;
the full repository check was not run. No profile configuration, deployment, or
live acceptance occurred.

# Next

Ang must resolve the regression test environment within the approved boundary and
finish existing-regression and repository-check validation before acceptance.
Ang owns checkpoint commit, independent review, CI and acceptance. Ops owns later
tool selection and document mapping, then pilot verification. Rollback: revert the
source change and restore the prior tool selection through Ops.
