"""What approving a staged skill write would change, and whether it still can (fork).

``skill_pending_file_changes`` gives the exact per-file before/after a locked-skill approval request
draws. ``staging_context`` is stored with the record when it is staged: the Kanban card that proposed it
and the fingerprints of the files it was proposed against, which ``skill_record_superseded`` compares
with disk at approval. The staging store itself is ``approval/write_approval.py``.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from agent.skill_utils import parse_frontmatter
from approval import write_approval as wa
from approval.context import _session_env

logger = logging.getLogger(__name__)


def staging_context(payload: dict[str, Any]) -> dict[str, Any]:
    """Record fields for a skill write being staged now: ``requested_by`` (the worker's Kanban card, so a
    failed approval reports back to it rather than to the approver) and ``base`` (fingerprints)."""
    context: dict[str, Any] = {}
    if task := _session_env("HERMES_KANBAN_TASK").strip():
        board = _session_env("HERMES_KANBAN_BOARD").strip()
        context["requested_by"] = {"kanban_task": task, **({"kanban_board": board} if board else {})}
    with suppress(Exception):
        context["base"] = skill_base_fingerprints(payload)
    return context


def _fold_patch_op(text: str, op: dict[str, Any]) -> str:
    if op.get("content"):  # the full-rewrite shape of patch (``_act_patch``): replaces SKILL.md
        return op["content"]
    # The replay patches the file as read_text(encoding="utf-8-sig") returns it: what an earlier op
    # of the batch wrote, BOM dropped and newlines normalized.
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    folded, err = wa._fold_patch(text, op.get("old_string") or "", op.get("new_string") or "", op.get("replace_all"))
    if err is not None:
        raise ValueError(f"a patch would not apply: {err}")
    return folded


# one staged op's effect on the file it names, for ``skill_pending_file_changes``.
_FILE_FOLDS = {
    "create": lambda _text, op: op.get("content") or "",
    "edit": lambda _text, op: op.get("content") or "",
    "write_file": lambda _text, op: op.get("file_content") or "",
    "remove_file": lambda _text, _op: "",
    "patch": _fold_patch_op,
}


def _preview_label(action: str, op: dict[str, Any]) -> str:
    """The file *op* writes, normalized the way the filesystem resolves it (``references//a.md``
    and ``./references/a.md`` are one file); a path that leaves the skill is refused."""
    if action in {"create", "edit"} or (action == "patch" and op.get("content")):
        return "SKILL.md"
    label = posixpath.normpath(str(op.get("file_path") or "SKILL.md"))
    if label.startswith(("/", "../")) or label in {".", ".."} or "\\" in label:
        raise ValueError(f"file path {op.get('file_path')!r} is outside the skill")
    return label


_PREVIEW_READ_MAX = 256 * 1024   # a bigger file previews as its size only
_PREVIEW_DELETE_MAX_FILES = 100


class _StandIn(str):
    """A preview line standing in for a file it cannot show as text (binary, too big, CR line
    endings or a BOM): enough to show the file removed, never a base to fold an edit onto."""


def _preview_read(path: Optional[Path]) -> Optional[str]:
    """A file's text for the preview, None when it does not exist; a file that is not UTF-8 text
    reads as a one-line stand-in naming its size and hash, so removing it still shows."""
    if path is None or not path.is_file():
        return None
    if (size := path.stat().st_size) > _PREVIEW_READ_MAX:
        return _StandIn(f"(file of {size} bytes, too big to preview)\n")
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _StandIn(f"(binary file, {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()[:12]})\n")
    if "\r" in text or text.startswith("\ufeff"):
        # The replay reads it back with newlines and BOM normalized, so an edit changes bytes a
        # text diff of it cannot show.
        return _StandIn(f"(text file with CR line endings or a BOM, {len(data)} bytes, "
                        f"sha256 {hashlib.sha256(data).hexdigest()[:12]})\n")
    return text


def _skill_md_name(text: Optional[str]) -> Any:
    """The frontmatter ``name`` of a SKILL.md text as ``_find_skill`` reads it from disk (newlines
    normalized, first 4000 characters); None for no file."""
    if text is None:
        return None
    return parse_frontmatter(text.replace("\r\n", "\n").replace("\r", "\n")[:4000])[0].get("name")


def _batch_preview_guard(ops: list, action: str, skill: Any, label: str, first: list) -> None:
    """refuse a multi-op batch whose later ops might resolve to a different skill on replay
    than on disk now (the replay resolves each op's name after the earlier ops applied). Kept to
    the shape an edit to one locked skill takes: every op on one existing skill, no create or
    nested SKILL.md (either adds a skill a later name could match)."""
    if len(ops) < 2:
        return
    if action in {"create", "delete"}:
        raise ValueError(f"a batch with a {action} cannot be previewed")
    first[:] = first or [skill]
    if skill != first[0]:
        raise ValueError("a batch that changes more than one skill cannot be previewed")
    if label != "SKILL.md" and posixpath.basename(label) == "SKILL.md":
        raise ValueError("a batch that writes a nested SKILL.md cannot be previewed")


def skill_pending_file_changes(record: dict[str, Any]) -> list[tuple[str, str, str]]:
    """``(skill/file, before, after)`` for every file a staged skill write changes, with a
    batch's ops folded in order (one entry per file, first base to final content), for the diff
    picture of a locked-skill approval request. Files are keyed by the skill directory the write
    resolves to, so two spellings of one skill or file fold together. A created or deleted file
    says so in its label; deleting a skill lists every file in it.

    The picture is what the user approves, so it must show everything approving applies. Raises
    ``ValueError`` when it cannot: an op without a name or on a skill that does not exist, an
    action it cannot fold, a patch that would not apply, removing SKILL.md or a missing file, or
    a batch outside ``_batch_preview_guard``'s shape or that renames its skill at any step."""
    payload = record.get("payload") or {}
    ops = payload.get("operations") if payload.get("action") == "batch" else [payload]
    if not isinstance(ops, list) or not ops:
        raise ValueError("no operations")
    names: dict[Any, str] = {}
    before: dict[tuple[Any, str], Optional[str]] = {}
    current: dict[tuple[Any, str], Optional[str]] = {}
    first: list = []
    removed: set[tuple[Any, str]] = set()

    def touch(skill: Any, skill_dir: Optional[Path], label: str) -> tuple[Any, str]:
        key = (skill, label)
        if key not in current:
            path = skill_dir / label if skill_dir else None
            if path is not None and path.resolve() != skill_dir.resolve() / label:
                raise ValueError(f"{label!r} goes through a symlink")  # the write lands elsewhere
            # A file where a directory must be (or the reverse) makes the replay raise mid-batch,
            # which leaves the earlier ops applied: refuse, on disk and among the batch's paths.
            parts = label.split("/")
            if path is not None and (path.is_dir() or any(skill_dir.joinpath(*parts[:i]).is_file()
                                                          for i in range(1, len(parts)))):
                raise ValueError(f"{label!r} collides with a file or directory on disk")
            if any(k[0] == skill and (k[1].startswith(label + "/") or label.startswith(k[1] + "/")) for k in current):
                raise ValueError(f"{label!r} collides with another path in the batch")
            before[key] = current[key] = _preview_read(path)
        return key

    for op in ops:
        if not isinstance(op, dict) or not isinstance(op.get("name"), str) or not op["name"]:
            raise ValueError("an operation without its own skill name")
        action, leaf = op.get("action", ""), Path(op["name"]).name
        skill_dir = wa._find_skill_path(op["name"]) if action != "create" else None
        if skill_dir is None and action != "create":
            raise ValueError(f"skill {op['name']!r} does not exist")
        skill = skill_dir.resolve() if skill_dir else leaf
        names.setdefault(skill, skill_dir.name if skill_dir else leaf)
        if action == "delete":
            _batch_preview_guard(ops, action, skill, "", first)
            if any(p.is_symlink() for p in skill_dir.rglob("*")):
                raise ValueError("the skill holds a symlink")  # deleting removes the link, not what it shows
            files = sorted(p.relative_to(skill_dir).as_posix() for p in skill_dir.rglob("*") if p.is_file())
            if len(files) > _PREVIEW_DELETE_MAX_FILES:
                raise ValueError(f"deleting {len(files)} files is too many to preview")
            for key in [*(touch(skill, skill_dir, f) for f in files), *(k for k in current if k[0] == skill)]:
                current[key] = None
            continue
        if (fold := _FILE_FOLDS.get(action)) is None:
            raise ValueError(f"cannot preview a {action!r} operation")
        label = _preview_label(action, op)
        _batch_preview_guard(ops, action, skill, label, first)
        key = touch(skill, skill_dir, label)
        if action == "remove_file" and (label == "SKILL.md" or current[key] is None):
            raise ValueError(f"cannot remove {label!r}: it is SKILL.md or does not exist")
        if action != "remove_file" and key in removed:
            raise ValueError(f"{label!r} is removed and written again")  # its mode changes unshown
        removed.update([key] if action == "remove_file" else [])
        if action != "remove_file" and isinstance(before[key], _StandIn):  # even after a remove_file of it
            raise ValueError(f"{label!r} is binary, too big or not plain LF text: an edit to it cannot be shown")
        name_before = _skill_md_name(current[key]) if label == "SKILL.md" else None
        current[key] = None if action == "remove_file" else fold(current[key] or "", op)
        if len(ops) > 1 and label == "SKILL.md" and _skill_md_name(current[key]) != name_before:
            # Checked after every op: a later op's name resolves against the renamed skill on replay.
            raise ValueError("a batch that renames its skill cannot be previewed")

    changes = []
    for (skill, label), old in before.items():
        new = current[(skill, label)]
        if old == new:
            continue
        suffix = " (new file)" if old is None else " (deleted)" if new is None else ""
        old_text, new_text = old or "", new or ""
        if old_text == new_text:  # an empty file created or deleted: still show it
            old_text, new_text = ("", "(empty file)\n") if old is None else ("(empty file)\n", "")
        changes.append((f"{names[skill]}/{label}{suffix}", old_text, new_text))
    return changes


# --- staleness of a staged skill write ---

def _fingerprint(skill_dir: Optional[Path], label: str) -> Optional[str]:
    """sha256 of the file *label* in *skill_dir* (of every file in it, by path, for ``""``: a
    delete); None when the skill or the file does not exist."""
    if skill_dir is None:
        return None
    def file_digest(path: Path) -> bytes:
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").digest()
    if label:
        path = skill_dir / label
        return file_digest(path).hex() if path.is_file() else None
    digest = hashlib.sha256()
    for path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
        digest.update(path.relative_to(skill_dir).as_posix().encode("utf-8", "surrogateescape") + b"\0")
        digest.update(file_digest(path))
    return digest.hexdigest()


def skill_base_fingerprints(payload: Any) -> dict[str, Optional[str]]:
    """``{"<skill>/<file>": sha256 or None}`` for every file a staged skill write changes, as
    it is on disk now (``"<skill>/"``: the whole skill, for a delete; None: it does not exist). Staged
    with the record; ``skill_record_superseded`` compares it with disk at approval. An op whose
    target cannot be read is left out: the approval then relies on the replay alone."""
    if not isinstance(payload, dict):
        return {}
    ops = payload.get("operations") if payload.get("action") == "batch" else [payload]
    prints: dict[str, Optional[str]] = {}
    for op in ops if isinstance(ops, list) else []:
        if not isinstance(op, dict) or not isinstance(op.get("name"), str) or not op["name"]:
            continue
        action = op.get("action", "")
        try:
            label = "" if action == "delete" else _preview_label(action, op)
            key = f"{op['name']}/{label}"
            if key not in prints:  # the first op on a file sees it as it was staged against
                prints[key] = _fingerprint(wa._find_skill_path(op["name"]), label)
        except (OSError, ValueError):
            logger.debug("no base fingerprint for %s on %r", action, op.get("name"), exc_info=True)
    return prints


def skill_record_superseded(record: dict[str, Any]) -> list[str]:
    """the files (``<skill>/<file>``) of staged skill write *record* that changed on disk
    since it was staged, so approving it would no longer apply what was reviewed; [] when none did
    or the record predates fingerprints."""
    base = record.get("base")
    if not isinstance(base, dict) or not base:
        return []
    now = skill_base_fingerprints(record.get("payload"))
    return sorted(key for key, digest in base.items() if key in now and now[key] != digest)
