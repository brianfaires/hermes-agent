"""Secure regular-file reads for the narrow context tools only."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import stat


@contextmanager
def open_regular(path):
    """Pin each real path component without opening the filesystem root."""
    if not all(
            hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")):
        raise ValueError("secure context reads are unsupported on this platform")
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
        raise ValueError("configured document must be an absolute path without traversal")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        parent = None
        for index, part in enumerate(path.parts[1:], start=1):
            directory = index < len(path.parts) - 1
            fd = os.open(path.anchor + part if parent is None else part,
                         flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
            if directory:
                stack.callback(os.close, fd)
                parent = fd
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("context target must be a regular file")
        yield stream
