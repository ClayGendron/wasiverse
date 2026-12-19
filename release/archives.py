"""The names of the wasiverse command's release files, and the archives that carry it.

    python3 -I release/archives.py names <version>
    python3 -I release/archives.py pack --version <v> --target <rust-target> --binary <file>
        --license <file> --readme <file> --notices <file> --out <folder>

Every platform the command is published for has one row here, named by its Rust target. A row's
archive is `wasiverse-<version>-<target>.tar.gz` (`.zip` on Windows) and its bare binary
`wasiverse-<version>-<target>` (`.exe` on Windows). Every other step of the release, binstall's
address in the crate's metadata and the install scripts use these names, so this module is the one
place they are spelled.

An archive holds four files at its top level, with no folder: `wasiverse` (`wasiverse.exe` on
Windows) at mode 755, then `LICENSE`, `README.md` and `THIRD-PARTY-NOTICES.md` at mode 644. binstall
finds the command at the top level, and the install scripts extract that one member by name. The
bytes depend only on the inputs: a fixed order, one fixed timestamp, no owner names, and a gzip
header with no name or time. `names` prints one line per row: the target, the archive's name and
the binary's name, separated by tabs.

Each row also names its npm platform package, by its folder under `crates/wasiverse-node/npm/`,
and says whether it has a wheel (every row has one). `same` reads one row's packed files, the
bare binary, the archive, the wheel and the npm package, and passes only when the command inside
each has the bare binary's SHA-256: one build, one set of bytes, whichever way a user installs it.
Standard library only.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import re
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path

# The platforms the command is published for, by Rust target.
TARGETS: tuple[str, ...] = (
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "x86_64-apple-darwin",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
)

# Each row's npm platform package, by its folder under crates/wasiverse-node/npm/.
NPM_FOLDERS: dict[str, str] = {
    "x86_64-unknown-linux-gnu": "linux-x86_64",
    "aarch64-unknown-linux-gnu": "linux-aarch64",
    "x86_64-unknown-linux-musl": "linux-x86_64-musl",
    "aarch64-unknown-linux-musl": "linux-aarch64-musl",
    "x86_64-apple-darwin": "macos-x86_64",
    "aarch64-apple-darwin": "macos-aarch64",
    "x86_64-pc-windows-msvc": "windows-x86_64",
    "aarch64-pc-windows-msvc": "windows-aarch64",
}

# 1980-01-01 00:00:00 UTC, the earliest time a zip member can carry; tar members carry the same.
FIXED_EPOCH = 315532800
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
BINARY_MODE = 0o755
PAPER_MODE = 0o644
PAPERS = ("LICENSE", "README.md", "THIRD-PARTY-NOTICES.md")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+-]*")


def is_windows(target: str) -> bool:
    return target.endswith("-windows-msvc")


def _check(version: str, target: str) -> None:
    if target not in TARGETS:
        raise ValueError(f"{target} is not a target the command is published for")
    if not VERSION.fullmatch(version):
        raise ValueError(f"{version!r} is not a version")


def archive_name(version: str, target: str) -> str:
    """The release's archive of the command for `target`."""
    _check(version, target)
    return f"wasiverse-{version}-{target}" + (".zip" if is_windows(target) else ".tar.gz")


def binary_name(version: str, target: str) -> str:
    """The release's bare binary of the command for `target`."""
    _check(version, target)
    return f"wasiverse-{version}-{target}" + (".exe" if is_windows(target) else "")


def member_name(target: str) -> str:
    """The command's name inside its archive."""
    return "wasiverse.exe" if is_windows(target) else "wasiverse"


def has_wheel(target: str) -> bool:
    """Whether the row publishes a wheel: every row does."""
    _check("0", target)
    return True


def npm_folder(target: str) -> str:
    """The row's npm platform package, by its folder under crates/wasiverse-node/npm/."""
    _check("0", target)
    return NPM_FOLDERS[target]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _command_in_archive(target: str, data: bytes) -> bytes:
    if is_windows(target):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return z.read(member_name(target))
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        found = t.extractfile(member_name(target))
        if found is None:
            raise ValueError(f"the archive's {member_name(target)} is not a file")
        return found.read()


