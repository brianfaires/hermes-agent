"""Reset a project's checkpoint index without forgetting which files are unchanged.

A plain ``git read-tree <tip>`` writes every entry with zeroed stat data, so the following
``git add -A`` re-read and re-hashed every tracked file: a snapshot of a large folder read all of
it each time, and timed out on a cold page cache or a busy host. ``read-tree -m`` keeps the cached
stat of entries that match the tree, so only changed files are read.

Git alone cannot be trusted with that cache: it compares ctime in whole seconds, so a same-size
rewrite that restores the old mtime within the second of the previous change looks unchanged and
would be missing from the snapshot. A marker file therefore records when the last completed staging
began. Any write after that moment gives the file a ctime at or after the marker, and those entries
lose their cached stat, so their content is read again.

The marker also holds a fingerprint of the project's ``.gitattributes`` files, which decide how
unchanged files are stored. Without a marker that fits (first run, changed attributes, Windows,
where ctime is the creation time) the reset is the plain one. All callers hold ``store_lock``.
"""

import hashlib
import os
import stat
from pathlib import Path
from typing import Callable, Iterable, Optional

_STAGED_DIRNAME = "staged"

RunGit = Callable[..., tuple[bool, str, str]]


def marker_path(store: Path, dir_hash: str) -> Path:
    """File whose mtime is the start of the last completed staging of this project's index."""
    return store / _STAGED_DIRNAME / dir_hash


def staging_started(store: Path, index_file: Path, attributes: Optional[str]) -> Optional[Path]:
    """Create the next marker, to be published by :func:`staging_finished` once ``add`` succeeded.

    ``attributes`` is :func:`reset_index`'s result; None (the index was not reset) keeps the older
    marker, which only makes the next reset distrust more files. The marker's time comes from the
    store's filesystem, the clock that stamps the files' ctimes."""
    if attributes is None:
        return None
    pending = marker_path(store, index_file.name + ".new")
    try:
        pending.parent.mkdir(exist_ok=True)
        pending.write_text(attributes, encoding="ascii")
    except OSError:
        return None
    return pending


def staging_finished(pending: Optional[Path], *, ok: bool) -> None:
    """Publish the marker of a staging that succeeded; else keep the older one."""
    if pending is None:
        return
    try:
        if ok:
            os.replace(pending, pending.with_suffix(""))
        else:
            pending.unlink()
    except OSError:
        pass


def attributes_fingerprint(working_dir: str, names: Iterable[bytes]) -> str:
    """Identity of every ``.gitattributes`` that applies to ``names``, ignored ones included."""
    dirs = {b""}
    for name in names:
        parent = os.path.dirname(name)
        while parent not in dirs:
            dirs.add(parent)
            parent = os.path.dirname(parent)
    digest = hashlib.sha256()
    root = os.fsencode(working_dir)
    for parent in sorted(dirs):
        try:
            st = os.lstat(os.path.join(root, parent, b".gitattributes"))
        except OSError:
            continue
        digest.update(repr((parent, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)).encode())
    return digest.hexdigest()


def reset_index(run_git: RunGit, store: Path, working_dir: str, index_file: Path, tree: str) -> Optional[str]:
    """Make ``index_file`` hold exactly ``tree``, keeping the stat of files proven unchanged.

    Returns the attributes fingerprint for :func:`staging_started`, or None when git failed."""
    def git(*args: str, **kwargs) -> tuple[bool, str, str]:
        return run_git(list(args), store, working_dir, index_file=index_file, **kwargs)

    def entries() -> Optional[list[bytes]]:
        ok, out, _ = git("ls-files", "--stage", "-z")
        return [record for record in os.fsencode(out).split(b"\0") if record] if ok else None

    marker = marker_path(store, index_file.name)
    try:
        since, known_attributes = marker.stat(), marker.read_text(encoding="ascii")
    except (OSError, ValueError):
        since = None
    # -i: a file edited since the last staging must not make git refuse the whole reset.
    if since is not None and os.name != "nt" and git("read-tree", "-m", "-i", tree, allowed_returncodes={128})[0]:
        records = entries()
        if records is not None:
            attributes = attributes_fingerprint(working_dir, map(_name, records))
            changed = _maybe_changed(working_dir, records, since)
            # Re-entering an entry by mode and blob id keeps its content and zeroes its stat.
            if attributes == known_attributes and (not changed or git(
                    "update-index", "-z", "--index-info", stdin_data=b"\0".join(changed) + b"\0")[0]):
                return attributes
    if not git("read-tree", tree, allowed_returncodes={128})[0]:
        return None
    records = entries()
    return None if records is None else attributes_fingerprint(working_dir, map(_name, records))


def _name(record: bytes) -> bytes:
    return record.partition(b"\t")[2]


def _maybe_changed(working_dir: str, records: list[bytes], since: os.stat_result) -> list[bytes]:
    """Index records whose file may have been written since the marker ``since`` was made."""
    root = os.fsencode(working_dir)
    second = since.st_mtime_ns // 1_000_000_000
    changed = []
    for record in records:
        if record.startswith(b"160000 "):  # git always resolves a nested repository's HEAD
            continue
        try:
            st = os.lstat(os.path.join(root, _name(record)))
        except OSError:
            changed.append(record)
            continue
        if (st.st_ctime_ns // 1_000_000_000 >= second or st.st_dev != since.st_dev
                or stat.S_ISDIR(st.st_mode)):
            changed.append(record)
    return changed
