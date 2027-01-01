"""What a write_file / patch call would change, worked out without touching the files (fork).

A protected file's approval request shows the exact change, so the call first runs on
``RehearsalFileOperations``: the real matching, line-ending and validation code over an in-memory
copy. ``ProtectedEdit`` carries the result from the request to the write. Under the write's own locks
the call is rehearsed again, and only the change that was approved may land.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from typing import Optional

from approval.file_changes import FileChange
from tools.builtin.files.models import PatchResult, ReadResult, WriteResult
from tools.builtin.files.operations import ShellFileOperations, _detect_line_ending, _has_bom, _strip_bom
from tools.builtin.files.v4a import _overlay_key

logger = logging.getLogger(__name__)

_MAX_BYTES = 1024 * 1024  # of a file as it is now; an instruction file past this is not shown

Apply = Callable[[ShellFileOperations], WriteResult | PatchResult]


class NotShowable(Exception):
    """The change cannot be shown as text; the message says why, for the person asked."""


class RehearsalFileOperations(ShellFileOperations):
    """The task's file operations with every write, delete and move kept in memory."""

    def __init__(self, real: ShellFileOperations):
        self.__dict__.update(vars(real))
        self._before: dict[str, tuple[str, str | None]] = {}  # overlay key -> (path, text on disk)
        self._now: dict[str, str | None] = {}
        self._not_showable = ""

    def changes(self) -> tuple[FileChange, ...]:
        # Raised here, not where it was found: the V4A loop turns an exception into a failed operation.
        if self._not_showable:
            raise NotShowable(self._not_showable)
        return tuple(FileChange(path, before, self._now[key])
                     for key, (path, before) in self._before.items() if before != self._now[key])

    def _on_disk(self, path: str) -> str | None:
        _size, status = self._probe_regular_file(path)
        if status == "missing":
            return None
        data = self._read_exact_bytes(path, max_bytes=_MAX_BYTES)[0] if status in ("ok", "bad_size") else None
        if data is None:
            self._not_showable = "the file as it is now could not be read, or is over 1 MB"
            return None
        self._require_text(path, data)
        return data.decode("utf-8", "surrogateescape")

    def _require_text(self, path: str, data: bytes) -> None:
        """Flag content the real run would not read back as text: a later step of the patch on it then
        works here and fails there, with the earlier steps written."""
        if b"\0" in data or len(data) > _MAX_BYTES or self._is_image(path) or self._is_likely_binary_bytes(data[:1000]):
            self._not_showable = "it is not text, or is over 1 MB"

    def _require_file(self, path: str) -> None:
        """Flag a delete or move of a symbolic link: it acts on the link, not on the text it leads to."""
        if self._exec(f"[ -L {self._escape_shell_arg(self._expand_path(path))} ]").exit_code == 0:
            self._not_showable = "it deletes or moves a symbolic link"

    def _keep(self, path: str, text: str | None) -> None:
        path = self._expand_path(path)
        if text is not None:
            self._require_text(path, text.encode("utf-8", "surrogateescape"))
        key = _overlay_key(path, self)
        if key not in self._before:
            self._before[key] = (path, self._on_disk(path))
        self._now[key] = text

    def read_file_raw(self, path: str) -> ReadResult:
        key = _overlay_key(path, self)
        if key not in self._now:
            return super().read_file_raw(path)
        if (text := self._now[key]) is None:
            return ReadResult(error=f"File not found: {path}", not_found=True)
        return ReadResult(content=_strip_bom(text)[0])

    def _probe_write_target(self, path: str, pre_content: Optional[str], want_pre: bool,
                            ) -> tuple[bool, Optional[str], Optional[str]]:
        key = _overlay_key(path, self)
        if key not in self._now:
            return super()._probe_write_target(path, pre_content, want_pre)
        text = self._now[key] or ""
        return _has_bom(text), pre_content or text or None, _detect_line_ending(text) if text else None

    def write_file(self, path: str, content: str, pre_content: Optional[str] = None) -> WriteResult:
        path = self._expand_path(path)
        landing = self._landing_content(path, content, pre_content)
        if isinstance(landing, WriteResult):
            return landing
        self._keep(path, landing[0])
        data = landing[0].encode("utf-8", "surrogateescape")
        return WriteResult(bytes_written=len(data), _content_sha256=hashlib.sha256(data).hexdigest())

    def _verify_patch_persisted(self, path: str, new_content: str) -> Optional[PatchResult]:
        return None  # nothing was persisted

    def delete_file(self, path: str) -> WriteResult:
        if denied := self.entry_write_denied(path, verb="Delete"):
            return WriteResult(error=denied)
        self._require_file(path)
        self._keep(path, None)
        return WriteResult()

    def move_file(self, src: str, dst: str) -> WriteResult:
        if denied := next(filter(None, (self.entry_write_denied(p, verb="Move") for p in (src, dst))), None):
            return WriteResult(error=denied)
        self._require_file(src)
        key = _overlay_key(src, self)
        text = self._now[key] if key in self._now else self._on_disk(self._expand_path(src))
        self._keep(src, None)
        self._keep(dst, text)
        return WriteResult()


_MOVED = ("BLOCKED: {paths} changed while the user was looking at this edit, so what they approved is no longer "
          "what would be written. Nothing was written. Read the file again, then make the edit again: it asks "
          "for a new approval.")


class ProtectedEdit:
    """One write_file/patch call. Only the gate on protected files calls :meth:`plan`; until then
    :meth:`landing_ops` lets the call through untouched."""

    def __init__(self, apply: Apply, file_ops: Callable[[], ShellFileOperations]):
        self._apply, self._file_ops = apply, file_ops
        self._planned: tuple[FileChange, ...] | None = None

    def plan(self) -> tuple[FileChange, ...]:
        """The changes to ask about; empty when the call would change nothing (it fails, or the text is
        already there), which needs no approval. Raises :class:`NotShowable`."""
        try:
            self._planned = self._rehearse(self._file_ops())
        except NotShowable:
            raise
        except Exception as exc:  # the request must still go out, saying the change is not in it
            logger.warning("could not work out a protected-file change before asking", exc_info=True)
            raise NotShowable("working it out failed") from exc
        return self._planned

    def _rehearse(self, file_ops: ShellFileOperations) -> tuple[FileChange, ...]:
        rehearsal = RehearsalFileOperations(file_ops)
        result = self._apply(rehearsal)
        changes = rehearsal.changes()
        if result.error and changes:
            raise NotShowable("only part of the patch would apply")
        return changes

    def landing_ops(self, file_ops: ShellFileOperations) -> ShellFileOperations | str:
        """What the call may now run on, under its locks: the real files when it still makes exactly the
        approved change, an in-memory copy when nothing was asked, else the refusal."""
        if self._planned is None:
            return file_ops
        if not self._planned:
            return RehearsalFileOperations(file_ops)
        try:
            unchanged = self._rehearse(file_ops) == self._planned
        except NotShowable:
            unchanged = False
        return file_ops if unchanged else _MOVED.format(paths=", ".join(change.path for change in self._planned))
