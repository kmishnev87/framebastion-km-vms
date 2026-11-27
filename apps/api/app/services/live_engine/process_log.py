"""Bounded FFmpeg diagnostics, rotated by the existing stream maintenance loop.

copy/truncate keeps FFmpeg's open O_APPEND descriptor valid. Logs are best-effort
diagnostics: a concurrent write at the truncation boundary may be omitted, unlike
media files, which are never touched here. No new polling thread or process.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import threading

LOG_PART_BYTES = 1024 * 1024
LOG_TAIL_BYTES = 64 * 1024


@contextmanager
def open_regular_log(path: Path, *, write=False, create=False):
    """Open a known log without following links to shared NAS data."""
    path = path.absolute()
    file_flags = os.O_RDWR if write else os.O_RDONLY
    if create:
        file_flags |= os.O_CREAT
    if hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd:
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(path.anchor, dir_flags)
        try:
            for component in path.parts[1:-1]:
                if component == "..":
                    raise OSError("Invalid log location")
                child = os.open(component, dir_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(path.name, file_flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        # Development-only portability; packaged services use the descriptor walk.
        if any(part == ".." for part in path.parts) or any(
            component.is_symlink() for component in (path, *path.parents)
        ):
            raise OSError("Invalid log location")
        fd = os.open(path, file_flags | getattr(os, "O_BINARY", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Invalid log file")
        handle = os.fdopen(fd, "r+b" if write else "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        yield handle


def read_diagnostic_log_tail(path: Path, limit: int) -> str:
    with open_regular_log(path) as handle:
        size = os.fstat(handle.fileno()).st_size
        offset = max(0, size - limit)
        handle.seek(offset)
        raw = handle.read(limit)
    if offset:
        # A sliced first line may contain a credential without its label.
        _, separator, raw = raw.partition(b"\n")
        if not separator:
            return ""
    return raw.decode("utf-8", errors="replace")


class BoundedProcessLog:
    def __init__(self, limit=LOG_PART_BYTES, retained=LOG_TAIL_BYTES):
        self.limit = int(limit)
        self.retained = min(int(retained), self.limit)
        self.lock = threading.Lock()

    def read_tail(self, path: Path, max_bytes: int) -> tuple[str, bool]:
        with self.lock:
            rotated = False
            with open_regular_log(path) as reader:
                size = os.fstat(reader.fileno()).st_size
                if size > self.limit:
                    reader.seek(max(0, size - self.limit))
                    history = reader.read(self.limit)
                    reader.seek(max(0, size - self.retained))
                    tail = reader.read(self.retained)
                    with open_regular_log(path.with_name(path.name + '.1'), write=True, create=True) as previous:
                        previous.write(history)
                        previous.truncate()
                    with open_regular_log(path, write=True) as writer:
                        writer.write(tail)
                        writer.truncate()
                    rotated = True
                reader.seek(0, os.SEEK_END)
                reader.seek(max(0, reader.tell() - max_bytes))
                return reader.read(max_bytes).decode('utf-8', errors='replace'), rotated
