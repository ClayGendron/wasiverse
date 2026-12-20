"""Deterministically package runtime, upstream, Rust crate, and CPAN LICENSES into a zip bundle.

A Rust crate whose package carries no licence file gets a notice written from its Cargo.toml: its
name, version, authors, and repository, then the text of each licence its expression names, from
`guests/common/licence-texts/`. A NOTICE or COPYRIGHT file is no licence file, so a crate that
carries only those gets the written notice beside them. A crate that names no licence, or one
with no text there, stops the build with its name.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
# A crate's notice files are found by the names the build's own check holds them to.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from buildcheck import notices  # noqa: E402

COMMON_LICENSES = REPO_ROOT / "guests" / "common" / "LICENSES"
# The text of each licence a crate's Cargo.toml may name, by its SPDX identifier, for a crate whose
# package carries no licence file of its own.
LICENCE_TEXTS = REPO_ROOT / "guests" / "common" / "licence-texts"
# The line of a text that takes the crate's copyright holders.
COPYRIGHT_LINE = "Copyright (c) <year> <copyright holders>"
# Licences the build never takes when an expression offers a permissive choice beside them.
NEVER_ELECTED = ("GPL-", "LGPL-", "AGPL-")
# A crate of this project is its own code, under the project's licence.
OWN_CRATE = "wasiverse-"
FIXED_DATE = (2026, 1, 1, 0, 0, 0)

_NOTICE_PREFIXES = ("license", "licence", "copying", "notice", "copyright", "unlicense", "artistic")


def _is_notice_filename(name: str) -> bool:
    low = name.lower()
    if any(low.startswith(p) for p in _NOTICE_PREFIXES):
        return True
    return low in ("readme", "readme.md", "readme.txt", "meta.json", "meta.yml")


def _elected_spdx_note(expr: str) -> str:
    if "GPL" in expr and "Apache-2.0" in expr:
        return f"Apache-2.0 (elected from {expr}; zero GPL)"
    if "Artistic-1.0-Perl" in expr:
        return f"Artistic-1.0-Perl (elected from {expr}; zero GPL)"
    return expr


_SPDX_TOKEN = re.compile(r"\(|\)|[A-Za-z0-9.+-]+")


def _licences_named(expr: str) -> set[str]:
    """Each licence and exception an SPDX expression names, and the build must ship the text of.

    `OR` offers a choice, and a legacy `/` means the same. A choice that names a GPL-family
    licence is left out where a choice without one stands beside it, because the build never
    takes those. Every other choice is kept, so a reader may take any of them."""
    tokens: list[str] = _SPDX_TOKEN.findall(expr.replace("/", " OR "))
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def take() -> str:
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError(f"licence expression {expr!r} ends too soon")
        pos += 1
        return tokens[pos - 1]

    def choice() -> set[str]:
        branches = [every()]
        while peek() == "OR":
            take()
            branches.append(every())
        kept = [b for b in branches if not any(n.startswith(NEVER_ELECTED) for n in b)]
        return set().union(*(kept or branches))

    def every() -> set[str]:
        names = one()
        while peek() == "AND":
            take()
            names |= one()
        return names

    def one() -> set[str]:
        token = take()
        if token == "(":
            names = choice()
            if take() != ")":
                raise ValueError(f"licence expression {expr!r} has an unclosed '('")
            return names
        if token in ("AND", "OR", "WITH", ")"):
            raise ValueError(f"licence expression {expr!r} has {token!r} where a licence belongs")
        names = {token}
        if peek() == "WITH":
            take()
            names.add(take())
        return names

    found = choice()
    if peek() is not None:
        raise ValueError(f"licence expression {expr!r} has {peek()!r} left over")
    return found


def _written_notice(pkg: dict[str, Any], expr: str) -> bytes:
    """A notice for a crate whose package carries no licence file: what its Cargo.toml says of it,
    then the text of each licence its expression names."""
    named = _licences_named(expr)
    unknown = sorted(n for n in named if not (LICENCE_TEXTS / f"{n}.txt").is_file())
    if unknown:
        raise ValueError(
            f"licence expression {expr!r} names {', '.join(unknown)}, which has no text in "
            f"{LICENCE_TEXTS.relative_to(REPO_ROOT).as_posix()}/"
        )
    authors = ", ".join(pkg.get("authors") or [])
    holders = authors or f"the {pkg['name']} authors"
    lines = [
        f"{pkg['name']} {pkg['version']}",
        f"Licence: {expr}",
        f"Authors: {authors or '(none named)'}",
        f"Repository: {pkg.get('repository') or '(none named)'}",
        "",
        "The crate's package carries no licence file. This notice is written from its Cargo.toml:",
        "the text of each licence its expression names follows.",
        "",
    ]
    # In the order the expression names them, so the notice reads as the expression does.
    order = [t for t in _SPDX_TOKEN.findall(expr.replace("/", " OR ")) if t in named]
    for name in dict.fromkeys(order):
        text = (LICENCE_TEXTS / f"{name}.txt").read_text(encoding="utf-8")
        text = text.replace(COPYRIGHT_LINE, f"Copyright (c) {holders}")
        lines += [f"==== {name} ====", text.rstrip("\n"), ""]
    return "\n".join(lines).encode("utf-8")


def _crate_notices(pkg: dict[str, Any], pkg_dir: Path) -> list[tuple[str, bytes]]:
    """The notice files of one crate, by their name in its folder of the zip."""
    found: dict[str, bytes] = {}
    for child in sorted(pkg_dir.iterdir()):
        if child.is_file() and notices.is_notice_name(child.name):
            found[child.name] = child.read_bytes()
    named_file = pkg.get("license_file")
    if named_file:
        path = pkg_dir / named_file
        if not path.is_file():
            raise ValueError(f"its Cargo.toml names license-file {named_file!r}, which is absent")
        found.setdefault(path.name, path.read_bytes())
    expr = pkg.get("license")
    # A NOTICE or COPYRIGHT file names the holders and holds no terms. The terms are a file named
    # as a licence, or the file the Cargo.toml names when it gives no expression.
    if any(notices.is_licence_name(name) for name in found) or (named_file and not expr):
        return sorted(found.items())
    if not expr:
        raise ValueError("names no licence and carries no licence file")
    found["LICENSE.txt"] = _written_notice(pkg, expr)
    return sorted(found.items())


def _collect_cargo_notices(manifest_path: Path) -> list[tuple[str, bytes]]:
    proc = subprocess.run(
        [
            "cargo",
            "metadata",
            "--manifest-path",
            str(manifest_path),
            "--filter-platform",
            "wasm32-wasip1",
            "--format-version",
            "1",
            "--locked",
        ],
        cwd=manifest_path.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(proc.stdout)
    entries: list[tuple[str, bytes]] = []
    inventory_lines = ["# Third-party Rust crates resolved for wasm32-wasip1\n"]
    seen_pkgs: set[tuple[str, str]] = set()
    failures: list[str] = []
    for pkg in sorted(meta.get("packages", []), key=lambda p: (p["name"], p["version"])):
        key = (pkg["name"], pkg["version"])
        if key in seen_pkgs:
            continue
        seen_pkgs.add(key)
        lic = pkg.get("license") or pkg.get("license_file") or "UNKNOWN"
        inventory_lines.append(f"{pkg['name']} {pkg['version']}: {_elected_spdx_note(lic)}\n")
        if pkg["name"].startswith(OWN_CRATE):
            continue
        try:
            files = _crate_notices(pkg, Path(pkg["manifest_path"]).parent)
        except (OSError, ValueError) as err:
            failures.append(f"{pkg['name']} {pkg['version']}: {err}")
            continue
        for name, data in files:
            entries.append((f"crates/{pkg['name']}-{pkg['version']}/{name}", data))
    if failures:
        # A crate shipped without its licence's text is a broken build, never a skipped crate.
        raise SystemExit(
            "pack_notices: no notice for these crates:\n" + "\n".join(f"  {f}" for f in failures)
        )
    entries.append(("THIRD-PARTY-CRATES.txt", "".join(inventory_lines).encode("utf-8")))
    return entries


def _collect_cpan_notices(
    downloads_dir: Path, cpan_xs_file: Path, cpan_pure_file: Path
) -> list[tuple[str, bytes]]:
    tarballs: list[str] = []
    for list_file in (cpan_xs_file, cpan_pure_file):
        for raw in list_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            tarballs.append(line.split()[0])
    entries: list[tuple[str, bytes]] = []
    inv = [
        "# Bundled CPAN distributions (electing Artistic-1.0-Perl / MIT; zero GPL)\n",
    ]
    for tb_name in sorted(set(tarballs)):
        tb_path = downloads_dir / tb_name
        inv.append(f"{tb_name}: Artistic-1.0-Perl / MIT elected\n")
        dist_stem = tb_name.removesuffix(".tar.gz").removesuffix(".tgz")
        with tarfile.open(tb_path, "r:*") as tf:
            for member in sorted(tf.getmembers(), key=lambda m: m.name):
                if not member.isfile():
                    continue
                parts = Path(member.name).parts
                if len(parts) != 2:
                    continue
                fname = parts[1]
                if _is_notice_filename(fname):
                    fh = tf.extractfile(member)
                    if fh is not None:
                        entries.append((f"cpan/{dist_stem}/{fname}", fh.read()))
    entries.append(("CPAN-LICENSES.txt", "".join(inv).encode("utf-8")))
    return entries


def pack_notices(
    guest: str,
    out_zip: Path,
    *,
    include_rust: bool = False,
    cargo_manifest: Path | None = None,
    perl_cpan: tuple[Path, Path, Path] | None = None,
) -> dict[str, object]:
    guest_dir = REPO_ROOT / "guests" / guest / "LICENSES"
    if not guest_dir.is_dir():
        raise FileNotFoundError(f"missing {guest_dir}")
    entries: dict[str, bytes] = {}
    for p in sorted(COMMON_LICENSES.iterdir()):
        if not p.is_file():
            continue
        if p.name.startswith("rust-std-") and not include_rust:
            continue
        entries[f"runtime/{p.name}"] = p.read_bytes()
    for p in sorted(guest_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(guest_dir).as_posix()
            entries[f"{guest}/{rel}"] = p.read_bytes()
    if cargo_manifest is not None:
        for arc, data in _collect_cargo_notices(cargo_manifest):
            entries[arc] = data
    if perl_cpan is not None:
        for arc, data in _collect_cpan_notices(*perl_cpan):
            entries[arc] = data
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname in sorted(entries):
            zi = zipfile.ZipInfo(arcname, date_time=FIXED_DATE)
            zi.external_attr = 0o644 << 16
            zf.writestr(zi, entries[arcname])
    raw = out_zip.read_bytes()
    return {
        "path": str(out_zip),
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file_count": len(entries),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Pack deterministic guest licence notices zip.")
    ap.add_argument("guest")
    ap.add_argument("out_zip", type=Path)
    ap.add_argument("--rust", action="store_true")
    ap.add_argument("--cargo-manifest", type=Path, default=None)
    ap.add_argument(
        "--perl-cpan",
        nargs=3,
        metavar=("DOWNLOADS_DIR", "CPAN_XS", "CPAN_PURE"),
        type=Path,
        default=None,
    )
    ns = ap.parse_args()
    info = pack_notices(
        ns.guest,
        ns.out_zip,
        include_rust=ns.rust,
        cargo_manifest=ns.cargo_manifest,
        perl_cpan=tuple(ns.perl_cpan) if ns.perl_cpan else None,
    )
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
