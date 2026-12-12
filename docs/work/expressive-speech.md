# Expressive speech — isolated source candidate

## Ask

Implement Ang's accepted design for task `t_5cfaff71`, run 1688, against
`e55db73863a4a3c866ed5ebdd17b0ca97dca0617`. Authorization:
`20261123-expressive-speech-autonomous-completion` (2026-11-23).
Offline source/mocks only; sole prospective pilot is default-profile built-in
scheduled job `ded454c362a1` (`daily-deliver-morning-brief`). This is not deployment,
activation or acoustic validation. The bounded subscription correction below records
the selected recipient from receipts #5299 and #5362 (2026-11-24).

## Plan

Keep the existing ElevenLabs synthesis, voice, delivery, and visible text. Insert
validated cues into one private normalized chunk after output validation.
No streaming integration or other callers. Missing/invalid/disabled mode is off;
`voice_mode_only` is inert because no distinct trusted runtime signal is verified.
`normal` requires exact built-in `eleven_v3` or `eleven_v4`, no per-call voice
override, and scheduler-owned current default-profile occurrence identity.

Documentation consulted in this checkout:

- `website/docs/user-guide/features/tts.md`: provider configuration and command renderers.
- `website/docs/user-guide/features/voice-mode.md`: configured voices and distinct streaming paths.
- `website/docs/developer-guide/plugins/index.md`: tool overrides, hooks, cron identity.
- `website/docs/developer-guide/tools-runtime.md`: registry dispatch and hook ordering.

Supported command/provider extensions replace the renderer; a tool override needs
activation and duplicates the wrapper. Pre-tool hooks precede normalization,
chunk selection, and output validation; post-tool hooks follow synthesis. None
provides this private insertion seam while retaining the existing renderer and
wrapper. Inspection of `text_to_speech_tool` confirms the seam immediately before
`_synthesize_chunks`; the base regression test exercises this path with mocks.
This is an explicitly scoped missing capability, not a general provider defect.

## State

Default-off subscription schema inside the existing TTS subtree. This synthetic
example records the selected public route and receipt #5362; it does not activate
configuration. No owner configuration or credential contents were read or edited.

```yaml
tts:
  elevenlabs:
    audio_tags:
      mode: disabled
      recipient:
        provider: openai-codex
        endpoint: https://chatgpt.com/backend-api/codex/responses
        model: gpt-6.1-sol
        credential_ref: HERMES_CODEX_OAUTH # native reference label, NOT an env var
        approval_ref: "#5362"
```

The five recipient fields form one immutable request destination. Provider, model,
endpoint and credential reference must match the example exactly; approval metadata
must be nonempty. Extra fields, aliases and alternate endpoints fail before auth.
There is no selectable Chat Completions route, direct API-key route, auxiliary
resolver, model override, priority/Fast setting, retry or fallback destination.

Only an admitted, unexpired eligible call invokes
`hermes_cli.auth_codex.resolve_codex_runtime_credentials(read_only=True,
refresh_if_expiring=False)`. The returned provider must be `openai-codex`, auth mode
`chatgpt`, base URL exactly `https://chatgpt.com/backend-api/codex`, and API-key field
a nonempty string. Foreign URLs are never normalized into eligibility. The native
expiry helper rejects known expired tokens with zero skew. Native request identity
comes from `agent.codex_headers.codex_cloudflare_headers` with that exact base.
There is no `get_secret` or environment-key fallback for annotation.

The native accessor's documented read-only branch avoids refresh, adoption, locks,
store writes and network. Its existing pool fallback can return the first available
stored token; this adapter adds no selection/recovery/switch loop. Tests mock the
accessor entirely; these native guarantees were inspected in source, not exercised
against an auth store. Synchronous credential reads cannot be preempted; the
immediate post-read deadline check prevents an expired read from dispatching.

