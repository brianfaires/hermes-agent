"""Narrow readers through real discovery, config, profile scope and registry dispatch."""
import json
import os
from pathlib import Path

import pytest

from hermes_cli.config import save_config
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tools.registry import discover_builtin_tools, registry

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def reader(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    discover_builtin_tools()
    return tmp_path


def call(tool, **args):
    return json.loads(registry.dispatch(tool, args))


def test_named_documents_are_complete_and_resolve_the_calling_profile(reader):
    for profile, content in (("alpha", "first π"), ("beta", "second 🦉"), ("alpha", "first π")):
        token = set_hermes_home_override(reader / profile)
        try:
            document = reader / f"{profile}.md"
            document.write_text(content, encoding="utf-8")
            save_config({"context_read": {"documents": {"guide": str(document)}}})
            names = call("read_named_context")
            assert names.get("names") == ["guide"], names
            assert str(reader) not in json.dumps(names)
            result = call("read_named_context", name="guide")
            assert result.get("content") == content, result
            assert "error" in call("read_named_context", name=str(document))
            assert "error" in call("read_named_context", name="guide", offset_bytes=0)
        finally:
            reset_hermes_home_override(token)


def test_spilled_single_line_json_is_recovered_in_bounded_utf8_pages(reader):
    from tools.tool_result_storage import extract_persisted_path, maybe_persist_tool_result
    original = json.dumps({"items": "aπ🦉\"\n" * 20000}, ensure_ascii=False)
    stored = maybe_persist_tool_result(original, "fixture", "call_fixture", threshold=100)
    path = Path(extract_persisted_path(stored))
    assert "If read_spillover is available" in stored
    assert path.name in stored
    offset, chunks = 0, []
    while True:
        page = call("read_spillover", result_id=path.name, offset_bytes=offset, max_bytes=4096)
        assert "error" not in page, page
        content = page["content"]
        assert len(content.encode("utf-8")) <= 4096
        assert len(json.dumps(page, ensure_ascii=False).encode("utf-8")) <= 26000
        chunks.append(content)
        assert page["next_offset_bytes"] == offset + len(content.encode("utf-8"))
        if page["eof"]:
            break
        assert page["next_offset_bytes"] > offset
        offset = page["next_offset_bytes"]
    # v0.23.5 saves a single-line JSON result in pageable form (#90426); pages rebuild that file exactly.
    assert "".join(chunks) == path.read_text(encoding="utf-8")
    assert "aπ🦉\"\n" * 20000 in "".join(chunks)
    token = set_hermes_home_override(reader / "other")
    try:
        assert "error" in call("read_spillover", result_id=path.name)
    finally:
        reset_hermes_home_override(token)


@pytest.mark.parametrize("kind", ["leaf-link", "parent-link", "fifo", "directory"])
def test_readers_reject_symlinks_and_special_files(reader, kind):
    from tools.tool_result_storage import get_spillover_dir
    root = get_spillover_dir()
    root.mkdir(parents=True)
    outside = reader / "outside"
    outside.mkdir()
    (outside / "item.txt").write_text("not authorized")
    leaf = root / "item.txt"
    if kind == "leaf-link":
        leaf.symlink_to(outside / "item.txt")
    elif kind == "parent-link":
        root.rmdir()
        root.symlink_to(outside, target_is_directory=True)
    elif kind == "fifo":
        os.mkfifo(leaf)
    else:
        leaf.mkdir()
    save_config({"context_read": {"documents": {"guide": str(leaf)}}})
    assert "error" in call("read_named_context", name="guide")
    assert "error" in call("read_spillover", result_id="item.txt")


@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_directory_swap_cannot_redirect_a_named_read(reader, monkeypatch, replacement):
    trusted, moved, outside = (reader / name for name in ("trusted", "moved", "outside"))
    trusted.mkdir()
    outside.mkdir()
    (trusted / "guide.txt").write_text("authorized")
    (outside / "guide.txt").write_text("outside content")
    save_config({"context_read": {"documents": {"guide": str(trusted / "guide.txt")}}})
    guarded_open = os.open

    def swap_after_open(path, flags, *args, **kwargs):
        fd = guarded_open(path, flags, *args, **kwargs)
        if path == "trusted":
            trusted.rename(moved)
            if replacement == "symlink":
                trusted.symlink_to(outside, target_is_directory=True)
            else:
                outside.rename(trusted)
        return fd

    monkeypatch.setattr(os, "open", swap_after_open)
    result = call("read_named_context", name="guide")
    assert result.get("content") == "authorized", result


def test_readers_work_when_filesystem_root_cannot_be_opened(reader, monkeypatch):
    from tools.tool_result_storage import get_spillover_dir
    root = get_spillover_dir()
    root.mkdir(parents=True)
    leaf = root / "item.txt"
    leaf.write_text("authorized")
    save_config({"context_read": {"documents": {"guide": str(leaf)}}})
    guarded_open = os.open

    def deny_root(path, flags, *args, **kwargs):
        if os.fspath(path) == leaf.anchor:
            raise PermissionError("filesystem root cannot be opened")
        return guarded_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_root)
    for tool, args in (("read_named_context", {"name": "guide"}),
                       ("read_spillover", {"result_id": leaf.name})):
        result = call(tool, **args)
        assert result.get("content") == "authorized", result


