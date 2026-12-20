"""The license notices a built program ships: one for every component inside it.

The Python program's notices are one file per component, `<component>.txt`, in its set's
`LICENSES/` folder or the `python-notices.zip` the release packs from it. Each is made of parts,
each headed by a line `==== <label> ====`. A component is each `package` line of the set's
MANIFEST, under the name its notice takes, and each library linked in that no package line
names. A package's notice opens with a part `==== <name> <version> ====`, the version the
MANIFEST lists, so a notice left from another build is found. Each Rust crate the set links has
an `x-rust-crate <crate> <version> <component>` line in the MANIFEST, and a part in that
component's notice whose label starts with the crate's name and version. Every set links Rust,
so every MANIFEST lists at least one crate. Some notices must also carry the licences of code
their package vendors or adapts, because compiling to bytecode drops the comments that held them;
`VENDORED` names words each such notice must hold. tqdm's licence asks that its source travel
with the program, so the notices carry its pinned wheel too.

Every other program ships a notices zip packed by `guests/common/pack_notices.py`: the runtime's
notices under `runtime/`, the program's own under `<program>/`, a notice folder for each Rust
crate its `THIRD-PARTY-CRATES.txt` lists, and one for each CPAN distribution its
`CPAN-LICENSES.txt` lists. A crate's folder holds a file named as a licence or a notice, or the
licence file its Cargo.toml names; a README alone is no notice. A CPAN distribution's folder may
hold only its README and META files, since a Perl distribution states its licence there. A
program that bundles crates or distributions must carry its list, and the list must name
something: a missing list would otherwise leave nothing to check.

The release runs this rule on the files it is about to publish, through the command line at
the end of this module for Python's zip, and through `built_program_errors` in
`guests/_verify_oracles.py` for every other program's.

Standard library only, like every check under `scripts/buildcheck`.
"""

from __future__ import annotations

import io
import re
import sys
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path

# A package whose notice takes another name than its MANIFEST line.
RENAMED = {"sqlite-autoconf": "sqlite", "rust-std": "rust"}
# Linked into the Python program, but named by no package line.
LINKED = ("cpython", "wasi-libc", "llvm-runtimes")
# Words a notice must hold, for the licences of the code its package vendors, adapts, or
# compiles in beside its own.
VENDORED: dict[str, tuple[str, ...]] = {
    # hashlib's HACL* code, which CPython's own licence does not name
    "cpython": ("HACL* Contributors",),
    # the fast_float code pandas' CSV reader compiles in
    "pandas": ("fast_float",),
    # Agg, compiled in, and the fonts that travel with Matplotlib's data
    "matplotlib": ("agg24-svn/src/copying", "LICENSE_DEJAVU", "LICENSE_STIX"),
    # GIST's notice, for contourpy's oldest contour code
    "contourpy": ("LICENSE_YORICK",),
    "seaborn": (
        "licences/APPDIRS_LICENSE",
        "licences/HUSL_LICENSE",
        "licences/NUMPYDOC_LICENSE",
        "licences/PACKAGING_LICENSE",
        "licences/SCIPY_LICENSE",
    ),
    "sympy": ("sympy/parsing/latex/LICENSE.txt",),
    "tqdm": ("Mozilla Public License Version 2.0",),
    "scikit-learn": (
        "Chih-Chung Chang and Chih-Jen Lin",
        "Renato de Pontes Pereira",
        "Donald Stufft",
        "Austin Appleby",
        "Python Software Foundation",
        "derived from pytest",
        "Leland McInnes",
        "CC BY 4.0",
    ),
    "statsmodels": (
        "mne-python",
        "NumpyDoc",
        "Peter John Acklam",
        "NETLIB",
        "Flavio Coelho",
        "Mohammadi",
    ),
    "reportlab": ("Tyler C. Sarna", "Adobe"),
    "scipy": ("LICENSES_bundled.txt",),
    "openblas": ("lapack-netlib/LICENSE",),
    # LGPL-3.0, which builds on the GPL's text
    "cairosvg": ("GNU LESSER GENERAL PUBLIC LICENSE", "GNU GENERAL PUBLIC LICENSE"),
    "fpdf2": ("GNU LESSER GENERAL PUBLIC LICENSE", "GNU GENERAL PUBLIC LICENSE"),
}
PART_HEADER = b"==== "
# A crate of this project is its own code, under the project's licence.
OWN_CRATE = "wasiverse-"


def read_notices(where: Path) -> dict[str, bytes]:
    """The notices in a folder or a zip, by their path inside it."""
    if where.is_dir():
        return {
            p.relative_to(where).as_posix(): p.read_bytes()
            for p in sorted(where.rglob("*"))
            if p.is_file()
        }
    with zipfile.ZipFile(where) as z:
        return {n: z.read(n) for n in z.namelist() if not n.endswith("/")}