The candidate uses a fixed eight-second (originally two-second; see the outcome-logging
correction below) monotonic deadline beginning before route,
admission, and credential work. One nonblocking process-wide slot permits zero
queue wait; overload neither reserves a receipt nor dispatches later. Checks
after admission, credentials, receipt creation, and HTTP request construction
immediately before dispatch prevent work that has already expired from sending a request. Async
HTTP receives cancellation on timeout; late output is rejected even when a
transport suppresses cancellation and returns. Running-loop callers remain
unchanged. The synchronous TTS path owns a short-lived event loop and closes it
without joining the DNS executor. Request and cancellation cleanup waits share
the same absolute deadline; there is no background request loop. Pending requests
are cancelled before closure, so a late DNS result cannot resume connect/POST.
Early terminal acceptance also closes suspended stream generators within the same
remaining deadline. Finalizer errors are discarded privately; the final deadline
check follows loop cleanup and admission release. One worker handles the loop's
resolver offloads. The process-wide slot stays held
until their actual executor Futures finish, even when the asyncio waiters were
cancelled. Saturated calls neither queue nor consume an execution receipt.

Only one exact POST is permitted, with transport retries zero, redirects and
environment trust disabled, and normal TLS verification. The request contains
the existing instruction plus one user `input_text` containing only the normalized
script, with `store: false` and `stream: true`. No history, tools, temperature or
token-cap parameters are sent: the native Codex transport omits token caps. Input
reserves 112 characters for eight cues inside the smaller of the provider limit
and 4,096 characters. Aggregate streamed bytes and each event are bounded by
16,384 bytes, including unterminated events.

Incremental SSE accepts fragmented bytes, CRLF and multiline data. Only a
`response.completed` event with completed status, exact `gpt-6.1-sol` model, and
one completed assistant message containing one `output_text` supplies cue JSON.
Reasoning items are ignored; deltas never supply final content. Usage fields are
optional. Refusals, tools, unknown output types, incomplete/error/failed events,
multiple assistant outputs, duplicate keys, nonstandard JSON constants, malformed
JSON, encoded bodies, non-2xx responses and late results fall back to original
synthesis once. A trailing `[DONE]` is tolerated only after completion; it cannot
establish success. Duplicate completions already buffered are rejected. The stream
closes at its terminal boundary without waiting for EOF or reading later chunks;
no claim is made about unconsumed post-terminal bytes.

Cues are sorted unique codepoint offsets, restricted to `curious`, `whispers`,
`sighs`, `laughs`, and `short pause`. Boundaries conservatively allow start/end or
an alphanumeric word start following ASCII whitespace. Insertions preserve all
original codepoints, including literal brackets; they do not rewrite punctuation.
Synthesis failure never triggers a second untagged render.

Exclusive empty receipts live under the **current profile home** at
`cache/audio-tag-attempts/<sha256(owner,job,execution)>`. They contain no script,
secret, model response, or raw identity. A real `O_EXCL` create reserves the
attempt before HTTP dispatch. Existing/unavailable receipts fail closed. A crash,
timeout, malformed result, or failure after reservation consumes the attempt;
there is no expiry, deletion, or automatic retry. Missing credentials and overload
do not consume it. Receipts survive process restart; retention and recovery after
host power/storage loss are not claimed. The cron ledger schema is untouched.

Source-candidate limits, separate from owner metadata:

- The deadline cancels async HTTP and rejects expired dispatch/results. It cannot
  preempt synchronous filesystem/credential/TLS work or synchronous code in a
  cancellation handler. A strict real-time wall-clock bound is **not guaranteed**.
  Async cleanup cannot extend its wait past the remaining budget; exhausted
  cleanup is stopped by loop closure. A resolver that never finishes keeps
  annotation admission closed and may delay interpreter shutdown (standard
  non-daemon executor threads). It cannot resume a request or accumulate more
  resolver offloads. No detached retry is used.
- Conservative boundaries and reserved cue headroom can decline otherwise valid
  scripts. There is no streaming annotation or verified `voice_mode_only` signal.
- Offline mocks establish behavior, not actual protocol compatibility, provider
  latency, ElevenLabs cue interpretation, or acoustic quality.
- Receipt accumulation is intentional until the owner defines retention. Removing
  receipts would remove the corresponding execution's at-most-once protection.

## Outcome logging, author tags and deadline (2026-12-12, t_c409acf6)

The first live pilot (2026-12-12 am-brief) could not show whether cues were inserted.
Each eligible call (gated config plus the scheduled `ded454c362a1` occurrence) now logs
exactly one INFO line from `tools.tts_audio_tags`: `inserted N cues in M ms`, or
`fallback (<reason>) after M ms, request sent|not sent`. Reasons: `running-loop`,
`pre-tagged`, `too-long`, `recipient`, `timeout`, `admission`, `credentials`, `receipt`,
`response`, `parse`, or `error:<ExceptionType>`. The line never carries the script,
cues, response body or credentials. Ineligible TTS calls stay silent.

