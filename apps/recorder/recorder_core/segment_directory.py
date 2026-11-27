"""Advisory Linux name notifications, with the caller's full-scan fallback."""

import ctypes
import os
import struct
import sys
from functools import lru_cache
from pathlib import Path


_CREATE = 0x100
_DELETE = 0x200
_MOVED_FROM = 0x40
_MOVED_TO = 0x80
_DELETE_SELF = 0x400
_MOVE_SELF = 0x800
_UNMOUNT = 0x2000
_OVERFLOW = 0x4000
_IGNORED = 0x8000
_ONLYDIR = 0x01000000
_NAME_EVENTS = _CREATE | _DELETE | _MOVED_FROM | _MOVED_TO
_LOST = _DELETE_SELF | _MOVE_SELF | _UNMOUNT | _OVERFLOW | _IGNORED
_EVENT = struct.Struct("=iIII")


@lru_cache(maxsize=1)
def _inotify():
    if not sys.platform.startswith("linux"):
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        initialize, add = libc.inotify_init1, libc.inotify_add_watch
    except AttributeError:
        return None
    initialize.argtypes = [ctypes.c_int]
    initialize.restype = ctypes.c_int
    add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    add.restype = ctypes.c_int
    return initialize, add


class SegmentDirectoryWatch:
    def __init__(self, fd: int):
        self.fd = fd

    @classmethod
    def open(cls, directory: Path) -> "SegmentDirectoryWatch | None":
        backend = _inotify()
        if backend is None:
            return None
        initialize, add = backend
        fd = initialize(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            return None
        if add(fd, os.fsencode(directory), _NAME_EVENTS | _LOST | _ONLYDIR) < 0:
            os.close(fd)
            return None
        return cls(fd)

    def changes(self) -> set[str] | None:
        """Return names to recheck, or None if a complete reconciliation is needed."""
        names = set()
        if self.fd < 0:
            return None
        for _ in range(4):
            try:
                chunk = os.read(self.fd, 64 * 1024)
            except BlockingIOError:
                return names
            except OSError:
                return None
            if not chunk:
                return None
            pos = 0
            while pos + _EVENT.size <= len(chunk):
                _, mask, _, size = _EVENT.unpack_from(chunk, pos)
                pos += _EVENT.size
                if mask & _LOST or pos + size > len(chunk):
                    return None
                if mask & _NAME_EVENTS and size:
                    name = chunk[pos:pos + size].split(b"\0", 1)[0]
                    if name and name not in (b".", b"..") and b"/" not in name:
                        names.add(os.fsdecode(name))
                pos += size
        # A busy filesystem must not monopolize Recorder's main loop.
        return None

    def close(self) -> None:
        fd, self.fd = self.fd, -1
        if fd >= 0:
            os.close(fd)

    def __del__(self):
        self.close()
