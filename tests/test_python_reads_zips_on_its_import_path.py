"""The `python` program reads zip archives with its own index of their members: its standard
library archive, indexed when the program was built, and any zip a program puts on its import
path. Imports, `importlib.resources` and `importlib.metadata` answer from that index as the
standard library's `zipimport` and `zipfile` answer, for odd zips too, and after a program calls
`importlib.invalidate_caches()`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import struct
import sys
import zipfile
from pathlib import Path

import pytest
import wasiverse

from tests._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready
from tests._python_program_cases import (
    MPL_ENV,
    STDLIB_ZIP,
    printed,
    python,
    python_json,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

DATE = (2026, 1, 1, 0, 0, 0)


def _info(name: str, method: int = zipfile.ZIP_DEFLATED) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, DATE)
    info.compress_type = method
    info.external_attr = 0o644 << 16
    return info


def _build(members: dict[str, bytes | str], *, comment: bytes = b"") -> bytes:
    """A zip of `members`, deflated and dated alike, in order; a name ending in `/` is a folder."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in members.items():
            if name.endswith("/"):
                z.writestr(_info(name, zipfile.ZIP_STORED), b"")
            else:
                z.writestr(_info(name), data)
        z.comment = comment
    return out.getvalue()


def _zip64() -> bytes:
    """A zip with a Zip64 end record and Zip64 fields: zipfile writes them for a small zip only
    with its limits lowered."""
    old = zipfile.ZIP64_LIMIT, zipfile.ZIP_FILECOUNT_LIMIT
    zipfile.ZIP64_LIMIT, zipfile.ZIP_FILECOUNT_LIMIT = 8, 2
    try:
        data = _build(
            {"zip64_mod.py": "WHO = 'zip64'\n", "pkg64/__init__.py": "", "pkg64/m.py": ""}
        )
    finally:
        zipfile.ZIP64_LIMIT, zipfile.ZIP_FILECOUNT_LIMIT = old
    assert b"PK\x06\x06" in data, "no Zip64 end record"
    cd = data.find(b"PK\x01\x02")
    assert struct.unpack_from("<I", data, cd + 20)[0] == 0xFFFFFFFF, "no Zip64 size field"
    return data


CP437_MODULE = "café_437"  # é is byte 0x82 in cp437


def _cp437() -> bytes:
    """A module named in cp437, without the UTF-8 flag: written under an ASCII name of the same
    length, whose bytes are then replaced in the local header and the directory."""
    raw = f"{CP437_MODULE}.py".encode("cp437")
    stand_in = b"cafX_437.py"
    data = _build({stand_in.decode(): "WHO = 'cp437'\n"})
    assert len(raw) == len(stand_in) and data.count(stand_in) == 2
    data = data.replace(stand_in, raw)
    cd = data.find(b"PK\x01\x02")
    (flags,) = struct.unpack_from("<H", data, cd + 8)
    assert not flags & 0x800, "the UTF-8 flag is set"
    return data


def _explicit_dirs() -> bytes:
    return _build(
        {
            "xdir/": b"",
            "xdir/__init__.py": "",
            "xdir/sub/": b"",
            "xdir/sub/m.py": "WHO = 'explicit'\n",
            "top.py": "",
        }
    )


def _prepended() -> bytes:
    """A zip after bytes of another file, as a self-extracting archive has, with a comment."""
    head = b"#!/bin/sh\necho not a zip\nexit 0\n" * 20
    return head + _build(
        {"pre_mod.py": "WHO = 'prepended'\n", "prepkg/__init__.py": "", "prepkg/a/b.py": ""},
        comment=b"an archive comment",
    )


def _truncated() -> bytes:
    """Three entries declared, the directory cut inside the third, as the end record says."""
    data = _build({"t1.py": "", "t2.py": "", "t3.py": ""})
    end = data.rfind(b"PK\x05\x06")
    _, cd_offset = struct.unpack_from("<II", data, end + 12)
    cut = data.rfind(b"PK\x01\x02") + 20
    tail = bytearray(data[end:])
    struct.pack_into("<I", tail, 12, cut - cd_offset)
    return data[:cut] + bytes(tail)