Author-tagged scripts are skipped before admission, credentials or a receipt: eleven_v3/v4
reads any short bracketed span as a performance tag, so a script containing one already
carries its author's delivery, and added cues could stack on or contradict it (for example,
a `laughs` after the author's own line). The am-brief agent now writes its own cues, so the
inserter only acts on untagged scripts.

The deadline rose from 2s to 8s. The pilot's tool call started 06:35:56.40, its receipt
(written immediately before dispatch) at 06:35:56.55, and synthesis began at 06:36:00.15:
annotation held the call for about 3.6s, past the 2s deadline, so that run could only
fall back. Logged Codex `gpt-6.1-sol` calls (2026-11-23..12-10) with under 20k input and
200 output tokens (n=452) finished in p50 3.5s, p90 6.3s; 12% finished within 2s and 96%
within 8s. The only eligible caller is the scheduled brief, so the longer wait delays
no live conversation. Route, model, recipient and request shape are unchanged.

## Bounded subscription correction (2026-11-24)

The old feature-specific bearer Chat Completions adapter could not use the selected
subscription recipient. This correction changes only `tools/tts_audio_tags.py`,
the three existing audio-tag test files, the new subscription contract test file,
and this document. `tools/tts_tool.py`, auth/provider/auxiliary code, renderer,
voice, scheduler identity and persisted receipt semantics are unchanged.

Additional local documentation/source consulted:

- `website/docs/user-guide/configuration.md`: auxiliary routing, recovery and fallback.
- `hermes_cli/auth_codex.py:590-692`: native read-only credential resolution.
- `agent/codex_headers.py`: official identity/account headers.
- `agent/transports/codex.py:779-789,864-875`: Responses payload and omitted Codex token cap.
- `tests/agent/test_codex_usage_attribution.py`: synthetic trailing `[DONE]` framing.
- `agent/codex_runtime.py`: terminal acceptance need not wait for stream drain.
- Installed HTTPX stream iterators and asyncio async-generator shutdown: early
  terminal acceptance requires bounded finalization before closing the caller loop.

The documented general auxiliary route can recover, retry or switch models; it
cannot meet this adapter's fixed-recipient, single-attempt contract. Renderer
extensions and pre/post-tool hooks still do not own this insertion seam. The
accepted credential-authority ADR is respected: the existing authority is read
without copying grants or adding a refresh owner.

RED first proved the unchanged source never dispatched to the subscription route.
Further RED cases exposed expired request construction dispatch, trailing marker
handling, nonstandard JSON acceptance, suspended stream-generator cleanup, and a
result accepted before cleanup consumed the deadline. All commands, raw runner
logs, exits, UTC timestamps, and before/after source snapshots/hashes are retained
under `.cache/subscription/evidence/`. Final results and the exact patch manifest
are in `.cache/subscription/CODEX-REPORT.md`.

These are synthetic source/transport tests, not live subscription or acoustic
proof. Native accessor calls are mocked. No auth, runtime, profile, activation,
scheduler, board, publication, commit, or review action belongs to this round.
The existing test-only runner overlay remains unchanged for the owner checkpoint.

## Bounded R1 correction (2026-11-24)

The confined real-transport regression reproduced `asyncio.run` waiting in
`Runner.close` beyond the 45-second file limit, after finite synthetic DNS had
released. The ordinary disabled control passed before that stall. R1 replaces
only annotation loop/executor ownership; recipient, schema, provenance, receipts,
public TTS, and renderer behavior are unchanged.

The TTS command-provider docs, plugin pre/post-tool hook contracts, and tool
runtime docs above were rechecked. Those extension points replace synthesis or
surround dispatch; none changes teardown inside the existing annotation call.
The regression runs that intended call through registry dispatch with the real
HTTPX transport and synthetic DNS, so this bounded ownership correction belongs
in the existing annotation module.

New tests cover finite blocked DNS, immediate DNS failure, no socket connection
after late successful resolution, admission retention/recovery, disabled mode,
and bounded cancellation cleanup without logging discarded errors. All raw R1
gates, commands/environments, exits, source snapshots, and before/after hashes
are preserved under `.cache/r1/evidence/`. The first harness failure and both RED
timeouts remain separate from GREEN. No live acceptance, commit, or independent
review belongs to this round; Ang owns the next frozen-checkpoint review and
runner-overlay removal.

