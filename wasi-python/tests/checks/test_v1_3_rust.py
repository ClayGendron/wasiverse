"""v1.3: Rust, built in: pydantic-core, rpds-py, python-calamine and the build's own probe module
are compiled into both binaries from one umbrella library, a panic behind PyO3 raises
`PanicException` and the run goes on, a panic where nothing can catch it ends the call with its
message, and Rust's standard library and pydantic-core's hash keys draw their entropy through the
same wrap as CPython's while an image is prepared. python-calamine reads a workbook from a grant,
an open file and bytes, releasing the interpreter while it reads.

`_rust_probe` is the build's own module: it panics on purpose and builds a standard `HashMap`, so
these rows reach Rust's panic and entropy paths independently of the shipped packages.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from harness import jobs

pytestmark = pytest.mark.goal("v1.3")

BINARY = pytest.mark.parametrize("which", ["plain", "snapshot"])


@pytest.mark.slow
def test_pydantic_models_job_matches_native(guest) -> None:
    """pydantic's nested models with annotated-types' constraints, validators, a discriminated
    union, datetimes, UUIDs and Decimal, a TypeAdapter over a dataclass, JSON dumps of floats, the
    JSON schema and a ValidationError's JSON give native pydantic 2.14.3's bytes over pydantic-core
    2.50.4, each result's length and SHA-256."""
    job = "pydantic_models"
    why = jobs.compare(jobs.expected_path(job).read_bytes(), jobs.run_in_guest(guest, job))
    assert why is None, f"{job}: {why}"


@pytest.mark.slow
def test_jsonschema_validation_job_matches_native(guest) -> None:
    """jsonschema's validation of a draft 2020-12 tool-input schema (errors sorted by path,
    best_match, an ErrorTree), its format checker, check_schema, drafts 7 and 4, a referencing
    Registry with a reference across two resources, and rpds' four types used directly give native
    jsonschema 4.26.0's bytes over referencing 0.37.0, jsonschema-specifications 2025.9.1 and
    rpds-py 2026.9.1, each result's length and SHA-256."""
    job = "jsonschema_validation"
    why = jobs.compare(jobs.expected_path(job).read_bytes(), jobs.run_in_guest(guest, job))
    assert why is None, f"{job}: {why}"


ORJSON_ABSENT = """
import json, sys
try:
    import orjson  # noqa: F401
    imported = True
except ModuleNotFoundError:
    imported = False
print(json.dumps({
    "orjson_builtin": "orjson.orjson" in sys.builtin_module_names,
    "probe_builtin": "_rust_probe" in sys.builtin_module_names,
    "imported": imported,
}))
"""


@BINARY
def test_orjson_is_absent(guest, which) -> None:
    """orjson is neither a builtin module nor importable from the stdlib zip, while the probe
    remains built in."""
    r = guest(which, ["-c", ORJSON_ABSENT])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got == {"orjson_builtin": False, "probe_builtin": True, "imported": False}, got


PANICS = """
import json, rpds, _rust_probe
caught = []
try:
    _rust_probe.panic("probe")
except BaseException as e:
    caught.append([type(e).__module__, type(e).__name__, str(e)])
n = 0
for i in range(1000):
    try:
        _rust_probe.panic(f"loop {i}")
    except BaseException:
        n += 1
print(json.dumps({"caught": caught, "loop": n, "after": list(rpds.List([1, "x"]))}))
"""


@BINARY
def test_a_rust_panic_raises_panicexception(guest, guest_turns, which) -> None:
    """A panic inside a PyO3 function unwinds to PyO3's boundary and raises
    `pyo3_runtime.PanicException` with the message; the same run then calls rpds,
    a thousand panics in a loop are each caught, and the run exits 0. In one instance kept across
    turns, as a session keeps it, a turn that panics and does not catch it fails as a Python
    error does, and the next turn runs."""
    r = guest(which, ["-c", PANICS])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got["caught"] == [["pyo3_runtime", "PanicException", "probe"]], got
    assert (got["loop"], got["after"]) == (1000, [1, "x"]), got
    t = guest_turns(which)
    first = t.turn("import _rust_probe\n_rust_probe.panic('in a turn')")
    assert first.trapped is None and first.value != 0, first.describe()
    assert b"PanicException" in first.stderr, first.describe()
    second = t.turn("import json, rpds\nprint(json.dumps(dict(rpds.HashTrieMap({'next': True}))))")
    assert (second.value, second.trapped, second.text) == (0, None, '{"next": true}\n'), (
        second.describe()
    )


