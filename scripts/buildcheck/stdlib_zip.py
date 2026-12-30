"""The shape of the Python program's standard-library archive, `python-stdlib.zip`.

`scripts/make_stdlib_zip.py` writes it, and this is what it promises. What must be in it: the
modules a start imports, the program's own packages (the `ctypes` stand-in and `host`),
Matplotlib's data as one inner archive, and the folder table in the archive's comment, which a
start reads. How it is stored: every member deflated, dated 1980-01-01 00:00, mode 0644, written
once each in sorted order, so the same inputs give the same bytes. What must not be in it:
Python source, except beside its bytecode in a folder whose licence asks for the source; a
folder entry; a test folder; and what a build leaves, such as `__pycache__`, compiled libraries,
C sources, and stubs. A package's `.dist-info` keeps its METADATA and its import names, and may
keep its entry points, and nothing else.

Standard library only, like every check under `scripts/buildcheck`.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable
from pathlib import Path

REQUIRED = (
    "_sysconfigdata__wasi_wasm32-wasi.pyc",
    "_missing_stdlib_info.pyc",
    "ctypes/__init__.pyc",
    "encodings/__init__.pyc",
    "encodings/utf_8.pyc",
    "host/__init__.pyc",
    "host/_calls.pyc",
    "host/display.pyc",
    "host/figures.pyc",
    "host/tools.pyc",
    "matplotlib/mpl-data.zip",
    "os.pyc",
    "site.pyc",
)
# The folders whose licence, LGPL-3.0, asks that the Python source travel with the bytecode.
SOURCES = ("cairosvg/", "fpdf/")
# The first line of the folder table, which make_stdlib_zip.py writes as the archive's comment.
FOLDER_TABLE = b"wasi-python folders 1"
EPOCH = (1980, 1, 1, 0, 0, 0)
MODE = 0o100644
LEFT_BY_A_BUILD = (
    ".pyi", ".pxd", ".pyx", ".pxi", ".h", ".c", ".cpp", ".a", ".deps", ".so", ".dylib", ".pyd",
    ".dll",
)  # fmt: skip
TEST_FOLDER = re.compile(r"(^|/)tests?/")
DIST_INFO_KEEPS = ("METADATA", "top_level.txt", "entry_points.txt")
DIST_INFO_NEEDS = ("METADATA", "top_level.txt")


def _member_errors(info: zipfile.ZipInfo, names: set[str], sources: Iterable[str]) -> list[str]:
    name = info.filename
    if name.endswith("/"):
        return [f"{name}: a folder entry"]
    errors = []
    if info.compress_type != zipfile.ZIP_DEFLATED:
        errors.append(f"{name}: stored, not deflated")
    if info.date_time != EPOCH:
        when = "{:04}-{:02}-{:02} {:02}:{:02}:{:02}".format(*info.date_time)
        errors.append(f"{name}: dated {when}, not 1980-01-01")
    if info.external_attr >> 16 != MODE:
        errors.append(f"{name}: mode {oct(info.external_attr >> 16)}, not {oct(MODE)}")
    if "__pycache__/" in name or name.endswith(LEFT_BY_A_BUILD):
        errors.append(f"{name}: left by a build")
    elif TEST_FOLDER.search(name):
        errors.append(f"{name}: a test folder")
    elif name.endswith(".py"):
        if not name.startswith(tuple(sources)):
            errors.append(f"{name}: source, not bytecode")
        elif name + "c" not in names:
            errors.append(f"{name}: source with no bytecode beside it")
    top, _, rest = name.partition("/")
    if top.endswith(".dist-info") and rest not in DIST_INFO_KEEPS:
        errors.append(f"{name}: not a file a dist-info keeps")
    return errors


def errors(path: Path, sources: Iterable[str] = SOURCES) -> list[str]:
    """Each way the archive at `path` departs from its promised shape."""
    sources = tuple(sources)
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        comment = z.comment
    names = {i.filename for i in infos}
    found: list[str] = []
    seen: set[str] = set()
    last = ""
    for info in infos:
        name = info.filename
        if name in seen:
            found.append(f"{name}: twice")
            continue
        seen.add(name)
        if name < last:
            found.append(f"{name}: out of sorted order")
        last = max(last, name)
        found += _member_errors(info, names, sources)
    found += [f"{n} is missing" for n in REQUIRED if n not in names]
    dists = sorted({n.split("/", 1)[0] for n in names if n.split("/", 1)[0].endswith(".dist-info")})
    found += [
        f"{d}/ has no {need}"
        for d in dists
        for need in DIST_INFO_NEEDS
        if f"{d}/{need}" not in names
    ]
    if comment.split(b"\n", 1)[0] != FOLDER_TABLE:
        found.append("the archive's comment is not its folder table")
    return found
