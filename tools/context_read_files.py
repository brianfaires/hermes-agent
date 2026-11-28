"""Secure regular-file reads for the narrow context tools only."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat


@contextmanager
def open_regular(path):
    """Walk from the root with pinned dirfds; never follow any symlink."""
    if not all(
            hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")):
        raise ValueError("secure context reads are unsupported on this platform")
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        raise ValueError("configured document must be an absolute path without traversal")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        parent = os.open(path.anchor, flags | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        for part in path.parts[1:-1]:
            parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(path.name, flags, dir_fd=parent)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("context target must be a regular file")
        yield stream