@BINARY
def test_a_panic_in_c_ends_the_run_with_its_message(guest, which) -> None:
    """A panic inside a plain C entry point cannot unwind out of it: the call ends as the trap
    `unreachable` with the message on stderr, under either panic strategy, and a new run starts
    clean."""
    r = guest(which, ["-c", "import _rust_probe\n_rust_probe.panic_in_c('probe in c')"])
    assert r.trapped is not None and "unreachable" in (r.trap_cause or ""), r.describe()
    assert b"probe in c" in r.stderr, r.describe()
    again = guest(which, ["-c", "import rpds\nprint(rpds.HashTrieMap({'ok': 1})['ok'])"])
    assert (again.exit_code, again.trapped, again.text) == (0, None, "1\n"), again.describe()


KEYS = [f"key-{i:02d}" for i in range(32)]
PREPARE = f"import _rust_probe\nORDER = _rust_probe.hashed({KEYS!r})\n"


def _order(guest_turns) -> list[str]:
    """The order a Rust `HashMap` held the keys in, made while an image was prepared and read
    back in a turn on that image. The driver answers nothing, so a draw that bypasses the
    preparation's pinned entropy reads the host's own."""
    t = guest_turns("snapshot")
    made = t.prepare(PREPARE)
    assert (made.value, made.trapped) == (0, None), made.describe()
    image = t.image()
    on = guest_turns("snapshot", image=image)
    read = on.turn("import json\nprint(json.dumps(ORDER))")
    assert (read.value, read.trapped) == (0, None), read.describe()
    return json.loads(read.text)


def test_rust_reads_entropy_through_the_wrap(guest_turns) -> None:
    """Two images prepared alike hold a Rust `HashMap` in the same order: the map's random keys
    were drawn through the wrap that pins entropy while an image is prepared. Without the build's
    entropy shim, Rust's standard library reads the host's entropy directly and the two orders
    differ."""
    first, second = _order(guest_turns), _order(guest_turns)
    assert sorted(first) == KEYS, first
    assert first == second, (first, second)


PYDANTIC_BUILT_IN = """
import json, sys, pydantic, pydantic_core
print(json.dumps({
    "builtin": "pydantic_core._pydantic_core" in sys.builtin_module_names,
    "core": pydantic_core.__version__,
    "pydantic": pydantic.VERSION,
    "file": pydantic_core.__file__,
}))
"""


@BINARY
def test_pydantic_core_is_built_in(guest, which) -> None:
    """pydantic-core's compiled module is a builtin module, its Python package and pydantic's are
    read from the stdlib zip, and the two are the pinned pair, pydantic-core 2.50.4 under pydantic
    2.14.3."""
    r = guest(which, ["-c", PYDANTIC_BUILT_IN])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert (got["builtin"], got["core"], got["pydantic"]) == (True, "2.50.4", "2.14.3"), got
    assert ".zip/pydantic_core/__init__.py" in got["file"], got["file"]


PYDANTIC_PANIC = """
import json, _rust_probe
from pydantic import BaseModel

class Point(BaseModel):
    x: int
    y: float

before = Point.model_validate_json('{"x": 1, "y": 2.5}').model_dump()
caught = []
try:
    _rust_probe.panic("probe")
except BaseException as e:
    caught.append([type(e).__module__, type(e).__name__, str(e)])
after = Point.model_validate({"x": "3", "y": 4}).model_dump()
print(json.dumps({"before": before, "caught": caught, "after": after}))
"""


@BINARY
def test_a_panic_after_pydantic_validates_is_caught(guest, which) -> None:
    """One unwinder and one personality serve every Rust module: a run validates a pydantic model,
    a panic in the probe raises `PanicException`, and the same model validates again in the same
    run."""
    r = guest(which, ["-c", PYDANTIC_PANIC])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got["before"] == {"x": 1, "y": 2.5}, got
    assert got["caught"] == [["pyo3_runtime", "PanicException", "probe"]], got
    assert got["after"] == {"x": 3, "y": 4.0}, got


