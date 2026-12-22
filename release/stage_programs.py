"""Fetch every program the catalog pins and put it where the tests and the compile step read it.

    uv run --no-project python -I release/stage_programs.py [--catalog <file>]
        [--tree <folder> | --assets <folder>]

Python's files go to `build/artifacts` and every other program's to `build/guests`, by the names a
build gives them. Each file comes from the release its program names and is held to the catalog's
SHA-256 before it is put in place, packed and unpacked. A file already there with the pinned bytes
is kept. With `--assets`, each file is put in that one folder instead, as the release names and
packs it, for the command's own `download --from`. Compiled files are left out. Standard library
only, on Python 3.14 or later, whose library reads zstd.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from compression import zstd

ROOT = Path(__file__).resolve().parent.parent
PYTHON_NAMES = {"python-MANIFEST": "MANIFEST", "python-SHA256SUMS": "SHA256SUMS"}
TRIES = 4


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fetch(url: str) -> bytes:
    """The bytes at `url`. A server's fault or a broken connection is tried again."""
    for attempt in range(1, TRIES + 1):
        try:
            with urllib.request.urlopen(url, timeout=60) as answer:
                return bytes(answer.read())
        except urllib.error.HTTPError as fault:
            if fault.code < 500 or attempt == TRIES:
                raise
        except OSError:
            if attempt == TRIES:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def _hold(asset: str, data: bytes, pinned: str) -> None:
    if (got := _sha256(data)) != pinned:
        raise ValueError(f"{asset} is {got}, and the catalog pins {pinned}")


def stage(tree: Path, program: str, address: str, file: dict[str, Any]) -> str:
    """Put one pinned file in place, and say what was done."""
    asset, pinned = str(file["asset_name"]), str(file["sha256"])
    if program == "python":
        place = tree / "build" / "artifacts" / PYTHON_NAMES.get(asset, asset)
    else:
        place = tree / "build" / "guests" / Path(str(file["local_path"])).name
    packed_place = place.with_name(f"{place.name}.zst") if asset.endswith(".zst") else None
    if place.is_file() and _sha256(place.read_bytes()) == pinned:
        if packed_place is None or packed_place.is_file():
            return f"{asset}: already in place"
    data = _fetch(f"{address}/{asset}")
    packed = data
    if packed_place is not None:
        _hold(asset, packed, str(file["compressed_sha256"]))
        data = zstd.decompress(packed)
    _hold(asset, data, pinned)
    place.parent.mkdir(parents=True, exist_ok=True)
    place.write_bytes(data)
    if packed_place is not None:
        packed_place.write_bytes(packed)
    return f"{asset}: fetched {len(packed)} bytes"


def keep(folder: Path, address: str, file: dict[str, Any]) -> str:
    """Put one pinned file in `folder` as its release holds it, and say what was done."""
    asset = str(file["asset_name"])
    data = _fetch(f"{address}/{asset}")
    _hold(asset, data, str(file.get("compressed_sha256") or file["sha256"]))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / asset).write_bytes(data)
    return f"{asset}: fetched {len(data)} bytes"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, default=ROOT / "manifests" / "artifacts.toml")
    parser.add_argument("--tree", type=Path, default=ROOT)
    parser.add_argument("--assets", type=Path)
    ns = parser.parse_args()
    catalog = tomllib.loads(ns.catalog.read_text(encoding="utf-8"))
    jobs = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for program in catalog["programs"]:
            tag = program.get("release_tag") or catalog["release_tag"]
            address = f"{catalog['base_url'].rstrip('/')}/{tag}"
            for file in program["files"]:
                if file["role"] == "cwasm":
                    continue
                if ns.assets:
                    jobs.append(pool.submit(keep, ns.assets, address, file))
                else:
                    jobs.append(pool.submit(stage, ns.tree, program["name"], address, file))
        try:
            for job in jobs:
                print(job.result(), flush=True)
        except (OSError, ValueError, zstd.ZstdError) as fault:
            pool.shutdown(cancel_futures=True)
            sys.exit(f"ERROR: {fault}")


if __name__ == "__main__":
    main()
