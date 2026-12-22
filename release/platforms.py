"""The six platforms wasiverse is released for, in one table.

    python3 -I release/platforms.py (list | matrix | floor | bun <name>)

Each row names one platform. `name` is the platform's name in the release: the folder of its npm
package under `crates/wasiverse-node/npm/` (published as `@wasiverse/native-<name>`), the platform
of its precompiled modules in the catalog, and the name of its row in every job. `target` is its
Rust target, which names its archive and its bare binary. `runner` is the GitHub runner that
builds, packs, and tests it. `bun` is the pinned Bun its npm package is run under, empty where Bun
publishes none. `full_tests` marks one row of each system, which also runs the tests that compile
whole programs.

The release scripts import this table. `matrix` prints it as the JSON a workflow's matrix reads, so
no workflow repeats it. `list` prints one line per platform, its name and its Rust target separated
by a tab. `floor` prints the oldest glibc the Linux files run on, and `bun` one platform's Bun.
Standard library only, and Python 3.9 or later, as a runner's own Python runs it.
"""

from __future__ import annotations

import json
import sys
from typing import NamedTuple

GLIBC_FLOOR = "2.28"


class Platform(NamedTuple):
    name: str
    target: str
    runner: str
    bun: str
    full_tests: bool


PLATFORMS: tuple[Platform, ...] = (
    Platform(
        "linux-x86_64",
        "x86_64-unknown-linux-gnu",
        "ubuntu-24.04",
        "bun-v1.2.14-linux-x64.zip",
        True,
    ),
    Platform(
        "linux-aarch64",
        "aarch64-unknown-linux-gnu",
        "ubuntu-24.04-arm",
        "bun-v1.2.14-linux-aarch64.zip",
        False,
    ),
    Platform(
        "macos-x86_64",
        "x86_64-apple-darwin",
        "macos-15-intel",
        "bun-v1.2.14-darwin-x64.zip",
        False,
    ),
    Platform(
        "macos-aarch64",
        "aarch64-apple-darwin",
        "macos-15",
        "bun-v1.2.14-darwin-aarch64.zip",
        True,
    ),
    Platform(
        "windows-x86_64",
        "x86_64-pc-windows-msvc",
        "windows-2025",
        "bun-v1.2.14-windows-x64.zip",
        True,
    ),
    Platform("windows-aarch64", "aarch64-pc-windows-msvc", "windows-11-arm", "", False),
)

NAMES: tuple[str, ...] = tuple(p.name for p in PLATFORMS)
TARGETS: tuple[str, ...] = tuple(p.target for p in PLATFORMS)


def by_name(name: str) -> Platform:
    """The platform of that name; a name not in the table is refused."""
    for p in PLATFORMS:
        if p.name == name:
            return p
    raise ValueError(f"{name} is not a platform wasiverse is released for")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["matrix"]:
        rows = [
            {
                "platform": p.name,
                "runner": p.runner,
                "target": p.target,
                "full_tests": p.full_tests,
            }
            for p in PLATFORMS
        ]
        print(json.dumps({"include": rows}))
    elif args == ["list"]:
        for p in PLATFORMS:
            print(f"{p.name}\t{p.target}")
    elif args == ["floor"]:
        print(GLIBC_FLOOR)
    elif len(args) == 2 and args[0] == "bun" and args[1] in NAMES:
        print(by_name(args[1]).bun)
    else:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