@pytest.mark.parametrize("path", ["/", "/home/../guide.txt"])
def test_named_documents_reject_root_and_traversal(reader, path):
    save_config({"context_read": {"documents": {"guide": path}}})
    result = call("read_named_context", name="guide")
    assert "absolute path without traversal" in result.get("error", ""), result


def test_document_cap_is_bytes_and_never_returns_a_partial_document(reader):
    doc = reader / "guide.txt"
    save_config({"context_read": {"documents": {"guide": str(doc)}}})
    doc.write_text("π" * 32768, encoding="utf-8")
    assert call("read_named_context", name="guide")["content"] == "π" * 32768
    doc.write_text("π" * 32769, encoding="utf-8")
    result = call("read_named_context", name="guide")
    assert "split" in result["error"] and "content" not in result


@pytest.mark.parametrize("result_id", ["../other.txt", "/other.txt", "dir/file.txt", "dir\\file.txt",
                                      "a.json", ".txt", "a.txt\x00", "a.txt/../b.txt"])
def test_spill_ids_cannot_be_paths(reader, result_id):
    assert "error" in call("read_spillover", result_id=result_id)


@pytest.mark.parametrize("args", [{"offset_bytes": -1}, {"offset_bytes": True},
                                  {"offset_bytes": 1}, {"offset_bytes": 99},
                                  {"max_bytes": 0}, {"max_bytes": 16385},
                                  {"max_bytes": "4"}, {"path": "other.txt"}])
def test_spill_rejects_invalid_ranges_and_unknown_arguments(reader, args):
    from tools.tool_result_storage import get_spillover_dir
    root = get_spillover_dir()
    root.mkdir(parents=True)
    (root / "item.txt").write_text("🦉done", encoding="utf-8")
    assert "error" in call("read_spillover", result_id="item.txt", **args)


def test_spill_utf8_offsets_eof_expiry_and_serialized_bound(reader):
    from tools.tool_result_storage import get_spillover_dir
    root = get_spillover_dir()
    root.mkdir(parents=True)
    leaf = root / "item.txt"
    leaf.write_text("a🦉z", encoding="utf-8")
    assert call("read_spillover", result_id=leaf.name, max_bytes=4)["content"] == "a"
    page = call("read_spillover", result_id=leaf.name, offset_bytes=1, max_bytes=4)
    assert (page["content"], page["next_offset_bytes"], page["eof"]) == ("🦉", 5, False)
    assert "error" in call("read_spillover", result_id=leaf.name, offset_bytes=1, max_bytes=1)
    assert call("read_spillover", result_id=leaf.name, offset_bytes=6)["eof"]
    leaf.write_bytes(b"\x01" * 20000)
    result = registry.dispatch("read_spillover", {"result_id": leaf.name, "max_bytes": 16384})
    assert len(result.encode("utf-8")) <= 12000
    assert 0 < len(json.loads(result)["content"]) <= 16384
    leaf.unlink()
    assert "expired" in call("read_spillover", result_id=leaf.name)["error"]


def test_no_secure_open_capability_fails_closed(reader, monkeypatch):
    doc = reader / "guide.txt"
    doc.write_text("authorized")
    save_config({"context_read": {"documents": {"guide": str(doc)}}})
    monkeypatch.delattr(os, "O_NOFOLLOW")
    assert "unsupported" in call("read_named_context", name="guide")["error"]


def test_spill_read_does_not_cycle_through_persistence(reader):
    from tools.budget_config import BudgetConfig
    from tools.tool_result_storage import get_spillover_dir, maybe_persist_tool_result, enforce_turn_budget
    root = get_spillover_dir()
    root.mkdir(parents=True)
    (root / "item.txt").write_bytes(b"\x01" * 20000)
    result = registry.dispatch("read_spillover", {"result_id": "item.txt", "max_bytes": 16384})
    budget = BudgetConfig(turn_budget=16000, tool_overrides={"read_spillover": 1})
    assert maybe_persist_tool_result(result, "read_spillover", "read", config=budget) == result
    messages = [{"role": "tool", "content": result, "tool_call_id": "read"}]
    assert enforce_turn_budget(messages, config=budget)[0]["content"] == result
