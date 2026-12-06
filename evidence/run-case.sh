#!/usr/bin/env bash
set -euo pipefail
cd /home/brian/hermes-worktrees/viewer-exit-t_e7703994
scratch_probe=/home/brian/.hermes/profiles/ang/cache/scratch/viewer-exit-t_e7703994/lane-write-probe
printf 't_e7703994\n' > "$scratch_probe"
rm "$scratch_probe"
exec env -u __HERMES_ACTIVATED HOME="$PWD/.test-home" HERMES_PYTHON=/home/brian/.hermes/installs/ba15300647e7c229/test-environment/gen-d043a89341e947eca5394af10dad9cd3/venv/bin/python HERMES_TEST_SCRATCH_ROOT=/home/brian/.hermes/profiles/ang/cache/scratch/viewer-exit-t_e7703994 scripts/run_tests.sh "$@" --file-timeout 20 --file-retries 0 -v
