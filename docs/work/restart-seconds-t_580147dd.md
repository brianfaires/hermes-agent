# /restart [seconds]

## Ask
Operations card `t_580147dd`: implement a per-request restart drain budget, immediate zero, durable conversation resume and interrupted cron retry; merge a PR to staging and deploy through the release kit. Brian approval is recorded on the card.

## Plan
- [ ] Implement argument parsing and one explicit monotonic grace budget.
- [ ] Cover warnings/checkpoint steering, zero, resume markers and cron boot retry.
- [ ] Run focused tests and independent review; publish/merge staging PR.
- [ ] Qualify exact staging CI and release/live behavior.

## State
2026-11-14: preparation only. Base `c228e9621b1f2aa69a5d41b3102582eaca1a3795`. A draft argument-contract test is preserved; no production code changed. No tests collected: sandboxed canonical runner exited 1 with `OSError(30, 'Read-only file system')`. The runner's `_runner_scratch_root` chooses `/var/tmp/hermes-pytest-<uid>` on Linux regardless of TMPDIR; the coding sandbox does not permit that write. No RED/GREEN, review, PR, integration or release claim.

## Next
Ang resumes after the canonical runner can use an approved writable test scratch root inside the sandbox. Do not disable the sandbox, grant production paths, alter global launchers, or bypass the canonical test runner. Card evidence contains the failed runner output and implementation brief. Original feature scope remains approved; test-infrastructure repair is a separate prerequisite, not silently included here.