def _lines(manifest: str, kind: str, fields: int) -> tuple[list[list[str]], list[str]]:
    """The MANIFEST's lines of one kind, split, and an error for each that does not split into
    `fields` words."""
    found, errors = [], []
    for number, line in enumerate(manifest.splitlines(), 1):
        parts = line.split()
        if not parts or parts[0] != kind:
            continue
        if len(parts) == fields:
            found.append(parts[1:])
        else:
            noun = "package" if kind == "package" else "crate"
            errors.append(f"MANIFEST line {number} is no {noun} line: {line!r}")
    return found, errors


def components(manifest: str) -> list[tuple[str, str]]:
    """Each component the MANIFEST lists, as (the name its notice takes, its version)."""
    found, _ = _lines(manifest, "package", 3)
    return [(RENAMED.get(name, name), version) for name, version in found]


def _labels(body: bytes) -> list[str]:
    return [m.decode("utf-8", "replace") for m in re.findall(rb"^==== (.*) ====$", body, re.M)]


def python_notice_errors(found: Mapping[str, bytes], manifest: str) -> list[str]:
    """What the Python program's notices lack, given its MANIFEST."""
    _, errors = _lines(manifest, "package", 3)
    versions = dict(components(manifest))
    if not versions:
        errors.append("the MANIFEST lists no package")
    for name in [*LINKED, *versions]:
        body = found.get(f"{name}.txt")
        if body is None:
            errors.append(f"{name}.txt is missing")
        elif not body:
            errors.append(f"{name}.txt is empty")
        elif not body.startswith(PART_HEADER):
            errors.append(f"{name}.txt has no part header")
        else:
            first = _labels(body)[0]
            if name in versions and first != f"{name} {versions[name]}":
                errors.append(
                    f"{name}.txt is not {name} {versions[name]}'s notice: its first part is "
                    f"{first!r}"
                )
            errors += [
                f"{name}.txt lacks {word!r}"
                for word in VENDORED.get(name, ())
                if word.encode() not in body
            ]
    errors += _crate_errors(found, manifest)
    if "tqdm" in versions:
        source = f"tqdm-{versions['tqdm']}-source.whl"
        errors += _wheel_errors(source, found.get(source))
    return errors


def _crate_errors(found: Mapping[str, bytes], manifest: str) -> list[str]:
    """Each crate the set links, as its MANIFEST lists it, against the notice it names."""
    crates, errors = _lines(manifest, "x-rust-crate", 4)
    # Every set links Rust's standard library, so a list of no crate is a list the build lost.
    if not crates and not errors:
        errors.append("the MANIFEST lists no crate, though every set links Rust")
    for crate, version, component in crates:
        body = found.get(f"{component}.txt")
        if body is None:
            errors.append(f"{component}.txt is missing: it holds {crate} {version}'s notice")
        elif not any(label.startswith(f"{crate} {version} ") for label in _labels(body)):
            errors.append(f"{component}.txt has no part for {crate} {version}, a crate it links")
    return errors


def _wheel_errors(name: str, data: bytes | None) -> list[str]:
    if data is None:
        return [f"{name} is missing: tqdm's licence asks for its source"]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if "tqdm/__init__.py" in z.namelist():
                return []
    except zipfile.BadZipFile:
        pass
    return [f"{name} holds no tqdm/__init__.py"]


def _listed(found: Mapping[str, bytes], inventory: str) -> list[str]:
    """The lines of an inventory file, without its heading comments."""
    text = found[inventory].decode("utf-8", "replace")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


# Words that mark a licence file wherever they stand in its name: `LICENSE-MIT`, `MIT-LICENSE`,
# `UNLICENSE`, `COPYING.txt`. A file that opens with `artistic` holds Perl's Artistic licence.
LICENCE_WORDS = ("license", "licence", "copying")
LICENCE_STARTS = ("artistic",)
# A notice beside the licence names its holders but holds no terms: `NOTICE`, `COPYRIGHT`.
NOTICE_STARTS = ("notice", "copyright")
# A source file that names the word, such as `license.rs`, is code, not a notice.
CODE_SUFFIXES = (".rs", ".py", ".sh", ".toml", ".json", ".yml", ".yaml", ".lock")


def is_licence_name(name: str) -> bool:
    """Whether a file, by its name, holds the terms of a licence."""
    low = name.lower()
    if low.endswith(CODE_SUFFIXES):
        return False
    return low.startswith(LICENCE_STARTS) or any(word in low for word in LICENCE_WORDS)


def is_notice_name(name: str) -> bool:
    """Whether a file, by its name, is a licence or a notice that stands beside one."""
    low = name.lower()
    return is_licence_name(name) or (
        low.startswith(NOTICE_STARTS) and not low.endswith(CODE_SUFFIXES)
    )


def _has_notice(found: Mapping[str, bytes], folder: str) -> bool:
    return any(name.startswith(folder) and data for name, data in found.items())