PYDANTIC_PREPARE = """
from pydantic import BaseModel, ConfigDict

class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str

KEPT = Loose.model_validate_json('{"name": "a", "b": 1, "c": [2], "d": {"e": 3}}')
"""


def _pydantic_image(guest_turns) -> bytes:
    """The starting image a prelude makes that validates JSON into a model that keeps extra keys,
    whose map of them pydantic-core keys with ahash. The driver answers the clocks and each file's
    inode number and times, as for any image that must repeat (each instance has its own copy of
    the zip, whose metadata the import caches hold), and leaves entropy to the host, so a draw
    that bypasses the wrap reads the host's own."""
    t = guest_turns("snapshot", answered=True, host_entropy=True)
    made = t.prepare(PYDANTIC_PREPARE)
    assert (made.value, made.trapped) == (0, None), made.describe()
    return t.image()


def test_pydantic_core_reads_entropy_through_the_wrap(guest_turns) -> None:
    """Two images prepared alike by a prelude that builds a pydantic validator and validates JSON
    with it are the same bytes: the hash keys pydantic-core draws (ahash through getrandom, and the
    standard library's) come through the wrap that pins entropy while an image is prepared.
    Without the shim's getrandom definition, the keys are the host's and the images differ."""
    first, second = _pydantic_image(guest_turns), _pydantic_image(guest_turns)
    assert len(first) == len(second), (len(first), len(second))
    if first != second:
        pages = [
            i // 65536
            for i in range(0, len(first), 65536)
            if first[i : i + 65536] != second[i : i + 65536]
        ]
        pytest.fail(f"the two prepared images differ: {len(pages)} pages, first {pages[:8]}")


JSONSCHEMA_BUILT_IN = """
import importlib.metadata as md, json, sys
import jsonschema, jsonschema_specifications, referencing, rpds
print(json.dumps({
    "builtin": "rpds.rpds" in sys.builtin_module_names,
    "files": [m.__file__ for m in (rpds, referencing, jsonschema, jsonschema_specifications)],
    "versions": [md.version(d) for d in (
        "rpds-py", "referencing", "jsonschema-specifications", "jsonschema")],
    "map": repr(rpds.HashTrieMap({"a": 1}).insert("b", 2).remove("a")),
}))
"""


@BINARY
def test_rpds_is_built_in(guest, which) -> None:
    """rpds-py's compiled module is a builtin module, rpds' package and referencing's, jsonschema's
    and jsonschema-specifications' are read from the stdlib zip, each distribution's metadata gives
    its pin, and a persistent map answers as native rpds does."""
    r = guest(which, ["-c", JSONSCHEMA_BUILT_IN])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got["builtin"] is True, got
    names = ("rpds", "referencing", "jsonschema", "jsonschema_specifications")
    for name, file in zip(names, got["files"], strict=True):
        assert f".zip/{name}/__init__.py" in file, (name, file)
    assert got["versions"] == ["2026.9.1", "0.37.0", "2025.9.1", "4.26.0"], got
    assert got["map"] == "HashTrieMap({'b': 2})", got


RPDS_PANIC = """
import json
from rpds import HashTrieMap
from jsonschema import Draft202012Validator

class Raises:
    def __hash__(self):
        return 1
    def __eq__(self, other):
        raise ValueError("no")

caught = []
for stored, inserted in ((Raises(), Raises()), (1, 1.0)):
    try:
        HashTrieMap({stored: "a"}).insert(inserted, "b")
    except BaseException as e:
        caught.append([type(e).__module__, type(e).__name__])
schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
v = Draft202012Validator(schema)
after = [v.is_valid({"n": 1}), [e.message for e in v.iter_errors({"n": "x"})]]
print(json.dumps({"caught": caught, "after": after}))
"""


