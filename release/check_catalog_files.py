"""Hold a folder of a release's files to the catalog that every download is checked against.

    uv run --no-project python -I release/check_catalog_files.py --catalog <artifacts.toml>
        --files <folder>

Each file the catalog pins must be in the folder, by its release name, with the SHA-256 a download
would ask for, packed where it is packed. Exits 1 naming each file that is not. Standard library
only.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--files", type=Path, required=True)
    ns = parser.parse_args()
    catalog = tomllib.loads(ns.catalog.read_text(encoding="utf-8"))
    pinned = [file for program in catalog["programs"] for file in program["files"]]
    faults = 0
    for file in pinned:
        path = ns.files / file["asset_name"]
        want = file.get("compressed_sha256") or file["sha256"]
        got = "absent"
        if path.is_file():
            with path.open("rb") as handle:
                got = hashlib.file_digest(handle, "sha256").hexdigest()
        if got != want:
            print(f"ERROR: {path.name} is {got}, and the catalog pins {want}", file=sys.stderr)
            faults += 1
    if not faults:
        print(f"the folder holds the {len(pinned)} files the catalog pins")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main())
