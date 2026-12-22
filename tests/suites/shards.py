"""The suites' shards: `shards.toml`, read with the standard library alone.

The release workflow's planning step runs this file with the system Python, before any
environment is installed (`python3 -I tests/suites/shards.py --list`), to make one job
for each shard, so it imports nothing but the standard library. Names after `--list` are the
programs whose shards it lists, and none means every program's.
"""

from __future__ import annotations

import json
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

SHARD_LIST = Path(__file__).resolve().parent / "shards.toml"
# The shard that runs no group: it checks that every plan is well formed instead.
META = "upstream-meta"


@dataclass(frozen=True)
class Shard:
    name: str
    groups: tuple[str, ...]
    minutes: float | None = None
    program: str = "python"


def load(path: Path = SHARD_LIST) -> dict[str, Shard]:
    """Every shard, in the file's order."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    return {
        name: Shard(name, tuple(s.get("groups", ())), s.get("minutes"), s.get("program", "python"))
        for name, s in raw.get("shard", {}).items()
    }


def names(programs: list[str]) -> list[str]:
    """The shards of `programs`, or every shard when none is named. None when one has no shard."""
    shards = load().values()
    if not {s.program for s in shards}.issuperset(programs):
        return []
    return [s.name for s in shards if not programs or s.program in programs]


def errors(shards: dict[str, Shard], groups: set[str]) -> list[str]:
    """The list is whole: the meta shard first, with no group; every other shard names at least
    one group; and every group of every plan is in exactly one shard."""
    found: list[str] = []
    if next(iter(shards), None) != META or shards[META].groups:
        found.append(f"the first shard is not {META}, with no groups")
    seen: dict[str, str] = {}
    for s in shards.values():
        if s.name != META and not s.groups:
            found.append(f"shard {s.name} names no group")
        for g in s.groups:
            if g in seen:
                found.append(f"group {g} is in both {seen[g]} and {s.name}")
            seen[g] = s.name
            if g not in groups:
                found.append(f"shard {s.name} names {g}, which no plan has")
    found += [f"group {g} is in no shard" for g in sorted(groups - set(seen))]
    return found


def main(argv: list[str]) -> int:
    if argv[:1] != ["--list"]:
        print("usage: shards.py --list [PROGRAM ...]", file=sys.stderr)
        return 2
    found = names(argv[1:])
    if not found:
        print(f"error: not every one of {' '.join(argv[1:])} has a shard", file=sys.stderr)
        return 1
    print(json.dumps(found))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
