"""Reset a project's checkpoint index without forgetting which files are unchanged.

A plain ``git read-tree <tip>`` writes every entry with zeroed stat data, so the following
``git add -A`` re-read and re-hashed every tracked file: a snapshot of a large folder read all of
it each time, and timed out on a cold page cache or a busy host. ``read-tree -m`` keeps the cached
stat of entries that match the tree, so only changed files are read.

Git alone cannot be trusted with that cache: it compares ctime in whole seconds, so a same-size
rewrite that restores the old mtime within the second of the previous change looks unchanged and
would be missing from the snapshot. A marker file therefore records when the last completed staging
began. Any write after that moment gives the file a ctime at or after the marker, and those entries
lose their cached stat, so their content is always read again.

Without a usable marker (first run, Windows, where ctime is the creation time) the reset is the
plain one. All callers hold ``store_lock``.
"""

import os
import stat
from pathlib import Path
from typing import Callable, Optional

_STAGED_DIRNAME = "staged"
_ATTRIBUTES = b".gitattributes"

RunGit = Callable[..., tuple[bool, str, str]]


def marker_path(store: Path, dir_hash: str) -> Path:
    """File whose mtime is the start of the last completed staging of this project's index."""
    return store / _STAGED_DIRNAME / dir_hash


def staging_started(store: Path, index_file: Path) -> Optional[Path]:
    """Create the next marker, to be published by :func:`staging_finished` once ``add`` succeeded.

    Its time comes from the store's filesystem, the clock that stamps the files' ctimes."""
    pending = marker_path(store, index_file.name + ".new")
    try:
        pending.parent.mkdir(exist_ok=True)
        pending.write_text("1", encoding="ascii")
    except OSError:
        return None
    return pending


def staging_finished(pending: Optional[Path], *, ok: bool) -> None:
    """Publish the marker of a staging that succeeded on a seeded index; else keep the older one,
    which only makes the next reset distrust more files."""
    if pending is None:
        return
    try:
        if ok:
            os.replace(pending, pending.with_suffix(""))
        else:
            pending.unlink()
    except OSError:
        pass


def reset_index(run_git: RunGit, store: Path, working_dir: str, index_file: Path, tree: str) -> bool:
    """Make ``index_file`` hold exactly ``tree``, keeping the stat of files proven unchanged."""
    try:
        marker = None if os.name == "nt" else marker_path(store, index_file.name).stat()
    except OSError:
        marker = None
    if marker is not None and _reset_keeping_stat(run_git, store, working_dir, index_file, tree, marker):
        return True
    ok, _, _ = run_git(["read-tree", tree], store, working_dir, index_file=index_file,
                       allowed_returncodes={128})
    return ok


def _reset_keeping_stat(
    run_git: RunGit, store: Path, working_dir: str, index_file: Path, tree: str, marker: os.stat_result,
) -> bool:
    """False when the cached stats cannot be used; the caller then resets plainly."""
    def git(*args: str, **kwargs) -> tuple[bool, str, str]:
        return run_git(list(args), store, working_dir, index_file=index_file, **kwargs)

    ok, _, _ = git("read-tree", "-m", tree, allowed_returncodes={128})
    if not ok:
        return False
    ok, staged, _ = git("ls-files", "--stage", "-z")
    if not ok:
        return False
    # A new attributes file changes how unchanged files are stored.
    ok, new_attributes, _ = git("ls-files", "--others", "--exclude-standard", "-z", "--",
                                ":(glob)**/.gitattributes")
    if not ok or new_attributes:
        return False

    root = os.fsencode(working_dir)
    since = int(marker.st_mtime)
    distrusted = []
    for record in os.fsencode(staged).split(b"\0"):
        name = record.partition(b"\t")[2]
        if not name or record.startswith(b"160000 "):  # git always resolves a nested repository's HEAD
            continue
        try:
            st = os.lstat(os.path.join(root, name))
            unchanged = (int(st.st_ctime) < since and st.st_dev == marker.st_dev
                         and not stat.S_ISDIR(st.st_mode))
        except OSError:
            unchanged = False
        if unchanged:
            continue
        if os.path.basename(name) == _ATTRIBUTES:
            return False
        distrusted.append(record)
    if not distrusted:
        return True
    # Re-entering an entry by mode and blob id keeps its content and zeroes its stat.
    ok, _, _ = git("update-index", "-z", "--index-info", stdin_data=b"\0".join(distrusted) + b"\0")
    return ok
