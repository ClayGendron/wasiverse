"""Put the `wasiverse` command into a wheel maturin built without it.

    python3 -I release/pack_wheel.py <wheel> <binary> [--out <folder>]

The command lands in the wheel's scripts folder, `<name>-<version>.data/scripts/wasiverse` (with
`.exe` when the binary's name has it), with mode 755, so an installer puts it on the path as it
does any script. `RECORD` gains the file's line (its urlsafe-base64 SHA-256 and its size);
`RECORD`'s own line stays without a hash, as the wheel format asks.

The binary is added once it is built, so the wheel carries the very bytes the release ships
elsewhere. The new wheel replaces the old one under the same name (in `--out` when given). The
output depends only on the inputs: members keep maturin's order with the script before the
`.dist-info` folder, and every member gets one fixed timestamp. A wheel that already holds the
command is refused, and so is one without `LICENSE` and `THIRD-PARTY-NOTICES.md` in its
`.dist-info/licenses/`. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import sys
import zipfile
from pathlib import Path

FIXED_TIME = (1980, 1, 1, 0, 0, 0)
SCRIPT_MODE = 0o100755
FILE_MODE = 0o100644
REQUIRED_LICENCES = ("LICENSE", "THIRD-PARTY-NOTICES.md")


class PackError(Exception):
    """A wheel or binary this script will not pack."""


def _record_hash(data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
    return "sha256=" + digest.decode("ascii")


def _dist_info(names: list[str]) -> str:
    found = {n.split("/", 1)[0] for n in names if n.split("/", 1)[0].endswith(".dist-info")}
    if len(found) != 1:
        raise PackError(f"the wheel holds {len(found)} .dist-info folders, not one")
    return found.pop()


def pack(wheel: bytes, binary: bytes, binary_name: str) -> bytes:
    """The bytes of `wheel` with `binary` added as the script `binary_name`."""
    with zipfile.ZipFile(io.BytesIO(wheel)) as src:
        infos = src.infolist()
        names = [i.filename for i in infos]
        dist_info = _dist_info(names)
        stem = dist_info.removesuffix(".dist-info")
        script = f"{stem}.data/scripts/{binary_name}"
        if any(n.endswith(f"/scripts/{binary_name}") for n in names):
            raise PackError(f"the wheel already holds {binary_name}")
        record_name = f"{dist_info}/RECORD"
        if record_name not in names:
            raise PackError("the wheel has no RECORD")
        # The command is a binary package's own: it ships with the licence and the notices of
        # the code compiled into it, or not at all.
        for licence in REQUIRED_LICENCES:
            if f"{dist_info}/licenses/{licence}" not in names:
                raise PackError(f"the wheel has no {dist_info}/licenses/{licence}")
        members = {i.filename: (src.read(i), i.external_attr >> 16) for i in infos}
    rows = list(csv.reader(io.StringIO(members[record_name][0].decode("utf-8"))))
    rows = [r for r in rows if r and r[0] != record_name]
    rows.append([script, _record_hash(binary), str(len(binary))])
    rows.append([record_name, "", ""])
    out_record = io.StringIO()
    csv.writer(out_record, lineterminator="\n").writerows(rows)

    order = [n for n in names if not n.startswith(dist_info + "/")]
    order.append(script)
    order += [n for n in names if n.startswith(dist_info + "/") and n != record_name]
    order.append(record_name)
    members[script] = (binary, SCRIPT_MODE)
    members[record_name] = (out_record.getvalue().encode("utf-8"), FILE_MODE)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in order:
            data, mode = members[name]
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = ((mode or FILE_MODE) & 0xFFFF) << 16
            info.create_system = 3
            dst.writestr(info, data)
    return buf.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("wheel", type=Path)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--out", type=Path, help="folder for the new wheel (default: in place)")
    ns = parser.parse_args(argv)
    name = "wasiverse.exe" if ns.binary.name.endswith(".exe") else "wasiverse"
    try:
        packed = pack(ns.wheel.read_bytes(), ns.binary.read_bytes(), name)
    except (PackError, zipfile.BadZipFile, OSError) as e:
        print(f"pack_wheel: {e}", file=sys.stderr)
        return 1
    dest = (ns.out or ns.wheel.parent) / ns.wheel.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(packed)
    print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