# Each odd zip: how it is made, the module imported from it, which reader serves it (the
# program's own, or zipimport's for what the program's does not read), and the module's WHO.
ODD = {
    "zip64": (_zip64, "zip64_mod", "stock", "zip64"),
    "cp437": (_cp437, CP437_MODULE, "stock", "cp437"),
    "explicit_dirs": (_explicit_dirs, "xdir.sub.m", "fast", "explicit"),
    "prepended": (_prepended, "pre_mod", "fast", "prepended"),
    "truncated": (_truncated, "", "stock", None),
}

READER = """
import json, sys, importlib, zipimport
import _zip_directory as zd

def outcome(read, path):
    try:
        return ["ok", list(read(path).items())]
    except Exception as e:
        return ["error", type(e).__name__, str(e)]

path, module = sys.argv[1], sys.argv[2]
fast = outcome(zd.read_directory, path)
served = zd.served.get(path)
stock = outcome(zd.stock_read_directory, path)
who = None
if module:
    sys.path.insert(0, path)
    who = importlib.import_module(module).WHO
print(json.dumps({
    "equal": fast == stock,
    "served": served,
    "outcome": fast[0] if fast[0] == "ok" else fast,
    "names": len(fast[1]) if fast[0] == "ok" else None,
    "who": who,
}))
"""


@pytest.mark.parametrize("case", sorted(ODD))
def test_an_odd_zip_on_the_import_path_reads_as_zipimport_reads_it(
    artifacts_ready: Path, tmp_path: Path, case: str
) -> None:
    """The program's reader gives zipimport's own index (names, entries and order) of a zip with
    its directory after other bytes and a comment, or with explicit folders; a Zip64 zip, a name
    in cp437 and a broken directory go to zipimport's own reader, with its result or its error;
    and the module imports from each zip that has one."""
    make, module, route, who = ODD[case]
    (tmp_path / f"{case}.zip").write_bytes(make())
    got = python_json(
        READER, f"/zips/{case}.zip", module, grants=[wasiverse.Grant(str(tmp_path), "/zips")]
    )
    assert got["equal"] and got["served"] == route and got["who"] == who, got
    if case == "truncated":
        assert got["outcome"][0] == "error", got
    else:
        assert got["outcome"] == "ok", got


FIRST_IMPORT = """
import json, sys, zipimport, _frozen_importlib_external as ext
import _zip_directory as zd
print(json.dumps({
    "served": dict(zd.served),
    "reader": zipimport._read_directory is zd.read_directory,
    "resources": zipimport.zipimporter.get_resource_reader is zd.get_resource_reader,
    "metadata": ext.PathFinder.find_distributions is zd.find_distributions,
    "encodings": isinstance(sys.modules["encodings"].__spec__.loader, zipimport.zipimporter),
    "origin": zd.__spec__.origin,
    "zipimport": zipimport.__file__,
    "external": ext.__spec__.loader_state.filename,
}))
"""


def test_the_programs_reader_serves_the_archive_from_the_first_import(
    artifacts_ready: Path,
) -> None:
    """The program's reader read the standard library archive whole, for the import of
    `encodings` at start; it answers imports, resources and metadata; and the modules imported
    at start keep their names in the archive."""
    assert python_json(FIRST_IMPORT) == {
        "served": {STDLIB_ZIP: "fast"},
        "reader": True,
        "resources": True,
        "metadata": True,
        "encodings": True,
        "origin": "frozen",
        "zipimport": f"{STDLIB_ZIP}/zipimport.py",
        "external": f"{STDLIB_ZIP}/importlib/_bootstrap_external.py",
    }


SNAPSHOT_CACHE = """
import json, sys, zipimport
import _zip_directory as zd
path = sys.path[0]
cached = list(zipimport._zip_directory_cache[path].items())
print(json.dumps({"path": path, "equal": cached == list(zd.stock_read_directory(path).items()),
                  "names": len(cached)}))
"""


def test_the_standard_library_archives_index_is_zipimports_own(artifacts_ready: Path) -> None:
    """The index of the standard library archive the program starts with equals the one
    zipimport would read from the archive now, every entry and in order."""
    got = python_json(SNAPSHOT_CACHE)
    assert got["path"] == STDLIB_ZIP and got["equal"] and got["names"] > 1000, got


