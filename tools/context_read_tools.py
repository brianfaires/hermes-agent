"""Opt-in complete named documents and bounded active-profile spill archives."""
import json
import re

from hermes_cli.config import load_config
from tools.context_read_files import open_regular
from tools.registry import registry, tool_error

NAMED_DOCUMENT_MAX_BYTES = 65536
SPILL_MAX_BYTES = 16384
SPILL_MAX_RESPONSE_BYTES = 12000


def _read_named(args, **kw):
    try:
        if set(args) - {"name"}:
            raise ValueError("unknown parameter; only name is accepted")
        documents = load_config().get("context_read", {}).get("documents", {})
        if not isinstance(documents, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in documents.items()):
            raise ValueError("context_read.documents must map names to absolute file paths")
        name = args.get("name")
        if name is None:
            return json.dumps({"names": sorted(documents)}, ensure_ascii=False)
        if not isinstance(name, str) or name not in documents:
            raise ValueError("unknown document name; omit name to discover configured names")
        with open_regular(documents[name]) as stream:
            data = stream.read(NAMED_DOCUMENT_MAX_BYTES + 1)
        if len(data) > NAMED_DOCUMENT_MAX_BYTES:
            raise ValueError("document exceeds 64 KiB; operator must split it into named documents")
        return json.dumps({"name": name, "content": data.decode("utf-8")}, ensure_ascii=False)
    except (OSError, ValueError) as exc:
        return tool_error(f"read_named_context: {exc}")


def _spill_page(stream, offset, size):
    stream.seek(0, 2)
    end = stream.tell()
    if offset > end:
        raise ValueError("offset_bytes is beyond the archive")
    stream.seek(offset)
    data = stream.read(size + 1)
    page = data[:size]
    try:
        content = page.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason != "unexpected end of data" or len(data) <= size:
            raise ValueError("offset_bytes must be a UTF-8 boundary in a UTF-8 archive") from exc
        page = page[:exc.start]
        content = page.decode("utf-8")
    if not page and offset < end:
        raise ValueError("max_bytes cannot fit the next UTF-8 character; use at least 4")
    next_offset = offset + len(page)
    return {"content": content, "next_offset_bytes": next_offset, "eof": next_offset == end}


def _read_spill(args, **kw):
    from tools.tool_result_storage import get_spillover_dir
    try:
        if set(args) - {"result_id", "offset_bytes", "max_bytes"}:
            raise ValueError("unknown parameter; use result_id, offset_bytes and max_bytes")
        result_id = args.get("result_id")
        if not isinstance(result_id, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.txt", result_id):
            raise ValueError("result_id must be an exact .txt basename, without paths")
        if len(result_id) > 255:
            raise ValueError("result_id is too long")
        offset, size = args.get("offset_bytes", 0), args.get("max_bytes", 4096)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset_bytes must be a nonnegative integer")
        if type(size) is not int or not 1 <= size <= SPILL_MAX_BYTES:
            raise ValueError("max_bytes must be between 1 and 16384")
        with open_regular(get_spillover_dir() / result_id) as stream:
            page = _spill_page(stream, offset, size)
        return _encode_spill_page(result_id, page, offset)
    except FileNotFoundError:
        return tool_error("Archive missing or expired in the active profile. Inspect current state "
                          "before retrying the source operation; it may already have taken effect.")
    except (OSError, ValueError, OverflowError) as exc:
        return tool_error(f"read_spillover: {exc}")


def _encode_spill_page(result_id, page, offset):
    # Escaped control characters expand sixfold in JSON. Keep a single recovery
    # page below even the smallest aggregate turn budget, without splitting UTF-8.
    while True:
        encoded = json.dumps({"result_id": result_id, **page}, ensure_ascii=False)
        if len(encoded.encode("utf-8")) <= SPILL_MAX_RESPONSE_BYTES:
            return encoded
        content = page["content"][:len(page["content"]) // 2]
        page = {"content": content, "next_offset_bytes": offset + len(content.encode("utf-8")),
                "eof": False}


registry.register(
    name="read_named_context", toolset="context_read", handler=_read_named, emoji="📖",
    max_result_size_chars=float("inf"),
    schema={"name": "read_named_context", "description":
            "Read a complete operator-named UTF-8 document (maximum 64 KiB). "
            "Omit name to discover names. No paths or pagination; oversized documents "
            "must be split by the operator. Configuration follows the active profile.",
            "parameters": {"type": "object", "properties": {
                "name": {"type": "string", "description": "Configured document name."}},
                "additionalProperties": False}})

registry.register(
    name="read_spillover", toolset="context_read", handler=_read_spill, emoji="📖",
    max_result_size_chars=float("inf"),
    schema={"name": "read_spillover", "description":
            "Read a UTF-8 byte page of a persisted tool result in the active profile. "
            "Use the exact .txt basename from its recovery footer. Follow next_offset_bytes "
            "until eof; pages also fit a 12,000-byte JSON response cap. "
            "No paths, directory listing or other-profile access.",
            "parameters": {"type": "object", "properties": {
                "result_id": {"type": "string", "description": "Exact .txt archive basename."},
                "offset_bytes": {"type": "integer", "minimum": 0, "default": 0},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": SPILL_MAX_BYTES,
                              "default": 4096}},
                "required": ["result_id"], "additionalProperties": False}})
