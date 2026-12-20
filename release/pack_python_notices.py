"""Pack the Python set's notices folder into the zip a release ships as python-notices.zip.

    python3 -I release/pack_python_notices.py <LICENSES folder> <zip> [--catalog <artifacts.toml>]

Every file under the folder goes in, by its path below the folder with `/` between the parts,
in the order of those parts. Each entry has one fixed time, mode 644 and a Unix maker, and its
bytes are stored as they are, not compressed, so neither the files' times, modes or order on
disk nor the system or compression library that packs them changes the zip. Stored is what the
release has always shipped: zipfile keeps the type of an entry made by hand, whatever the
archive's own compression says.

With `--catalog`, the zip is held to the SHA-256 and size that catalog pins for
python-notices.zip, and a zip that differs, or a catalog that pins none, stops with the reason.
Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tomllib
import zipfile
from pathlib import Path

ASSET = "python-notices.zip"
FIXED_TIME = (2026, 1, 1, 0, 0, 0)
FILE_MODE = 0o644
# The maker zipfile writes on any system but Windows; Windows would write 0, MS-DOS.
UNIX = 3


def notices_files(folder: Path) -> list[tuple[str, Path]]:
    """Each file under `folder` with its path below it, in the order of the path's parts."""
    found = [p for p in folder.rglob("*") if p.is_file()]
    named = [(p.relative_to(folder).as_posix(), p) for p in found]
    return sorted(named, key=lambda item: item[0].split("/"))


def pack(folder: Path, out: Path) -> int:
    """Write the zip of `folder` to `out`; the number of files it holds."""
    if not folder.is_dir():
        raise SystemExit(f"ERROR: missing Python LICENSES directory at {folder}")
    files = notices_files(folder)
    if not files:
        raise SystemExit(f"ERROR: Python LICENSES directory {folder} is empty")
    with zipfile.ZipFile(out, "w") as zf:
        for name, path in files:
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = UNIX
            info.external_attr = FILE_MODE << 16
            zf.writestr(info, path.read_bytes())
    return len(files)


def pinned(catalog: Path) -> tuple[str, int] | None:
    """The SHA-256 and size `catalog` pins for Python's notices, or None when it pins none."""
    doc = tomllib.loads(catalog.read_text(encoding="utf-8"))
    for program in doc.get("programs", []):
        if program.get("name") != "python":
            continue
        for item in program.get("files", []):
            if item.get("asset_name") == ASSET:
                return str(item["sha256"]), int(item["size_bytes"])
    return None


def pin_fault(out: Path, catalog: Path) -> str | None:
    """Why the zip at `out` is not the one `catalog` pins, or None when it is."""
    pin = pinned(catalog)
    if pin is None:
        return f"{catalog} pins no {ASSET} for python"
    data = out.read_bytes()
    got = (hashlib.sha256(data).hexdigest(), len(data))
    if got != pin:
        return (
            f"{out} is {got[0]} ({got[1]} bytes), and {catalog} pins {pin[0]} ({pin[1]} bytes): "
            "the set's notices are not the ones the catalog's release packed"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", type=Path, help="the Python set's LICENSES folder")
    parser.add_argument("out", type=Path, help="the zip to write")
    parser.add_argument("--catalog", type=Path, help="a catalog whose pin the zip must meet")
    args = parser.parse_args(argv)
    count = pack(args.folder, args.out)
    print(f"Packed {count} Python licence/source files into {args.out}")
    if args.catalog is not None:
        fault = pin_fault(args.out, args.catalog)
        if fault is not None:
            print(f"ERROR: {fault}", file=sys.stderr)
            return 1
        print(f"{args.out} is the {ASSET} {args.catalog} pins")
    return 0


if __name__ == "__main__":
    sys.exit(main())
