#!/usr/bin/env python3
"""Write a catalog that pins the same guest files as the one given and names no precompiled module.

The checks that run on the guests a release has just built serve those guests from one folder and
count every request. A catalog that names a precompiled module for the host makes the command fetch
that module as well, from a folder that does not hold it. A precompiled module is loaded where the
release downloads a program with the packed command.

    python3 -I release/catalog_without_precompiled.py <release catalog> <out>
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

FILE_HEADER = "[[programs.files]]"
PRECOMPILED_ROLE = 'role = "cwasm"'


def without_precompiled(text: str) -> str:
    """`text` with every file row of the precompiled role removed, and nothing else changed."""
    blocks = text.rstrip("\n").split("\n\n")
    kept = [
        block
        for block in blocks
        if not (block.startswith(FILE_HEADER) and PRECOMPILED_ROLE in block.splitlines())
    ]
    out = "\n\n".join(kept) + "\n"
    # The rows are cut as text, so the result is read back and held to the catalog it came from.
    expected = tomllib.loads(text)
    for program in expected["programs"]:
        program["files"] = [f for f in program["files"] if f["role"] != "cwasm"]
        if not program["files"]:
            raise ValueError(f"'{program['name']}' pins no file besides its precompiled modules")
    if tomllib.loads(out) != expected:
        raise ValueError("the catalog is not laid out as the release writes it")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    source, dest = Path(argv[0]), Path(argv[1])
    try:
        out = without_precompiled(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as err:
        print(f"ERROR: {source}: {err}", file=sys.stderr)
        return 1
    dest.write_text(out, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