@BINARY
def test_a_panic_in_rpds_is_caught(guest, which) -> None:
    """rpds-py compares two keys of one hash with the stored key's `__eq__` and panics when it
    raises or answers anything but a bool: a key whose `__eq__` raises, and
    `HashTrieMap({1: "a"}).insert(1.0, "b")`, where `int.__eq__(1.0)` answers `NotImplemented`,
    each raise `pyo3_runtime.PanicException` from `insert`, as natively, and the same run then
    validates a document with jsonschema."""
    r = guest(which, ["-c", RPDS_PANIC])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got["caught"] == [["pyo3_runtime", "PanicException"]] * 2, got
    assert got["after"] == [True, ["'x' is not of type 'integer'"]], got


@pytest.mark.slow
def test_calamine_excel_job_matches_native(guest) -> None:
    """A workbook xlsxwriter writes in memory, with two sheets, every cell type and a merged
    range, read through python-calamine alone and through pandas' calamine engine beside its
    openpyxl engine, one openpyxl writes, and a file that is no workbook give native
    python-calamine 0.10.0's results, each result's length and SHA-256."""
    job = "calamine_excel"
    why = jobs.compare(jobs.expected_path(job).read_bytes(), jobs.run_in_guest(guest, job))
    assert why is None, f"{job}: {why}"


CALAMINE_BUILT_IN = """
import json, sys
from importlib.metadata import version
import python_calamine
print(json.dumps({
    "builtin": "python_calamine._python_calamine" in sys.builtin_module_names,
    "file": python_calamine.__file__,
    "version": version("python-calamine"),
}))
"""


@BINARY
def test_python_calamine_is_built_in(guest, which) -> None:
    """python-calamine's compiled module is a builtin module, its Python package is read from the
    stdlib zip, and its metadata names the pinned 0.10.0."""
    r = guest(which, ["-c", CALAMINE_BUILT_IN])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert (got["builtin"], got["version"]) == (True, "0.10.0"), got
    assert ".zip/python_calamine/__init__.py" in got["file"], got["file"]


CALAMINE_WRITE = """
import datetime, io, xlsxwriter
b = io.BytesIO()
wb = xlsxwriter.Workbook(b, {"in_memory": True})
ws = wb.add_worksheet("rows")
ws.write_row(0, 0, ["name", "count", "share", "kept"])
ws.write_row(1, 0, ["a", 1, 0.5, True])
ws.write_row(2, 0, ["b", 2, 1.25, False])
wb.close()
with open("/rw/book.xlsx", "wb") as f:
    f.write(b.getvalue())
"""

CALAMINE_READ = """
import io, json
import python_calamine as pc

def rows(book):
    return book.get_sheet_by_index(0).to_python()

by_path = rows(pc.CalamineWorkbook.from_path("/ro/book.xlsx"))
with open("/ro/book.xlsx", "rb") as f:
    by_file = rows(pc.CalamineWorkbook.from_filelike(f))
with open("/ro/book.xlsx", "rb") as f:
    by_bytes = rows(pc.load_workbook(io.BytesIO(f.read())))
print(json.dumps({"path": by_path, "file": by_file, "bytes": by_bytes}))
"""

CALAMINE_ROWS = [["name", "count", "share", "kept"], ["a", 1, 0.5, True], ["b", 2, 1.25, False]]


@BINARY
def test_calamine_reads_from_a_grant_a_file_and_bytes(guest, guest_workdir, which) -> None:
    """One workbook, written into a writable grant by one run, is read by the next from the same
    folder granted read-only three ways: by its path, from an open file and from bytes in memory.
    The last two read through a Python object while python-calamine has released the interpreter,
    which it takes again for each read; all three give the same rows, and the run exits 0."""
    folder = Path(tempfile.mkdtemp(prefix="book-", dir=guest_workdir))
    w = guest(which, ["-c", CALAMINE_WRITE], preopens=[("/rw", folder, True)])
    assert (w.exit_code, w.trapped) == (0, None), w.describe()
    r = guest(which, ["-c", CALAMINE_READ], preopens=[("/ro", folder, False)])
    assert (r.exit_code, r.trapped) == (0, None), r.describe()
    got = json.loads(r.text)
    assert got == {"path": CALAMINE_ROWS, "file": CALAMINE_ROWS, "bytes": CALAMINE_ROWS}, got
