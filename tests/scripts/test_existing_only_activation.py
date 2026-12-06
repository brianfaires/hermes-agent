"""Native shell helpers forward strict composition and refuse implicit setup."""
import os
from pathlib import Path
import subprocess

import pytest

HELPER = Path(__file__).resolve().parents[2] / "scripts" / "_activation.sh"
pytestmark = pytest.mark.platforms("posix")


def test_compose_forwards_policy_and_discards_failed_exports(tmp_path):
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >&2\nprintf "export PARTIAL=yes\\n"\nexit 1\n')
    python.chmod(0o755)
    result = subprocess.run(["bash", "-c", '. "$1"; hermes_compose_env "$2" sh --existing-only',
                             "bash", str(HELPER), str(tmp_path)], capture_output=True, text=True,
                            timeout=10, check=False)
    assert result.returncode == 1
    assert "--existing-only" in result.stderr and "-B" in result.stderr
    assert result.stdout == ""


def test_inherited_policy_refuses_sync_before_setup(tmp_path):
    marker = tmp_path / "unexpected-setup"
    (tmp_path / "setup-hermes.sh").write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    env = dict(os.environ, __HERMES_EXISTING_ONLY="1")
    env.pop("__HERMES_ACTIVATED", None)
    for call in ('hermes_sync "$2"', 'hermes_ensure_env "$2"'):
        result = subprocess.run(["bash", "-c", '. "$1"; ' + call, "bash", str(HELPER), str(tmp_path)],
                                env=env, capture_output=True, text=True, timeout=10, check=False)
        assert result.returncode == 1
        assert "existing-only" in result.stderr
        assert not marker.exists()
