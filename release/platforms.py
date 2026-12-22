"""The six platforms wasiverse is released for, in one table.

    python3 -I release/platforms.py (list | matrix)

Each row names one platform four ways. `name` is the platform's name in the release: the folder
of its npm package under `crates/wasiverse-node/npm/` (published as `@wasiverse/native-<name>`),
the platform of its precompiled modules in the catalog, and the row's name in every job of the
release workflow. `target` is its Rust target, which names its archive and its bare binary.
`runner` is the GitHub runner that builds, packs, and tests it. `uv_sha256` is the SHA-256 of the
uv the workflow installs on that runner.

The release scripts import this table. `matrix` prints it as the JSON a workflow's matrix reads,
so no workflow repeats it. A Linux row there names the oldest glibc its files run on. `list` prints
one line per platform, its name and its Rust target separated by a tab, for the workflow's own
loops.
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
    uv_sha256: str


PLATFORMS: tuple[Platform, ...] = (
    Platform(
        "linux-x86_64",
        "x86_64-unknown-linux-gnu",
        "ubuntu-24.04",
        "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f",
    ),
    Platform(
        "linux-aarch64",
        "aarch64-unknown-linux-gnu",
        "ubuntu-24.04-arm",
        "4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403",
    ),
    Platform(
        "macos-x86_64",
        "x86_64-apple-darwin",
        "macos-15-intel",
        "b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66",
    ),
    Platform(
        "macos-aarch64",
        "aarch64-apple-darwin",
        "macos-15",
        "743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73",
    ),
    Platform(
        "windows-x86_64",
        "x86_64-pc-windows-msvc",
        "windows-2025",
        "a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a",
    ),
    Platform(
        "windows-aarch64",
        "aarch64-pc-windows-msvc",
        "windows-11-arm",
        "09f47edf90726084a70f9426f6e3ca4f46e9bf7cbf23b1716ec64d60b055fae3",
    ),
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
                "glibc_floor": GLIBC_FLOOR if p.name.startswith("linux-") else "",
            }
            for p in PLATFORMS
        ]
        print(json.dumps({"include": rows}))
        return 0
    if args != ["list"]:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    for p in PLATFORMS:
        print(f"{p.name}\t{p.target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