RESOURCES = """
import importlib.resources as ir, json, posixpath, zipfile
Z = "/usr/local/lib/python315.zip"
zf = zipfile.ZipFile(Z)
names = zf.namelist()
zroot = zipfile.Path(zf)
bad = []

top = ir.files("tzdata").parent  # the archive's root, so pandas need not be imported

def ours(at):
    return top.joinpath(at)

def answers(p):
    return [p.is_file(), p.is_dir(), p.exists(), p.name, str(p)]

def error(run):
    try:
        run()
    except Exception as e:
        return type(e).__name__
    return None

root = ir.files("tzdata")
zones = 0
for name in names:
    if name.startswith("tzdata/zoneinfo/") and not name.endswith("/"):
        zones += 1
        if root.joinpath(name[len("tzdata/"):]).read_bytes() != zf.read(name):
            bad.append(["bytes", name])
entries = sorted({n for n in zroot.root.namelist() if n.startswith(("tzdata/", "pandas/"))})
dirs = ["tzdata/", "pandas/"] + [n for n in entries if n.endswith("/")]
for d in dirs:
    mine = sorted(c.name for c in ours(d).iterdir())
    theirs = sorted(c.name for c in zroot.joinpath(d).iterdir())
    if mine != theirs:
        bad.append(["iterdir", d, len(mine), len(theirs)])
odd = ["tzdata/missing", "tzdata/zoneinfo/UTC/", "tzdata/missing/", "tzdata/zoneinfo"]
for at in entries + odd:
    if answers(ours(at)) != answers(zroot.joinpath(at)):
        bad.append(["answers", at, answers(ours(at)), answers(zroot.joinpath(at))])
zi = "tzdata/zoneinfo/tzdata.zi"
for how in ("read_text", "rt", "r+"):
    read = {
        "read_text": lambda p: p.read_text(encoding="utf-8"),
        "rt": lambda p: p.open("rt").read(),
        "r+": lambda p: p.open("r+").read(),
    }[how]
    if read(ours(zi)) != read(zroot.joinpath(zi)):
        bad.append(["text", how])
for pwd in (None, b"k", "k"):  # zipfile.Path.open's keyword; a plain member ignores it
    for mode in ("rb", "r"):
        if ours(zi).open(mode, pwd=pwd).read() != zroot.joinpath(zi).open(mode, pwd=pwd).read():
            bad.append(["pwd", mode, repr(pwd)])
if ir.read_binary("tzdata.zoneinfo", "UTC") != zf.read("tzdata/zoneinfo/UTC"):
    bad.append(["read_binary"])
utc, tzd = "tzdata/zoneinfo/UTC", "tzdata/zoneinfo/"
cases = {
    "iterdir on a file": lambda p: list(p(utc).iterdir()),
    "open a missing name": lambda p: p("tzdata/missing").open("rb"),
    "open a directory": lambda p: p(tzd).open("rb"),
    "read_bytes a missing name": lambda p: p("tzdata/missing").read_bytes(),
    "open('w') a file": lambda p: p(utc).open("w"),
    "open('w') a directory": lambda p: p(tzd).open("w"),
    "open('rb', encoding=)": lambda p: p(utc).open("rb", encoding="utf-8"),
}
for k, run in cases.items():
    mine, theirs = error(lambda: run(ours)), error(lambda: run(zroot.joinpath))
    if mine != theirs or mine is None:
        bad.append(["error", k, mine, theirs])
kinds = [type(root).__name__, type(top).__name__]
print(json.dumps({"type": kinds, "zones": zones, "dirs": len(dirs), "entries": len(entries),
                  "bad": bad[:10]}))
"""


def test_resources_in_the_archive_read_as_zipfile_reads_them(artifacts_ready: Path) -> None:
    """`importlib.resources` over the standard library archive gives `zipfile.Path`'s bytes,
    listings, answers and errors, for every time zone file and every entry under two packages."""
    got = python_json(RESOURCES, timeout_s=None, max_file_calls=None)
    assert got["type"] == ["ZipDirectoryPath"] * 2 and not got["bad"], got
    assert got["zones"] > 500 and got["dirs"] > 50 and got["entries"] > 1000, got


RESOURCE_PACKAGE = "guest_res"
BIG = 2 * 1024 * 1024


