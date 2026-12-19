"""Code, sources and tools that the checks of Python sessions and snapshots share."""

from __future__ import annotations

import threading
from collections.abc import Callable

import wasiverse

# A turn that never ends on its own: only a limit, a cancel or a close stops it.
LOOP = "while True:\n    pass\n"

# A limit that is never reached but makes each call count its fuel.
FUEL = 10**12

# The eight bytes every PNG file starts with.
PNG = b"\x89PNG\r\n\x1a\n"


def handler_writing(path: str, text: str = "ran") -> str:
    """A turn's code that registers an exit handler writing `text` to `path`, so a check can
    tell from the host whether the program's shutdown ran."""
    return (
        "import atexit\n"
        "def _h():\n"
        f"    with open({path!r}, 'w') as f:\n"
        f"        f.write({text!r})\n"
        "atexit.register(_h)\n"
    )


def blocking_tool(started: threading.Event, release: threading.Event) -> Callable[[], str]:
    """A tool named `block` that says it was entered and waits until the check lets it go."""

    def block() -> str:
        """Block until the check releases it."""
        started.set()
        release.wait(60)
        return "ok"

    return block


class LoggingSource:
    """A writable source that keeps its files in a dict and logs every write it is given, so a
    check can see when the program's bytes reached it."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.log: list[tuple[str, str, bytes]] = []
        self.paths: list[str] = []

    def writes(self, path: str) -> list[bytes]:
        """Every write given for `path`, in order, the empty one a create makes included."""
        return [data for method, p, data in self.log if method == "write" and p == path]

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        self.paths.append(path)
        if path == "/":
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | wasiverse.Errno:
        self.paths.append(path)
        if path != "/":
            return wasiverse.Errno.ENOTDIR
        return [(name[1:], "file") for name in sorted(self.files)]

    def read(self, path: str) -> bytes | wasiverse.Errno:
        self.paths.append(path)
        return self.files.get(path, wasiverse.Errno.ENOENT)

    def write(self, path: str, data: bytes) -> None:
        self.paths.append(path)
        self.files[path] = bytes(data)
        self.log.append(("write", path, bytes(data)))

    def mkdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def remove(self, path: str) -> None:
        self.files.pop(path, None)
        self.log.append(("remove", path, b""))

    def rmdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def rename(self, src: str, dst: str) -> None:
        self.files[dst] = self.files.pop(src)
        self.log.append(("rename", f"{src} {dst}", b""))
