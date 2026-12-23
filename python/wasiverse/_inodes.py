"""The inode numbers of the files under one mount, whose provider gives none."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from wasiverse._mount_common import _path_ino


def _with_parents(name: str) -> Iterator[str]:
    """`name` and each folder over it, the mount's own folder left out."""
    while name and name != "/":
        yield name
        name = name.rpartition("/")[0]


@dataclass(slots=True)
class _Place:
    """A path whose file goes by a name that is not the path's own."""

    name: str
    # The name a file here would go by without this entry.
    own: str
    # Whether a file here was given the name. An entry made for a path with no file waits for
    # one, and is dropped once the path's own name is free.
    used: bool


class _Inodes:
    """Gives each file one number for as long as the program can tell it apart: across a rename
    of the file or of a folder over it, and while it is open after its path is gone.

    A number is a hash of the file's name, which is the path it was first seen at. So a file
    that never moves needs no entry here, and neither does what is under a folder that moved: it
    goes by the folder's name. An entry is held for a file or a folder that moved, and for a path
    whose own name a file that moved or an open file still goes by. It is dropped once no file
    and no open file needs it."""

    def __init__(self) -> None:
        self._places: dict[str, _Place] = {}
        # How many entries are at each path or under it, so a rename of a path with none under
        # it looks through no table.
        self._under: dict[str, int] = {}
        # How many entries and open files go by each name, or by one under it.
        self._going_by: dict[str, int] = {}
        # The path of each entry that waits for a file, by the name it keeps out of use.
        self._waiting: dict[str, str] = {}
        # Each open file's path, `None` once it has none, and its name.
        self._open: dict[int, tuple[str | None, str]] = {}

    def of(self, path: str) -> int:
        """The number of the file at `path`, which is there."""
        return _path_ino(self._name(path, used=True))

    def opened(self, handle: int, path: str) -> int:
        """The number of the file at `path`, which `handle` now holds open."""
        self.closed(handle)
        name = self._name(path, used=True)
        self._hold(name)
        self._open[handle] = (path, name)
        return _path_ino(name)

    def of_open(self, handle: int) -> int | None:
        """The number of the file `handle` holds open, or `None` for a handle not seen opened."""
        held = self._open.get(handle)
        return None if held is None else _path_ino(held[1])

    def in_open(self, handle: int, entry: str) -> int:
        """The number of `entry` in the folder `handle` holds open."""
        path, name = self._open.get(handle, ("", ""))
        if path is None:
            return _path_ino(f"{name}/{entry}")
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
        name = self._name(src, used=True)
        # Held while its entry moves, so the name is not given to a file made at `src` later.
        self._hold(name)
        self._leave(dst)
        moved = [(dst + at[len(src) :], self._take(at)) for at in self._at_or_under(src)]
        for handle, (at, held) in self._open.items():
            if at is not None and _is_at_or_under(at, src):
                self._open[handle] = (dst + at[len(src) :], held)
        own = self._name(dst)
        for at, place in moved:
            if at != dst:
                self._put(at, place)
            else:
                self._let_go(place.name)
        if name != own:
            self._hold(name)
            self._put(dst, _Place(name, own, used=True))
        self._settle(src)
        self._let_go(name)

    def _name(self, path: str, *, used: bool = False) -> str:
        """What the file at `path` goes by: the name of the nearest entry over it, with the rest
        of the path. With `used`, a file is there."""
        if self._places:
            for at in _with_parents(path):
                place = self._places.get(at)
                if place is not None:
                    if used and not place.used:
                        place.used = True
                        self._waiting.pop(place.own, None)
                    return place.name + path[len(at) :]
        return path

    def _at_or_under(self, path: str) -> list[str]:
        """The path of each entry at `path` or under it."""
        here = self._under.get(path, 0)
        if here == 0:
            return []
        if here == 1 and path in self._places:
            return [path]
        return [at for at in self._places if _is_at_or_under(at, path)]

    def _put(self, path: str, place: _Place) -> None:
        self._places[path] = place
        if not place.used:
            self._waiting[place.own] = path
        for over in _with_parents(path):
            self._under[over] = self._under.get(over, 0) + 1

    def _take(self, path: str) -> _Place:
        place = self._places.pop(path)
        if not place.used:
            del self._waiting[place.own]
        for over in _with_parents(path):
            _count_down(self._under, over)
        return place

    def _leave(self, path: str) -> None:
        """No file is at `path` or under it any more, but for those held open."""
        for at in self._at_or_under(path):
            self._let_go(self._take(at).name)
        for handle, (at_open, name) in self._open.items():
            if at_open is not None and _is_at_or_under(at_open, path):
                self._open[handle] = (None, name)

    def _settle(self, path: str) -> None:
        """Give `path`, which has no file and no entry, a name of its own for a file made there
        later, while another file goes by the one it would have."""
        own = self._name(path)
        if own not in self._going_by:
            return
        k = 1
        while (name := f"{own}\x00{k}") in self._going_by:
            k += 1
        self._hold(name)
        self._put(path, _Place(name, own, used=False))

    def _hold(self, name: str) -> None:
        for over in _with_parents(name):
            self._going_by[over] = self._going_by.get(over, 0) + 1

    def _let_go(self, name: str) -> None:
        free = [over for over in _with_parents(name) if _count_down(self._going_by, over)]
        for own in free:
            waiting = self._waiting.get(own)
            if waiting is not None:
                self._let_go(self._take(waiting).name)


def _is_at_or_under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")


def _count_down(counts: dict[str, int], key: str) -> bool:
    """Take one from `key`'s count, and say whether none is left."""
    left = counts[key] - 1
    if left:
        counts[key] = left
        return False
    del counts[key]
    return True
