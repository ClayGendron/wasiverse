"""The inode numbers of the files under one mount, whose provider gives none."""

from __future__ import annotations

import hashlib
from typing import Any

from wasiverse._mount_common import _digest_ino, _ino_bytes

# The most folders deep a name may lead before a file that moves is given a new one. No path a
# program can spell is as deep, so only a file moved into place after place reaches it.
_DEEPEST = 2048


class _Name:
    """One part of a name files go by, under the parts before it. It is kept while a file goes by
    the name it ends, or by a longer one that begins with it."""

    __slots__ = ("copies", "deep", "hashed", "held", "over", "part", "parts", "waits")

    def __init__(self, over: _Name | None, part: str) -> None:
        self.over = over
        self.part = part
        self.parts: dict[str, _Name] = {}
        # How many entries, open files, and longer names keep this one.
        self.held = 0
        self.deep: int = 0 if over is None else over.deep + 1
        # The hash of the whole name to here, so a number costs what comes after it alone.
        self.hashed: Any = hashlib.sha256() if over is None else over.hashed.copy()
        if over is not None:
            self.hashed.update(_ino_bytes(f"/{part}"))
        # The entry that waits for a file, at the path whose own name this is.
        self.waits: _Spot | None = None
        # How many names were made from this one for other files at its path.
        self.copies = 0

    def number(self, rest: str = "") -> int:
        """The number of the file whose name is this one with `rest` after it."""
        hashed = self.hashed.copy()
        hashed.update(_ino_bytes(rest))
        return _digest_ino(hashed.digest())

    def find(self, rest: str) -> _Name | None:
        """The name that is this one with `rest` after it, if a file goes by it or under it."""
        name: _Name | None = self
        for part in rest.split("/")[1:]:
            if name is None:
                break
            name = name.parts.get(part)
        return name


class _Spot:
    """One part of a path that has an entry, or that leads to one. The entry gives the file there
    a name that is not the path's own."""

    __slots__ = ("name", "over", "own", "part", "spots")

    def __init__(self, over: _Spot | None, part: str) -> None:
        self.over = over
        self.part = part
        self.spots: dict[str, _Spot] = {}
        self.name: _Name | None = None
        # The path's own name, while the entry waits for a file. An entry made for a path with no
        # file is dropped once that name is free.
        self.own: _Name | None = None