def _command_in_wheel(target: str, data: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        scripts = [n for n in z.namelist() if n.endswith(f".data/scripts/{member_name(target)}")]
        if len(scripts) != 1:
            raise ValueError(f"the wheel holds {len(scripts)} copies of the command, not one")
        return z.read(scripts[0])


def _wheel_record_problems(target: str, data: bytes, binary: bytes) -> list[str]:
    """What the wheel says of its command that is not the bare binary: the mode an installer
    gives the script, and the hash RECORD gives it, which an installer checks."""
    import base64
    import csv

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        scripts = [n for n in names if n.endswith(f".data/scripts/{member_name(target)}")]
        records = [n for n in names if n.endswith(".dist-info/RECORD")]
        if len(scripts) != 1 or len(records) != 1:
            return ["wheel: no single command and RECORD to read"]
        problems = []
        mode = (z.getinfo(scripts[0]).external_attr >> 16) & 0o777
        if mode != 0o755:
            problems.append(f"wheel: the command's mode is {oct(mode)}, not 0o755")
        want = "sha256=" + (
            base64.urlsafe_b64encode(hashlib.sha256(binary).digest()).rstrip(b"=").decode()
        )
        rows = csv.reader(io.StringIO(z.read(records[0]).decode("utf-8")))
        given = [row[1] for row in rows if row and row[0] == scripts[0]]
        if given != [want]:
            shown = ", ".join(given) or "no line"
            problems.append(f"wheel: RECORD gives the command {shown}; the bare binary is {want}")
        return problems


def _command_in_npm(target: str, data: bytes) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        found = t.extractfile(f"package/bin/{member_name(target)}")
        if found is None:
            raise ValueError(f"the npm package's bin/{member_name(target)} is not a file")
        return found.read()


def same_binary(
    target: str, binary: bytes, archive: bytes, npm: bytes, wheel: bytes | None
) -> list[str]:
    """One line for each packed copy of the command whose SHA-256 is not the bare binary's, or
    that is missing; none when every copy is the same bytes. The wheel's command must also have
    mode 755 and its RECORD line the bare binary's hash. A row with a wheel must be given it, and
    a row without one must not."""
    _check("0", target)
    want = _sha256(binary)
    copies: list[tuple[str, bytes, Callable[[str, bytes], bytes]]] = [
        ("archive", archive, _command_in_archive),
        ("npm package", npm, _command_in_npm),
    ]
    if has_wheel(target) != (wheel is not None):
        what = "has a wheel and none was given" if has_wheel(target) else "has no wheel"
        return [f"{target} {what}"]
    if wheel is not None:
        copies.append(("wheel", wheel, _command_in_wheel))
    problems = []
    for what, data, read in copies:
        try:
            got = _sha256(read(target, data))
        except (ValueError, KeyError, OSError, tarfile.TarError, zipfile.BadZipFile) as e:
            problems.append(f"{what}: {e}")
            continue
        if got != want:
            problems.append(f"{what}: the command's SHA-256 is {got}, the bare binary's {want}")
        elif what == "wheel":
            problems += _wheel_record_problems(target, data, binary)
    return problems


def _tar_gz(members: list[tuple[str, bytes, int]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = FIXED_EPOCH
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.type = tarfile.REGTYPE
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=9, mtime=0) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def _zip(members: list[tuple[str, bytes, int]]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data, mode in members:
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100000 | mode) << 16
            info.create_system = 3
            z.writestr(info, data)
    return out.getvalue()


SUM_LINE = re.compile(r"([0-9a-f]{64}) [ *](\S+)")


def read_sums(text: str) -> dict[str, str]:
    """The digest of each file a `sha256sum` listing names. A malformed line, or a name listed
    twice, is refused."""
    sums: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = SUM_LINE.fullmatch(line.rstrip("\r"))
        if not m:
            raise ValueError(f"line {n} is not '<sha256>  <name>': {line!r}")
        digest, name = m.groups()
        if name in sums:
            raise ValueError(f"{name} is listed twice")
        sums[name] = digest
    return sums


def needed_sums(sums: dict[str, str], version: str, targets: list[str]) -> list[tuple[str, str]]:
    """`(archive name, digest)` for each of `targets`, in order; an archive `sums` lacks is
    refused, naming every one that is missing."""
    names = [archive_name(version, t) for t in targets]
    missing = [n for n in names if n not in sums]
    if missing:
        raise ValueError("the archive sums have no line for " + ", ".join(missing))
    return [(n, sums[n]) for n in names]


def make_archive(
    target: str, binary: bytes, license_: bytes, readme: bytes, notices: bytes
) -> bytes:
    """The bytes of `target`'s archive holding the command and its three papers."""
    _check("0", target)
    members = [(member_name(target), binary, BINARY_MODE)]
    members += [
        (n, d, PAPER_MODE) for n, d in zip(PAPERS, (license_, readme, notices), strict=True)
    ]
    return _zip(members) if is_windows(target) else _tar_gz(members)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    names = sub.add_parser("names", help="print each row's target, archive and binary name")
    names.add_argument("version")
    pack = sub.add_parser("pack", help="make one archive")
    pack.add_argument("--version", required=True)
    pack.add_argument("--target", required=True)
    for flag in ("binary", "license", "readme", "notices", "out"):
        pack.add_argument(f"--{flag}", type=Path, required=True)
    same = sub.add_parser("same", help="check one row's packed copies of the command")
    same.add_argument("--target", required=True)
    for flag in ("binary", "archive", "npm"):
        same.add_argument(f"--{flag}", type=Path, required=True)
    same.add_argument("--wheel", type=Path)
    ns = parser.parse_args(argv)
    try:
        if ns.cmd == "same":
            binary = ns.binary.read_bytes()
            wheel = ns.wheel.read_bytes() if ns.wheel else None
            problems = same_binary(
                ns.target, binary, ns.archive.read_bytes(), ns.npm.read_bytes(), wheel
            )
            for line in problems:
                print(f"archives: {ns.target}: {line}", file=sys.stderr)
            if problems:
                return 1
            print(f"{ns.target}: every packed copy of the command is {_sha256(binary)}")
            return 0
        if ns.cmd == "names":
            for t in TARGETS:
                print(f"{t}\t{archive_name(ns.version, t)}\t{binary_name(ns.version, t)}")
            return 0
        name = archive_name(ns.version, ns.target)
        data = make_archive(
            ns.target,
            ns.binary.read_bytes(),
            ns.license.read_bytes(),
            ns.readme.read_bytes(),
            ns.notices.read_bytes(),
        )
    except (ValueError, OSError) as e:
        print(f"archives: {e}", file=sys.stderr)
        return 1
    ns.out.mkdir(parents=True, exist_ok=True)
    (ns.out / name).write_bytes(data)
    print(ns.out / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
