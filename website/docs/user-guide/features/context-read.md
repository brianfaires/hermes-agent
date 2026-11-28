---
title: "Narrow context reads"
description: "Operator-named documents and active-profile persisted tool results"
---

# Narrow context reads

The `context_read` toolset is off by default. Enable it through `hermes tools` for
each intended platform. It works without the terminal, file, or code execution
toolsets, including CLI, Telegram, Discord, and cron selections.

Operators configure an allowlist in the profile's `config.yaml`:

```yaml
context_read:
  documents:
    project-guide: /srv/project/guide.md
    decisions: /srv/project/decisions.md
```

The only format is a mapping from names to absolute file paths. There are no
default documents. `read_named_context()` lists names without exposing paths;
`read_named_context(name="project-guide")` returns the complete UTF-8 document.
Documents must fit within 64 KiB of UTF-8 bytes. Larger documents fail with a
request for the operator to split them into separately named documents. There is
no document pagination, browsing, URL fetching, or write API.

`read_spillover(result_id="call_example.txt", offset_bytes=0, max_bytes=4096)`
reads a persisted tool result from the active profile's spill archive. Use the
exact `.txt` basename shown in the result's recovery footer. Continue at
`next_offset_bytes` until `eof` is true. Offsets must fall on UTF-8 boundaries.
`max_bytes` defaults to 4096 and accepts 1–16384. A request too small to fit the
next character fails; use at least 4 bytes. A page can be shorter to stay within
the 12,000-byte serialized response cap. Missing archives return recovery advice:
inspect current state before retrying an operation that may already have run.

Both readers resolve the active profile at call time. Spill access is
profile-wide, not session-exclusive. They pin each directory while opening,
reject symlinks throughout the path, and accept regular files only. Platforms
without secure directory-relative, no-follow opening fail closed. Named documents
can live outside the profile only when explicitly mapped by the operator; spill
reads never accept a path or another profile selector.

Persisted results retain their legacy file path and recovery instructions. When
a canonical host archive exists, the footer also gives conditional
`read_spillover` guidance. A sandbox-only archive does not advertise the host
reader. Existing conversation tool selections stay fixed; enablement takes
effect when the next session builds its tools.
