"""Recovery footers follow canonical archives through aggregate and remote storage."""
import json
from pathlib import Path
import subprocess

import pytest

from tools.budget_config import BudgetConfig
from tools.registry import discover_builtin_tools, registry
from tools.tool_result_storage import (
    enforce_turn_budget, extract_persisted_path, get_spillover_dir, maybe_persist_tool_result,
)

pytestmark = pytest.mark.platforms("posix")


@pytest.mark.parametrize("multimodal", [False, True])
def test_aggregate_spills_keep_narrow_recovery_and_legacy_marker(tmp_path, multimodal):
    discover_builtin_tools()
    content = "hello 🦉 " * 3000
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,fixture"}}
    parts = [{"type": "text", "text": content}, image]
    messages = [{"role": "tool", "tool_call_id": "aggregate", "content": parts if multimodal else content}]
    result = enforce_turn_budget(messages, config=BudgetConfig(turn_budget=2000))[0]["content"]
    if multimodal:
        assert result[1] == image
        result = result[0]["text"]
    assert "If read_spillover is available" in result
    assert "read_file" in result
    leaf = Path(extract_persisted_path(result))
    assert leaf.read_text(encoding="utf-8") == content
    page = json.loads(registry.dispatch("read_spillover", {"result_id": leaf.name}))
    assert "error" not in page, page
    assert content.startswith(page["content"]) and not page["eof"]


@pytest.mark.parametrize("host_archive", [False, True])
def test_remote_footer_only_advertises_host_reader_when_host_archive_exists(tmp_path, host_archive):
    # A small local transport stands in for the remote backend, with real shell
    # writes restricted to this fixture's directory.
    class Sandbox:
        uses_host_filesystem = False

        def get_temp_dir(self):
            return str(tmp_path / "sandbox")

        def execute(self, command, timeout=None, stdin_data=None, **kwargs):
            if command.startswith("test -r "):
                return {"returncode": 1, "output": ""}  # No host mount on this backend.
            proc = subprocess.run(["bash", "-c", command], input=stdin_data or "", text=True,
                                  capture_output=True, timeout=timeout, check=False)
            return {"returncode": proc.returncode, "output": proc.stdout + proc.stderr}

    if not host_archive:
        spill = get_spillover_dir()
        spill.parent.mkdir(parents=True, exist_ok=True)
        spill.write_text("fixture makes host archive directory unavailable")
    content = "remote result " * 2000
    result = maybe_persist_tool_result(content, "fixture", "remote", env=Sandbox(), threshold=100)
    assert ("If read_spillover is available" in result) is host_archive
    assert "read_file" in result
    assert Path(extract_persisted_path(result)).read_text() == content
