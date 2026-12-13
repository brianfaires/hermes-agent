# Catalog platform recommendation intent

## Ask
Correct unsolicited missing-plugin recommendations when only generic credentials exist.
Card: `t_6b5daa46`. Scope is startup eligibility/notices and regression tests, not installs,
configuration changes, lifecycle operations, or a persistent suppression mechanism.

## Plan
- [x] Verify current main retains the defect; contrast the original symptom before changes.
- [x] Require per-home explicit selection for non-default entries; preserve default recovery.
- [x] Reuse installer compatibility verdicts before recommending or installing.
- [ ] Independent review, exact-head hosted CI, PR publication/merge.
- [ ] Separately authorized activation and live verification.

## State
As of 2026-12-06 UTC: 44 nearest-suite cases and 4 catalog integration cases pass. Native
pre-commit stopped publication because the checkout's dev environment is missing/stale and
`HERMES_NO_SYNC` forbids setup. No guard bypass or commit retry was attempted. Independent
review identified an explicit-default notice gap; eight discriminating RED cases reproduced it,
and the correction keeps notice eligibility separate from credential-based unattended installs.
Implementation exercises the recovery entrypoint with isolated homes,
fake credentials, stubbed catalogs/installers/reporters, simulated catalog OS inputs, boot,
repeat, process-state reset and rescan. Generic tokens alone are not optional-plugin intent.
Compatible selections get a missing-plugin command; incompatible selections get the existing
OS/version explanation without installation advice. Existing disabled, installed, removed,
left-core and served-credential suppression remains. No live symptom-resolution claim.
Evidence is outside this checkout under `/home/brian/Documents/Hermes/athena-fix-t_6b5daa46/`.

## Next
Ang owns review, exact-head CI and publication on this same card. Activation is excluded by
this task's grant: do not restart, stop or invoke release lifecycle. Preserve this owned
checkout and branch pending qualified publication and a controller activation handoff.