class _Inodes:
    """Gives each file one number for as long as the program can tell it apart: across a rename
    of the file or of a folder over it, and while it is open after its path is gone.

    A number is a hash of the file's name, which is the path it was first seen at. So a file
    that never moves needs no entry here, and neither does what is under a folder that moved: it
    goes by the folder's name. An entry is held for a file or a folder that moved, and for a path
    whose own name a file that moved or an open file still goes by. It is dropped once no file
    and no open file needs it.

    Names and paths are each a tree of their parts, so a program that moves one folder over and
    over costs each call no more than the parts of its own path."""

    def __init__(self) -> None:
        self._names = _Name(None, "")
        self._spots = _Spot(None, "")
        self._renewed = 0
        # Each open file's path, `None` once it has none, and its name.
        self._open: dict[int, tuple[str | None, _Name]] = {}

    def of(self, path: str) -> int:
        """The number of the file at `path`, which is there."""
        name, rest = self._name(path, used=True)
        return name.number(rest)

    def opened(self, handle: int, path: str) -> int:
        """The number of the file at `path`, which `handle` now holds open."""
        self.closed(handle)
        name = self._keep(*self._name(path, used=True))
        self._open[handle] = (path, name)
        return name.number()

    def of_open(self, handle: int) -> int | None:
        """The number of the file `handle` holds open, or `None` for a handle not seen opened."""
        held = self._open.get(handle)
        return None if held is None else held[1].number()

    def in_open(self, handle: int, entry: str) -> int:
        """The number of `entry` in the folder `handle` holds open."""
        path, name = self._open.get(handle, ("", self._names))
        if path is None:
            return name.number(f"/{entry}")
        return self.of(f"{path.rstrip('/')}/{entry}")

    def closed(self, handle: int) -> None:
        held = self._open.pop(handle, None)
        if held is not None:
            self._let_go(held[1])

    def removed(self, path: str) -> None:
        """The file or the empty folder at `path` was removed."""
        self._leave(path)
        self._settle(path)

    def renamed(self, src: str, dst: str) -> None:
        """What was at `src` is now at `dst`, in place of what was there."""
        if src == dst:
            return
        name, rest = self._name(src, used=True)
        if name.deep + rest.count("/") > _DEEPEST:
            # Nothing else goes by a name with a NUL, which no path can hold.
            self._renewed += 1
            name, rest = self._names, f"/\x00{self._renewed}"
        # Held while its entry moves, so the name is not given to a file made at `src` later.
        name = self._keep(name, rest)
        self._leave(dst)
        moved = self._cut(src)
        for handle, (at, held) in self._open.items():
            if at is not None and _is_at_or_under(at, src):
                self._open[handle] = (dst + at[len(src) :], held)
        own = self._name(dst)
        if moved is None and own[0].find(own[1]) is not name:
            moved = _Spot(None, "")
        if moved is not None:
            before, moved.name = moved.name, None
            if own[0].find(own[1]) is not name:
                name.held += 1
                moved.name = name
            if moved.name is not None or moved.spots:
                self._graft(dst, moved)
            if before is not None:
                self._let_go(before)
        self._settle(src)
        self._let_go(name)

    def _name(self, path: str, *, used: bool = False) -> tuple[_Name, str]:
        """What the file at `path` goes by: the name of the nearest entry over it, and the rest
        of the path after it. With `used`, a file is there."""
        spot, name, rest = self._spots, self._names, path
        if not spot.spots:
            return name, rest
        nearest: _Spot | None = None
        at = 0
        for part in path.split("/")[1:]:
            under = spot.spots.get(part)
            if under is None:
                break
            spot, at = under, at + 1 + len(part)
            if spot.name is not None:
                nearest, name, rest = spot, spot.name, path[at:]
        if used and nearest is not None and nearest.own is not None:
            nearest.own.waits = None
            nearest.own = None
        return name, rest

    def _cut(self, path: str) -> _Spot | None:
        """Take the entries at `path` and under it out of the tree, as they are."""
        spot = self._spots
        for part in path.split("/")[1:]:
            under = spot.spots.get(part)
            if under is None:
                return None
            spot = under
        self._prune(spot)
        return spot

    def _prune(self, spot: _Spot) -> None:
        """Take `spot` out of the tree, and each part over it that then leads to no entry."""
        while spot.over is not None:
            over = spot.over
            del over.spots[spot.part]
            spot.over = None
            if over.spots or over.name is not None:
                break
            spot = over

    def _graft(self, path: str, spot: _Spot) -> None:
        """Put `spot`, which is in no tree, at `path`, which has no entry at it or under it."""
        over = self._spots
        *folders, spot.part = path.split("/")[1:]
        for part in folders:
            under = over.spots.get(part)
            if under is None:
                under = over.spots[part] = _Spot(over, part)
            over = under
        over.spots[spot.part] = spot
        spot.over = over

    def _leave(self, path: str) -> None:
        """No file is at `path` or under it any more, but for those held open."""
        for handle, (at, name) in self._open.items():
            if at is not None and _is_at_or_under(at, path):
                self._open[handle] = (None, name)
        left = self._cut(path)
        under = [] if left is None else [left]
        names = []
        while under:
            spot = under.pop()
            under.extend(spot.spots.values())
            if spot.name is not None:
                names.append(spot.name)
                spot.name = None
            if spot.own is not None:
                spot.own.waits = None
                spot.own = None
        for name in names:
            self._let_go(name)

    def _settle(self, path: str) -> None:
        """Give `path`, which has no file and no entry, a name of its own for a file made there
        later, while another file goes by the one it would have."""
        own = self._name(path)
        taken = own[0].find(own[1])
        if taken is None or taken.over is None:
            return
        beside = taken.over
        while True:
            taken.copies += 1
            part = f"{taken.part}\x00{taken.copies}"
            if part not in beside.parts:
                break
        spot = _Spot(None, "")
        spot.name, spot.own = self._keep(beside, f"/{part}"), taken
        taken.waits = spot
        self._graft(path, spot)

    def _keep(self, name: _Name, rest: str) -> _Name:
        """The name that is `name` with `rest` after it, kept for one more."""
        for part in rest.split("/")[1:]:
            under = name.parts.get(part)
            if under is None:
                under = name.parts[part] = _Name(name, part)
                name.held += 1
            name = under
        name.held += 1
        return name

    def _let_go(self, name: _Name) -> None:
        """Keep `name` for one fewer. Each part no file goes by any more is dropped, with the
        entry that waits at the path whose own name it was."""
        going = [name]
        while going:
            free: _Name | None = going.pop()
            while free is not None:
                free.held -= 1
                if free.held or free.over is None:
                    break
                del free.over.parts[free.part]
                spot, free.waits = free.waits, None
                if spot is not None:
                    spot.own = None
                    if spot.name is not None:
                        going.append(spot.name)
                    spot.name = None
                    if not spot.spots:
                        self._prune(spot)
                free = free.over


def _is_at_or_under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")