def _big_bytes() -> bytes:
    return b"".join(hashlib.sha256(i.to_bytes(4, "little")).digest() for i in range(BIG // 32))


def _resource_zip() -> bytes:
    """A package with an LZMA member, a member whose stored CRC is wrong, a stored member of
    2 MiB and a plain one."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(_info(f"{RESOURCE_PACKAGE}/__init__.py"), "")
        z.writestr(_info(f"{RESOURCE_PACKAGE}/lzma.txt", zipfile.ZIP_LZMA), "lzma " * 400)
        z.writestr(_info(f"{RESOURCE_PACKAGE}/badcrc.txt"), "a member whose CRC lies\n" * 20)
        z.writestr(_info(f"{RESOURCE_PACKAGE}/big.bin", zipfile.ZIP_STORED), _big_bytes())
        z.writestr(_info(f"{RESOURCE_PACKAGE}/plain.txt"), "plain\n")
    data = out.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        crc = z.getinfo(f"{RESOURCE_PACKAGE}/badcrc.txt").CRC
    good, bad = struct.pack("<I", crc), struct.pack("<I", crc ^ 0xFFFFFFFF)
    assert data.count(good) == 2  # the local header's and the directory's
    data = data.replace(good, bad)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        with pytest.raises(zipfile.BadZipFile):
            z.read(f"{RESOURCE_PACKAGE}/badcrc.txt")
    return data


GUEST_ZIP = f"""
import importlib.resources as ir, io, json, sys, zipfile
Z = "/zips/res.zip"
sys.path.insert(0, Z)
zf = zipfile.ZipFile(Z)
pkg = ir.files("{RESOURCE_PACKAGE}")
got = {{"type": type(pkg).__name__}}
got["lzma"] = pkg.joinpath("lzma.txt").read_bytes() == zf.read("{RESOURCE_PACKAGE}/lzma.txt")
try:
    pkg.joinpath("badcrc.txt").read_bytes()
    got["badcrc"] = None
except Exception as e:
    got["badcrc"] = type(e).__name__
with pkg.joinpath("big.bin").open("rb") as f:
    got["stream"] = type(f).__name__
    chunks = iter(lambda: f.read(65536), b"")
    got["big"] = b"".join(chunks) == zf.read("{RESOURCE_PACKAGE}/big.bin")
got["plain"] = pkg.joinpath("plain.txt").read_text(encoding="utf-8")
print(json.dumps(got))
"""


def test_resources_in_a_programs_own_zip_keep_zipfiles_checks(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """In a zip the program puts on its import path, a member that is not plain and small (LZMA,
    a wrong CRC, a large stored one) is read by `zipfile` itself, with its checks and its stream."""
    (tmp_path / "res.zip").write_bytes(_resource_zip())
    got = python_json(GUEST_ZIP, grants=[wasiverse.Grant(str(tmp_path), "/zips")])
    assert got == {
        "type": "ZipDirectoryPath",
        "lzma": True,
        "badcrc": "BadZipFile",
        "stream": "ZipExtFile",
        "big": True,
        "plain": "plain\n",
    }


METADATA = """
import importlib.metadata as md, json, zipfile
zf = zipfile.ZipFile("/usr/local/lib/python315.zip")
folders = sorted({n.split("/", 1)[0] for n in zf.namelist()
                  if n.split("/", 1)[0].endswith(".dist-info")})

def facts(d):
    files = d.files
    return {
        "version": d.version,
        "metadata": sorted(d.metadata.items()),
        "entry_points": sorted([e.name, e.group, e.value] for e in d.entry_points),
        "files": None if files is None else [[str(p), p.hash and p.hash.value, p.size]
                                             for p in files],
        "requires": d.requires,
        "origin": repr(d.origin),
        "METADATA": d.read_text("METADATA"),
    }

bad, kinds = [], set()
refs = [md.PathDistribution(zipfile.Path(zf, folder + "/")) for folder in folders]
for folder, ref in zip(folders, refs):
    ours = md.distribution(ref.metadata["Name"])
    kinds.add(type(ours._path).__name__)
    if facts(ours) != facts(ref):
        bad.append(folder)
found = sorted({(d.metadata["Name"], d.version) for d in md.distributions()})
want = sorted({(d.metadata["Name"], d.version) for d in refs})
group = "console_scripts"
points = sorted([e.name, e.value] for e in md.entry_points(group=group))
ref_points = sorted([e.name, e.value] for d in refs for e in d.entry_points.select(group=group))
print(json.dumps({"folders": folders, "bad": bad, "kinds": sorted(kinds),
                  "distributions": found == want, "entry_points": [points, ref_points]}))
"""


def test_metadata_answers_as_upstream_reads_the_archive(artifacts_ready: Path) -> None:
    """`importlib.metadata` finds every distribution in the archive from the program's index,
    with the answers upstream's reader gives through `zipfile.Path` for each: version, metadata,
    entry points, files, requirements and its METADATA's text."""
    got = python_json(METADATA, timeout_s=None)
    assert len(got["folders"]) >= 5 and not got["bad"], got
    assert got["kinds"] == ["ZipDirectoryPath"] and got["distributions"], got
    points, ref_points = got["entry_points"]
    assert points == ref_points, got


AFTER_INVALIDATION = {
    "get_data": "pkgutil.get_data('tzdata', 'zoneinfo/UTC')",
    "files": "importlib.resources.files('tzdata').joinpath('zoneinfo/UTC').read_bytes()",
}


@pytest.mark.parametrize("how", sorted(AFTER_INVALIDATION))
def test_a_resource_read_after_invalidate_caches_finds_its_file(
    artifacts_ready: Path, how: str
) -> None:
    """`import tzdata`, `importlib.invalidate_caches()`, then a first read of one of its files:
    the file is found, with the archive's bytes."""
    code = (
        "import importlib, importlib.resources, pkgutil, sys, zipfile, tzdata\n"
        "importlib.invalidate_caches()\n"
        f"got = {AFTER_INVALIDATION[how]}\n"
        "print(got == zipfile.ZipFile(sys._stdlib_dir).read('tzdata/zoneinfo/UTC'))\n"
    )
    assert printed(python(code)) == "True\n"


NAMESPACES = (
    "import importlib, sys\n"
    "import mpl_toolkits.mplot3d\n"
    "import xml.dom\n"
    "importlib.invalidate_caches()\n"
    "import xml.dom.minidom, email.mime\n"
    "importlib.invalidate_caches()\n"
    "import email.mime.text\n"
    "print(type(mpl_toolkits.__spec__.loader).__name__, xml.dom.minidom.__name__,"
    " email.mime.text.__name__)\n"
)


def test_namespaces_and_submodules_import_across_an_invalidation(artifacts_ready: Path) -> None:
    """The namespace package `mpl_toolkits` (no `__init__`) resolves, and
    `invalidate_caches()` between two submodule imports of a package loses nothing."""
    done = python(NAMESPACES, root=True, env={**MPL_ENV, "MPLBACKEND": "Agg"})
    assert printed(done) == "NamespaceLoader xml.dom.minidom email.mime.text\n"


IMPORT_PATH_ZIP = """
import json, sys, _zip_directory as zd
sys.path[:0] = ["/zips/tabled.zip", "/zips/plain.zip"]
import tabled_pkg.mod, plain_pkg.mod
print(json.dumps([zd.served["/zips/tabled.zip"], zd.served["/zips/plain.zip"],
                  tabled_pkg.mod.WHO, plain_pkg.mod.WHO]))
"""


def _write_folder_table(path: Path) -> None:
    """Write into a zip's comment the table of its folders that the build writes into the
    standard library archive, with the build's own writer."""
    scripts = str(REPO_ROOT / "scripts")
    sys.path.insert(0, scripts)  # the build's script imports its neighbours by name
    try:
        spec = importlib.util.spec_from_file_location(
            "build_stdlib_zip", REPO_ROOT / "scripts" / "make_stdlib_zip.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(scripts)
    module.write_folder_table(path)


def test_a_programs_own_zip_is_read_whole_with_or_without_a_folder_table(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A zip on the import path, with the standard library archive's table of folders in its
    comment or without one, is read whole by the program's reader, and its modules import."""
    tabled = tmp_path / "tabled.zip"
    tabled.write_bytes(
        _build({"tabled_pkg/__init__.py": "", "tabled_pkg/mod.py": "WHO = 'tabled'\n"})
    )
    _write_folder_table(tabled)
    with zipfile.ZipFile(tabled) as z:
        assert z.comment, "the folder table was not written"
    (tmp_path / "plain.zip").write_bytes(
        _build({"plain_pkg/__init__.py": "", "plain_pkg/mod.py": "WHO = 'plain'\n"})
    )
    got = python_json(IMPORT_PATH_ZIP, grants=[wasiverse.Grant(str(tmp_path), "/zips")])
    assert got == ["fast", "fast", "tabled", "plain"]


BYTECODE_ZIP = """
import py_compile, zipfile
with zipfile.ZipFile("/zips/compiled.zip", "w") as z:
    for i in range(20):
        open("/m.py", "w").write(f"WHO = {i}\\n")
        py_compile.compile("/m.py", "/m.pyc", dfile=f"compiled_{i}.py")
        z.write("/m.pyc", f"compiled_{i}.pyc")
"""


def test_a_module_in_an_archive_is_read_once_as_it_is_imported(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """An import asks an archive's importer for a module's file name and then for its code, and
    the importer reads the code to tell the name. That code runs, and is not read again: the
    archive is opened once for its list and once for each module of bytecode."""
    grants = [wasiverse.Grant(str(tmp_path), "/zips", writable=True)]
    printed(python(BYTECODE_ZIP, root=True, grants=grants))
    done = python(
        "import sys; sys.path.append('/zips/compiled.zip')\n"
        "print(sum(__import__(f'compiled_{i}').WHO for i in range(20)))",
        grants=grants,
    )
    assert printed(done) == "190\n"
    assert done.files.calls["open"] <= 22, done.files.calls


KEPT_CODE = """
import importlib, importlib.util, json, py_compile, sys, zipfile
def archive(**modules):
    with zipfile.ZipFile("/mine.zip", "w") as z:
        for name, who in modules.items():
            open("/m.py", "w").write(f"WHO = {who!r}\\n")
            py_compile.compile("/m.py", "/m.pyc", dfile=name + ".py")
            z.write("/m.pyc", name + ".pyc")
    importlib.invalidate_caches()
def ran(code):
    names = {}
    exec(code, names)
    return names["WHO"]
sys.path.append("/mine.zip")
archive(one="old", two="second", three="third")
got = []
importlib.util.find_spec("one")
import two
got.append(two.WHO)
importlib.util.find_spec("one")
archive(one="new", two="second", three="third")
import one
got.append(one.WHO)
loader = importlib.util.find_spec("three").loader
again = [loader.get_code("three") for _ in range(2)]
got += [ran(code) for code in again]
got += [again[0] is again[1], loader.get_filename("three")]
print(json.dumps(got))
"""


def test_code_read_for_a_modules_name_is_never_another_modules(artifacts_ready: Path) -> None:
    """The code that is read for a module's file name is used for that module alone, once, and
    while the archive still lists it as it did."""
    got = python_json(KEPT_CODE, root=True)
    assert got == ["second", "new", "third", "third", False, "/mine.zip/three.pyc"], got


STALE_BYTECODE = """
import importlib, importlib.util, os, py_compile, sys, time, zipfile
def compiled(source, when):
    open("/m.py", "w").write(source)
    os.utime("/m.py", (when, when))
    py_compile.compile("/m.py", "/m.pyc", dfile="m.py", doraise=True)
    return open("/m.pyc", "rb").read()
def archive(source, when):
    with zipfile.ZipFile("/mine.zip", "w") as z:
        z.writestr(zipfile.ZipInfo("m.pyc", time.gmtime(BEFORE)[:6]), bytecode)
        z.writestr(zipfile.ZipInfo("m.py", time.gmtime(when)[:6]), source)
    importlib.invalidate_caches()
BEFORE, AFTER = 1700000000, 1700001000
bytecode = compiled("WHO = 'old'", BEFORE)
archive("WHO = 'old'", BEFORE)
sys.path.append("/mine.zip")
spec = importlib.util.find_spec("m")
archive("WHO = 'new'", AFTER)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.WHO)
"""


def test_code_read_before_an_archive_was_replaced_is_not_run(artifacts_ready: Path) -> None:
    """The archive's bytecode is the same bytes in both, and is older than the second's source."""
    assert printed(python(STALE_BYTECODE, root=True)) == "new\n"


MOVED = """
import importlib.util, os, py_compile, sys, zipfile
for folder in ("/one", "/two"):
    os.mkdir(folder)
    open("/m.py", "w").write(f"WHO = {folder!r}")
    py_compile.compile("/m.py", "/m.pyc", dfile="m.py", doraise=True)
    with zipfile.ZipFile(folder + "/a.zip", "w") as z:
        z.write("/m.pyc", "m.pyc")
os.chdir("/one")
sys.path.append("a.zip")
spec = importlib.util.find_spec("m")
os.chdir("/two")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.WHO)
"""


def test_an_archive_named_from_the_working_folder_is_read_where_the_program_is(
    artifacts_ready: Path,
) -> None:
    assert printed(python(MOVED, root=True)) == "/two\n"