def _has_crate_notice(found: Mapping[str, bytes], folder: str, named: str) -> bool:
    """Whether a crate's folder holds a file named as a licence or a notice, or the licence file
    its Cargo.toml names, which may take any name. A README is no notice."""
    for name, data in found.items():
        if name.startswith(folder) and data:
            base = name.rsplit("/", 1)[-1]
            if is_notice_name(base) or base == named:
                return True
    return False


def program_notice_errors(
    program: str,
    found: Mapping[str, bytes],
    *,
    own: Iterable[str],
    runtime: Iterable[str],
    rust_runtime: Iterable[str],
    lists: Iterable[str] = (),
) -> list[str]:
    """What a program's notices zip lacks: each of `runtime` under `runtime/`, and each of
    `rust_runtime` too when the program lists Rust crates; each of `own` under `<program>/`; each
    list in `lists`, naming something; a notice for each crate and CPAN distribution it lists,
    under the crate's exact name and version. A crate of this project needs none."""
    errors = []
    for listing in lists:
        if listing not in found:
            errors.append(f"{listing} is missing: {program} bundles what it lists")
        elif not _listed(found, listing):
            errors.append(f"{listing} lists nothing")
    rust = "THIRD-PARTY-CRATES.txt" in found
    wanted = [f"runtime/{n}" for n in runtime]
    wanted += [f"runtime/{n}" for n in rust_runtime] if rust else []
    wanted += [f"{program}/{n}" for n in own]
    errors += [f"{path} is missing" for path in wanted if not found.get(path)]
    if rust:
        for line in _listed(found, "THIRD-PARTY-CRATES.txt"):
            crate, _, licence = line.partition(":")
            name, version = crate.split()
            if name.startswith(OWN_CRATE):
                continue
            # A crate with no expression is listed by the path of the licence file it names.
            named = licence.strip().rsplit("/", 1)[-1]
            if not _has_crate_notice(found, f"crates/{name}-{version}/", named):
                errors.append(f"crates/{name}-{version}/ holds no notice for {name} {version}")
    if "CPAN-LICENSES.txt" in found:
        for line in _listed(found, "CPAN-LICENSES.txt"):
            tarball = line.split(":", 1)[0]
            stem = tarball.removesuffix(".tar.gz").removesuffix(".tgz")
            if not _has_notice(found, f"cpan/{stem}/"):
                errors.append(f"cpan/{stem}/ holds no notice")
    return errors


# Each program other than Python, by its folder under guests/: the notices file it ships, and the
# lists of what it bundles that it must carry, Rust's crates or Perl's CPAN distributions.
CRATES = ("THIRD-PARTY-CRATES.txt",)
PROGRAMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "awk": ("awk-notices.zip", ()),
    "jq": ("jq-notices.zip", CRATES),
    "js": ("js-notices.zip", CRATES),
    "perl": ("perl-notices.zip", ("CPAN-LICENSES.txt",)),
    "rg": ("rg-notices.zip", CRATES),
    "sed": ("sed-notices.zip", ()),
    "sqlite3": ("sqlite3-notices.zip", ()),
    "utils": ("wasiverse-utils-notices.zip", CRATES),
}


def built_program_errors(program: str, notices_file: Path, guests: Path) -> list[str]:
    """What a built program's notices file lacks, against the notices its build packs from the
    `guests` folder: the runtime's from `common/LICENSES`, Rust's among them, and the program's
    own from `<program>/LICENSES`."""
    _, lists = PROGRAMS[program]
    common = sorted(p.name for p in (guests / "common" / "LICENSES").iterdir() if p.is_file())
    own_dir = guests / program / "LICENSES"
    own = sorted(p.relative_to(own_dir).as_posix() for p in own_dir.rglob("*") if p.is_file())
    return program_notice_errors(
        program,
        read_notices(notices_file),
        own=own,
        runtime=[n for n in common if not n.startswith("rust-std-")],
        rust_runtime=[n for n in common if n.startswith("rust-std-")],
        lists=lists,
    )


def main(argv: list[str]) -> int:
    """`python <set notices> <MANIFEST>` checks the Python program's notices; `program <name>
    <notices zip> <guests folder>` checks another program's. Each error is printed, and any
    error fails."""
    if len(argv) == 3 and argv[0] == "python":
        manifest = Path(argv[2]).read_text(encoding="utf-8")
        errors = python_notice_errors(read_notices(Path(argv[1])), manifest)
    elif len(argv) == 4 and argv[0] == "program" and argv[1] in PROGRAMS:
        errors = built_program_errors(argv[1], Path(argv[2]), Path(argv[3]))
    else:
        print(
            f"usage: notices.py python <notices> <MANIFEST> | program {{{','.join(PROGRAMS)}}} "
            "<notices zip> <guests folder>",
            file=sys.stderr,
        )
        return 2
    for error in errors:
        print(f"notices: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
