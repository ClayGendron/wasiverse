"""What the embedding tests share: an in-memory file provider that counts its own calls, the
same small tree it serves and a way to write that tree to disk, so a mount and a grant can be
given the same files and compared."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import wasiverse

# The tree both a mount and a grant serve: a file's bytes, or None for a folder.
TREE: dict[str, bytes | None] = {
    "/a.txt": b"hello, mount\n",
    "/b.txt": b"b\n",
    "/d": None,
    "/d/x.txt": b"x\n",
    "/e": None,
}

METHODS = ("stat", "list", "read", "write", "mkdir", "remove", "rmdir", "rename")
_UNSET = object()


def write_tree(root: Path, tree: Mapping[str, bytes | None] = TREE) -> Path:
    """Put `tree` on disk under `root`, and give `root` back."""
    root.mkdir(parents=True, exist_ok=True)
    for path, data in sorted(tree.items()):
        target = root / path.lstrip("/")
        if data is None:
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return root


class MemoryProvider:
    """A writable provider over an in-memory tree. It counts its own calls by method (all
    eight), records every path it is given in `paths` and every write-half call whole in `log`.
    It answers as a file system would: `read` of a folder is EISDIR, a path under a file is
    ENOTDIR. `answers` overrides one method on one path: an `Errno` is answered, an exception
    raised, and a callable called with the method's arguments. One provider may serve
    concurrent calls."""

    def __init__(self, tree: Mapping[str, bytes | None] = TREE) -> None:
        self.tree: dict[str, bytes | None] = dict(tree)
        self.calls: dict[str, int] = dict.fromkeys(METHODS, 0)
        self.paths: list[tuple[str, str]] = []
        self.log: list[tuple[Any, ...]] = []
        self.answers: dict[tuple[str, str], Any] = {}
        self._lock = threading.RLock()

    def _count(self, method: str, path: str, *more: Any) -> Any:
        with self._lock:
            self.calls[method] += 1
            self.paths.append((method, path))
            if method in METHODS[3:]:
                self.log.append((method, path, *more))
            answer = self.answers.get((method, path), _UNSET)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer) and not isinstance(answer, wasiverse.Errno):
            return answer(path, *more)
        return answer

    def total(self) -> int:
        return sum(self.calls.values())

    def writes(self, path: str | None = None) -> list[bytes]:
        """The data of every `write` call, in order (to one path, when given)."""
        return [e[2] for e in self.log if e[0] == "write" and (path is None or e[1] == path)]

    def _missing(self, path: str) -> wasiverse.Errno:
        parts = path.strip("/").split("/")
        for i in range(1, len(parts)):
            ancestor = "/" + "/".join(parts[:i])
            if self.tree.get(ancestor) is not None:
                return wasiverse.Errno.ENOTDIR
            if ancestor not in self.tree:
                return wasiverse.Errno.ENOENT
        return wasiverse.Errno.ENOENT

    def _parent(self, path: str) -> wasiverse.Errno | None:
        parent = path.rsplit("/", 1)[0] or "/"
        if self._is_dir(parent):
            return None
        return wasiverse.Errno.ENOTDIR if parent in self.tree else self._missing(parent)

    def _is_dir(self, path: str) -> bool:
        return path == "/" or (path in self.tree and self.tree[path] is None)

    def _children(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        return [p for p in self.tree if p.startswith(prefix)]

    def stat(self, path: str) -> Any:
        if (answer := self._count("stat", path)) is not _UNSET:
            return answer
        with self._lock:
            if self._is_dir(path):
                return wasiverse.Stat("dir")
            if path in self.tree:
                return wasiverse.Stat("file", size=len(self.tree[path] or b""))
            return self._missing(path)

    def list(self, path: str) -> Any:
        if (answer := self._count("list", path)) is not _UNSET:
            return answer
        with self._lock:
            if path in self.tree and self.tree[path] is not None:
                return wasiverse.Errno.ENOTDIR
            if not self._is_dir(path):
                return self._missing(path)
            prefix = path.rstrip("/") + "/"
            names = []
            for p, data in sorted(self.tree.items()):
                rest = p[len(prefix) :] if p.startswith(prefix) else None
                if rest and "/" not in rest:
                    names.append((rest, "dir" if data is None else "file"))
            return names

    def read(self, path: str) -> Any:
        if (answer := self._count("read", path)) is not _UNSET:
            return answer
        with self._lock:
            if self._is_dir(path):
                return wasiverse.Errno.EISDIR
            if path in self.tree:
                return self.tree[path]
            return self._missing(path)

    def write(self, path: str, data: bytes) -> Any:
        if (answer := self._count("write", path, data)) is not _UNSET:
            return answer
        with self._lock:
            if self._is_dir(path):
                return wasiverse.Errno.EISDIR
            if (refused := self._parent(path)) is not None:
                return refused
            self.tree[path] = bytes(data)
            return None

    def mkdir(self, path: str) -> Any:
        if (answer := self._count("mkdir", path)) is not _UNSET:
            return answer
        with self._lock:
            if self._is_dir(path) or path in self.tree:
                return wasiverse.Errno.EEXIST
            if (refused := self._parent(path)) is not None:
                return refused
            self.tree[path] = None
            return None

    def remove(self, path: str) -> Any:
        if (answer := self._count("remove", path)) is not _UNSET:
            return answer
        with self._lock:
            if self._is_dir(path):
                return wasiverse.Errno.EISDIR
            if path not in self.tree:
                return self._missing(path)
            del self.tree[path]
            return None

    def rmdir(self, path: str) -> Any:
        if (answer := self._count("rmdir", path)) is not _UNSET:
            return answer
        with self._lock:
            if path not in self.tree:
                return self._missing(path)
            if self.tree[path] is not None:
                return wasiverse.Errno.ENOTDIR
            if self._children(path):
                return wasiverse.Errno.ENOTEMPTY
            del self.tree[path]
            return None

    def rename(self, src: str, dst: str) -> Any:
        if (answer := self._count("rename", src, dst)) is not _UNSET:
            return answer
        with self._lock:
            if src not in self.tree:
                return self._missing(src)
            if (refused := self._parent(dst)) is not None:
                return refused
            folder = self.tree[src] is None
            if dst == src:
                return None
            if folder and dst.startswith(src + "/"):
                return wasiverse.Errno.EINVAL
            if dst in self.tree:
                if not folder and self.tree[dst] is None:
                    return wasiverse.Errno.EISDIR
                if folder and self.tree[dst] is not None:
                    return wasiverse.Errno.ENOTDIR
                if folder and self._children(dst):
                    return wasiverse.Errno.ENOTEMPTY
                del self.tree[dst]
            moved = {src: self.tree.pop(src)}
            for p in self._children(src):
                moved[dst + p[len(src) :]] = self.tree.pop(p)
            for p, data in moved.items():
                self.tree[p if p != src else dst] = data
            return None


def counts_host(provider: MemoryProvider) -> Any:
    """An `on_host_call` that answers any request with the provider's call counts as JSON, so a
    program can count the calls each of its steps made."""
    import json

    return lambda frame: json.dumps(provider.calls).encode()
