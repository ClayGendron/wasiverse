"""The license notices a built program ships: one for every component inside it.

The Python program's notices are one file per component, `<component>.txt`, in its set's
`LICENSES/` folder or the `python-notices.zip` the release packs from it. Each is made of parts,
each headed by a line `==== <label> ====`. A component is each `package` line of the set's
MANIFEST, under the name its notice takes, and each library linked in that no package line
names. Some notices must also carry the licences of code their package vendors or adapts,
because compiling to bytecode drops the comments that held them; `VENDORED` names words each
such notice must hold. tqdm's licence asks that its source travel with the program, so the
notices carry its pinned wheel too.

Every other program ships a notices zip packed by `guests/common/pack_notices.py`: the runtime's
notices under `runtime/`, the program's own under `<program>/`, a notice folder for each Rust
crate its `THIRD-PARTY-CRATES.txt` lists, and one for each CPAN distribution its
`CPAN-LICENSES.txt` lists.

Standard library only, like every check under `scripts/buildcheck`.
"""

from __future__ import annotations

import io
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


def components(manifest: str) -> list[tuple[str, str]]:
    """Each component the MANIFEST lists, as (the name its notice takes, its version)."""
    found = []
    for line in manifest.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "package":
            found.append((RENAMED.get(parts[1], parts[1]), parts[2]))
    return found


def python_notice_errors(found: Mapping[str, bytes], manifest: str) -> list[str]:
    """What the Python program's notices lack, given its MANIFEST."""
    errors = []
    versions = dict(components(manifest))
    for name in [*LINKED, *versions]:
        body = found.get(f"{name}.txt")
        if body is None:
            errors.append(f"{name}.txt is missing")
        elif not body:
            errors.append(f"{name}.txt is empty")
        elif not body.startswith(PART_HEADER):
            errors.append(f"{name}.txt has no part header")
        else:
            errors += [
                f"{name}.txt lacks {word!r}"
                for word in VENDORED.get(name, ())
                if word.encode() not in body
            ]
    if "tqdm" in versions:
        source = f"tqdm-{versions['tqdm']}-source.whl"
        errors += _wheel_errors(source, found.get(source))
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


def _has_notice(found: Mapping[str, bytes], folder: str) -> bool:
    return any(name.startswith(folder) and data for name, data in found.items())


def program_notice_errors(
    program: str,
    found: Mapping[str, bytes],
    *,
    own: Iterable[str],
    runtime: Iterable[str],
    rust_runtime: Iterable[str],
    elsewhere: Mapping[str, str] | None = None,
) -> list[str]:
    """What a program's notices zip lacks: each of `runtime` under `runtime/`, and each of
    `rust_runtime` too when the program lists Rust crates; each of `own` under `<program>/`; a
    notice for each crate and CPAN distribution it lists. A crate whose name starts with a key of
    `elsewhere` has its licence at that key's path instead, and a crate of this project needs
    none."""
    errors = []
    rust = "THIRD-PARTY-CRATES.txt" in found
    wanted = [f"runtime/{n}" for n in runtime]
    wanted += [f"runtime/{n}" for n in rust_runtime] if rust else []
    wanted += [f"{program}/{n}" for n in own]
    errors += [f"{path} is missing" for path in wanted if not found.get(path)]
    if rust:
        for line in _listed(found, "THIRD-PARTY-CRATES.txt"):
            name, version = line.split(":", 1)[0].split()
            if name.startswith(OWN_CRATE):
                continue
            prefix = next((p for p in (elsewhere or {}) if name.startswith(p)), None)
            if prefix is not None:
                path = (elsewhere or {})[prefix]
                if not found.get(path):
                    errors.append(
                        f"{path} is missing: {name} {version}'s licence is meant to be there"
                    )
            elif not _has_notice(found, f"crates/{name}-{version}/"):
                errors.append(f"crates/{name}-{version}/ holds no notice for {name} {version}")
    if "CPAN-LICENSES.txt" in found:
        for line in _listed(found, "CPAN-LICENSES.txt"):
            tarball = line.split(":", 1)[0]
            stem = tarball.removesuffix(".tar.gz").removesuffix(".tgz")
            if not _has_notice(found, f"cpan/{stem}/"):
                errors.append(f"cpan/{stem}/ holds no notice")
    return errors