## Previous source checkpoints

Final owner correction: a synthetic vendor exception that echoed the tagged
script reproduced a result/log leak (`privacy-red`: three expected failures;
ordinary untagged control passed). Private single-chunk synthesis now carries an
internal error-redaction flag; error text and tracebacks omit vendor content only
when cues were inserted. There is no second synthesis. `privacy-final` exercised
all five focused files on these production bytes: **119 passed, 0 failed**, 46.6
seconds. Ruff passed all changed Python files. This supersedes earlier source
checkpoints and test totals below; the historical raw receipts remain retained.

Initial worker verification completed on 2026-11-23 (America/Los_Angeles): **115 passed,
0 failed**, five files, 47.3 seconds total; longest file 19.34 seconds. No full
suite, installation, activation, real model/synthesis call, or independent
review. Ang will create only a local feature checkpoint for the review handoff.
The installed `mattpocock-skills:tdd` skill was available and read; the
accepted seams supplied authorization without another spec or publication step.
Ang then removed an unnecessary explicit test return and unused lint directive;
no production bytes changed. `owner-final` reran both affected files through the
same managed Codex sandbox and canonical wrapper: **95 passed, 0 failed** in
31.6 seconds. The three unchanged existing TTS files' passing results remain applicable.
Installed Ruff passed the new module and both new test files after correction;
its preview-rule warnings were nonblocking. Exact frozen handoff/report outside
this source tree supersedes the worker's intermediate patch and hash files.

Feature files (runner overlay excluded):

- `tools/tts_audio_tags.py`
- `tools/tts_tool.py` (single-chunk insertion plus private renderer-error redaction)
- `tests/tools/test_tts_audio_tags.py`
- `tests/tools/test_tts_audio_tags_receipts.py`
- `docs/work/expressive-speech.md`

Evidence under ignored `.cache/scratch-evidence/`:

| Run | Result | Purpose |
| --- | --- | --- |
| `red-01` | exit 1; one expected failure | Base synthesizes original instead of private annotated copy |
| `green-01` | exit 0; 1 passed | Registry/context/HTTP/synthesis integration |
| `contracts-02` | exit 0; 70 passed | Eligibility, metadata, response validation, once-only fallback |
| `boundary-03` | exit 0; 93 passed | Deadlines, cancellation, overload, fidelity, real process receipts |
| `red-04` | exit 1; 13 passed, 1 expected failure | Duplicate JSON keys previously accepted |
| `green-final` | exit 0; 115 passed | Strict JSON fix plus all new and smallest relevant existing suites |

Each prefix has raw `.log`, exact `.command`, numeric `.exit`, and tested
`.sha256` files. `runner-before.sha256` captures the supplied overlay; final
comparison confirms both runner files unchanged. `candidate.patch` contains only
the five feature files; `candidate.sha256` records the final handoff contents.
Documentation was updated after the final test run; source/tests were not.

Final runner arguments (the `.command` file also records every exact environment
value and the approved installed interpreter):

```sh
bash scripts/run_tests.sh -j 1 --file-retries 0 --file-timeout 45 \
  tests/tools/test_tts_audio_tags.py \
  tests/tools/test_tts_audio_tags_receipts.py \
  tests/tools/test_tts_max_text_length.py \
  tests/tools/test_tts_long_form_chunking.py \
  tests/tools/test_tts_failure_preserves_existing.py
```

Every invocation used `env -i`, `PATH=/usr/bin:/bin`, separate disposable HOME,
HERMES_HOME, HERMES_RUNTIME_DIR and TMPDIR children under worktree scratch,
`__HERMES_TESTS_REEXEC=1`, `PYTHON_CPU_COUNT=2`, and a worktree-confined
`HERMES_TEST_SCRATCH_ROOT`. Scratch preflight passed; no native sandbox denial,
missing import, or bootstrap attempt was reported. Repository-wide lint/tool
provisioning was not run under this confined runner-only authorization.

Ang owns final reconciliation and native same-card review, including removal of
the test-only runner overlay. The synchronous return-time limitation above remains
for that reconciliation. R1 corrects DNS executor shutdown separately.
The subscription correction above supersedes the earlier recipient/protocol
metadata gap. Deployment, credentials, activation, acoustics, and receipt
retention policy remain outside this coding round.
