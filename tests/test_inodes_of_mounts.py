"""The table that gives the files of a caller's mount their inode numbers, held to a disk's rules.

A model of a folder tree gives each file an identity of its own, as a disk gives it an inode. Long
random runs of creates, removals, renames, opens, closes, stats, and listings are made on both.
After each one, every file the program can reach, by a path or an open file, has the number it had
before, and no two have one number. Once every file and every open file is gone, the table is
empty again.
"""

from __future__ import annotations

import random
import tracemalloc

import pytest
from wasiverse._inodes import _Inodes


class Model:
    """A tree of files, each with an identity, beside the table under test."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.table = _Inodes()
        self.files: dict[str, tuple[int, bool]] = {}
        self.open: dict[int, int] = {}
        self.at: dict[int, str | None] = {}
        self.numbers: dict[int, int] = {}
        self.made = 0

    def folders(self) -> list[str]:
        return ["", *(p for p, (_, folder) in self.files.items() if folder)]

    def under(self, path: str) -> list[str]:
        return [p for p in self.files if p.startswith(f"{path}/")]

    def a_path(self) -> str:
        return f"{self.rng.choice(self.folders())}/{self.rng.choice('abc')}"

    def see(self, identity: int, number: int) -> None:
        """The program was given `number` for the file with `identity`."""
        assert self.numbers.setdefault(identity, number) == number

    def forget_the_gone(self) -> None:
        there = {identity for identity, _ in self.files.values()} | set(self.open.values())
        self.numbers = {i: n for i, n in self.numbers.items() if i in there}
        assert len(set(self.numbers.values())) == len(self.numbers)

    def create(self) -> None:
        path = self.a_path()
        if path not in self.files:
            self.made += 1
            self.files[path] = (self.made, self.rng.random() < 0.5)

    def remove(self) -> None:
        if self.files:
            path = self.rng.choice(list(self.files))
            if not self.under(path):
                self.gone(path)
                self.table.removed(path)

    def gone(self, path: str) -> None:
        del self.files[path]
        self.at = {h: None if p == path else p for h, p in self.at.items()}

    def rename(self) -> None:
        if not self.files:
            return
        src, dst = self.rng.choice(list(self.files)), self.a_path()
        if dst.startswith(f"{src}/") or src.startswith(f"{dst}/"):
            return
        there = self.files.get(dst)
        if dst != src:
            if there is not None and (there[1] != self.files[src][1] or self.under(dst)):
                return
            if there is not None:
                self.gone(dst)
            for old in [src, *self.under(src)]:
                new = dst + old[len(src) :]
                self.files[new] = self.files.pop(old)
                self.at = {h: new if p == old else p for h, p in self.at.items()}
        self.table.renamed(src, dst)

    def open_one(self) -> None:
        if self.files and len(self.open) < 6:
            path = self.rng.choice(list(self.files))
            self.made += 1
            identity = self.files[path][0]
            self.open[self.made], self.at[self.made] = identity, path
            self.see(identity, self.table.opened(self.made, path))

    def close_one(self) -> None:
        if self.open:
            handle = self.rng.choice(list(self.open))
            del self.open[handle], self.at[handle]
            self.table.closed(handle)

    def stat(self) -> None:
        if self.files:
            path = self.rng.choice(list(self.files))
            self.see(self.files[path][0], self.table.of(path))

    def list_open(self) -> None:
        for handle, path in self.at.items():
            if path is not None:
                for at in self.under(path):
                    name = at[len(path) + 1 :]
                    if "/" not in name:
                        self.see(self.files[at][0], self.table.in_open(handle, name))

    def check_all(self) -> None:
        for path, (identity, _) in self.files.items():
            self.see(identity, self.table.of(path))
        for handle, identity in self.open.items():
            number = self.table.of_open(handle)
            assert number is not None
            self.see(identity, number)
        self.forget_the_gone()

    def empty(self) -> None:
        for path in sorted(self.files, key=len, reverse=True):
            self.gone(path)
            self.table.removed(path)
        for handle in list(self.open):
            self.table.closed(handle)


@pytest.mark.parametrize("seed", range(40))
def test_every_file_keeps_one_number_of_its_own_and_the_table_empties(seed: int) -> None:
    model = Model(seed)
    steps = [
        model.create,
        model.create,
        model.remove,
        model.rename,
        model.rename,
        model.open_one,
        model.close_one,
        model.stat,
        model.list_open,
    ]
    # Some runs look at every file after each step, and some seldom, so a file is moved both
    # after its number was given out and before.
    seldom = seed % 2 * 0.97
    for _ in range(600):
        model.rng.choice(steps)()
        model.forget_the_gone()
        if model.rng.random() >= seldom:
            model.check_all()
    model.empty()
    table = model.table
    assert (table._spots.spots, table._names.parts, table._open) == ({}, {}, {})
    assert (table._names.held, table._names.copies) == (0, 0)


def test_a_program_that_writes_a_file_and_renames_it_into_place_leaves_no_trail() -> None:
    """The table holds what the files there need, not one entry for each rename made."""
    table = _Inodes()
    for n in range(1000):
        table.opened(1, f"/new{n}")
        table.closed(1)
        table.renamed(f"/new{n}", "/state")
        assert table.of("/state")
    assert len(table._spots.spots) <= 2


def test_a_folder_moved_round_and_round_costs_what_one_folder_costs() -> None:
    """A folder moved into the place of the one it was made in keeps its number, so what is made
    in it next is named under it, and so on each time round. What the table holds for that grows
    by one part of a name a round, up to a bound, and no name is held whole for each."""
    table = _Inodes()
    number = table.of("/a")
    tracemalloc.start()
    try:
        for _ in range(3000):
            number = table.of("/a/b")
            table.renamed("/a/b", "/t")
            table.removed("/a")
            table.renamed("/t", "/a")
        held, _most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert held < 3_000_000
    # The folder there and one made beside it are told apart, however far it has moved.
    assert table.of("/a") != table.of("/a/b") != table.of("/t") != table.of("/a")
    assert number != table.of("/t")


def test_a_file_moved_past_the_deepest_name_gets_a_number_no_other_file_has() -> None:
    table = _Inodes()
    seen = [table.of("/a")]
    for _ in range(5000):
        seen.append(table.of("/a/b"))
        table.renamed("/a/b", "/t")
        table.removed("/a")
        table.renamed("/t", "/a")
    assert len(set(seen)) == len(seen)
    table.removed("/a")
    assert (table._spots.spots, table._names.parts) == ({}, {})


def test_one_path_used_again_and_again_finds_a_free_name_at_once() -> None:
    """Each file made at one path and moved away keeps that path's name, so the next made there
    needs another. The names already given out are not all tried again to find it."""
    table = _Inodes()
    numbers = {table.of("/new")}
    for n in range(20_000):
        table.renamed("/new", f"/kept{n}")
        numbers.add(table.of("/new"))
    assert len(numbers) == 20_001
