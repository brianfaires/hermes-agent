## Qualified TTS attachment speech fix — release record, DO NOT MERGE

Suppress attachment delivery markers/standalone paths/local filename Markdown labels only in the speech copy. Preserve ordinary filename discussion, descriptive links, streaming original-line context and attachment extraction/delivery.

Existing independently qualified source: 0e27b9cf2aefa798fd3e7c13dfdab830a469f6f9, source tree 325bf536197d9113f6ce231d9194c071f90dfc2f. Conflict-free exact-patch integration onto current main/staging 67bb76211b5e383150c53e289af1cf3091763b65: a1a9b6cad557e001456bd292de85493fc31641f2, tree 8bceabfa6c73bcd12330f37f117cbf237a10350a. Patch SHA256 unchanged: aff564da96e89683663050218db28badc0b81e8e62b607f3f003c0b9dc4fac28. No implementation changes or duplicated source review.

Exact integrated candidate affected gate: scripts/run_tests.sh across 14 TTS/media/gateway/web-speech files, --file-retries 0 -j 4: 129 passed, 0 failed, 3 numpy-dependency skips; existing installed dependencies only, isolated source/test homes. Independent source review PASS retained in engineering/t_749ee6de. Source-only delta: no dependencies, schema/config/data/service-definition changes.

Release authority: Brian's 2026-10-03 scoped approval, expiry 2026-10-04T09:08:04Z; release owner Ang, engineering/t_e295ef27. Hosted exact-SHA staging CI, independent canonical staging activation, live Hermes acceptance and conditional exact-SHA main promotion remain required. No deployed/acoustic acceptance claimed by this PR. Main remains unchanged at preparation.

This separate review head protects persistent staging from GitHub auto-delete. Do not use a hosted merge/squash/rebase button; approved main promotion must fast-forward to the exact live-verified staging SHA.
