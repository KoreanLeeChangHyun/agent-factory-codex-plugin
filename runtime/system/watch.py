"""Wake a waiting thread when named files in watched directories change (Linux inotify).

Pollers that stat a file every few milliseconds (the run worker's event follower) or re-run a reconcile every few
seconds (the loop driver) wait here instead: a write to a watched name wakes them at once, so the display or the
loop reacts no later than the poll did. `open_watch` returns None where inotify is unavailable (another OS, no
`libc`, the watch limit reached); the caller then keeps its original polling interval. A watch is a hint, never
state: callers still compare the file itself after each wake, and fall back to their own interval for a missed
event.
"""
from __future__ import annotations

import contextlib
import functools
import os
import select
import struct
import sys
from pathlib import Path
from typing import Iterable

IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_Q_OVERFLOW = 0x00004000
IN_NONBLOCK = os.O_NONBLOCK
IN_CLOEXEC = 0o2000000
CHANGES = IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE | IN_DELETE
HEADER = struct.Struct("iIII")

@functools.cache
def _library():
    """The C library's inotify calls, loaded once; None off Linux or without them. `ctypes` is imported here, on
    Linux only: importing it elsewhere (Cygwin) can fail, and the run worker imports this module everywhere."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes
        import ctypes.util
        name = ctypes.util.find_library("c")
        library = ctypes.CDLL(name, use_errno=True) if name else None
    except (ImportError, OSError):
        return None
    return library if library is not None and hasattr(library, "inotify_init1") else None


class Watch:
    """Changes to `names` inside watched directories; `wake()` ends a wait from another thread."""

    def __init__(self, descriptor: int, library) -> None:
        self.descriptor = descriptor
        self.library = library
        self.names: dict[int, set[str] | None] = {}
        self.directories: dict[str, int] = {}
        self.wake_read, self.wake_write = os.pipe()
        os.set_blocking(self.wake_read, False)
        self.closed = False

    def add(self, directory: Path, names: Iterable[str] | None = None) -> bool:
        """Watch `names` in `directory` (every name when None); False when the directory cannot be watched."""
        key = str(directory)
        if key in self.directories:
            return True
        handle = self.library.inotify_add_watch(self.descriptor, os.fsencode(key), CHANGES)
        if handle < 0:
            return False
        self.directories[key] = handle
        self.names[handle] = set(names) if names is not None else None
        return True

    def remove(self, directory: Path) -> None:
        handle = self.directories.pop(str(directory), None)
        if handle is not None:
            self.names.pop(handle, None)
            self.library.inotify_rm_watch(self.descriptor, handle)

    def wake(self) -> None:
        with contextlib.suppress(OSError):
            os.write(self.wake_write, b"x")

    def wait(self, timeout: float | None) -> bool:
        """Block until a watched name changes, `wake()` is called or `timeout` passes; True unless it timed out."""
        try:
            ready, _, _ = select.select([self.descriptor, self.wake_read], [], [], timeout)
        except (OSError, ValueError):
            return True  # A closed or broken watch wakes its caller, which then checks the file itself.
        changed = False
        if self.wake_read in ready:
            with contextlib.suppress(OSError):
                while os.read(self.wake_read, 4096):
                    pass
            changed = True
        if self.descriptor in ready:
            changed = self._drain() or changed
        return changed

    def _drain(self) -> bool:
        matched = False
        while True:
            try:
                data = os.read(self.descriptor, 65536)
            except BlockingIOError:
                return matched
            except OSError:
                return True
            if not data:
                return matched
            offset = 0
            while offset + HEADER.size <= len(data):
                handle, mask, _cookie, length = HEADER.unpack_from(data, offset)
                name = data[offset + HEADER.size:offset + HEADER.size + length].split(b"\0", 1)[0]
                offset += HEADER.size + length
                if mask & IN_Q_OVERFLOW:
                    matched = True  # Lost events: report a change so the caller looks.
                    continue
                wanted = self.names.get(handle, set())
                if wanted is None or os.fsdecode(name) in wanted:
                    matched = True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for descriptor in (self.descriptor, self.wake_read, self.wake_write):
            with contextlib.suppress(OSError):
                os.close(descriptor)


def open_watch() -> Watch | None:
    """A new watch, or None where inotify is unavailable (the caller keeps polling)."""
    library = _library()
    if library is None:
        return None
    descriptor = library.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
    if descriptor < 0:
        return None
    return Watch(descriptor, library)


def signature(path: Path) -> tuple[int, int, int, int] | None:
    """The identity of a file's current content as far as a stat shows it; None when it is missing."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
