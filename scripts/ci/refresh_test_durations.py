#!/usr/bin/env python3
"""Rebuild scripts/ci/test_durations.json from a finished fork CI run's headless slice logs.

The headless CI job copies this file into place so ``run_tests.sh --slice`` balances its
slices by per-file duration (LPT) instead of by file count. Refresh it when slice times
drift apart (new slow tests land with the 2 s default):

    scripts/ci/refresh_test_durations.py <run-id>
"""
import json
import re
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).with_name("test_durations.json")
REPO = "brianfaires/hermes-agent"
RESULT = re.compile(r"[✓✗] (tests/\S+\.py) \([^)]*?([0-9.]+)s\)")


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main(run_id: str) -> None:
    jobs = json.loads(_gh("run", "view", run_id, "-R", REPO, "--json", "jobs"))["jobs"]
    durations = {}
    for job in jobs:
        if job["name"].startswith("Headless Ubuntu tests"):
            log = _gh("run", "view", run_id, "-R", REPO, "--log", "--job", str(job["databaseId"]))
            for match in RESULT.finditer(log):
                durations[match.group(1)] = round(float(match.group(2)), 1)
    if not durations:
        sys.exit(f"no per-file durations in run {run_id}")
    rows = ",\n".join(f"{json.dumps(path)}:{seconds}" for path, seconds in sorted(durations.items()))
    OUT.write_text("{\n" + rows + "\n}\n", encoding="utf-8")
    print(f"{len(durations)} files -> {OUT}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
