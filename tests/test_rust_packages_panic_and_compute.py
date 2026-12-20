"""The packages compiled from Rust in the `python` program: pydantic-core, rpds-py and
python-calamine are built in and compute as natively; a Rust panic behind PyO3 raises
`PanicException` and the program goes on; a panic nothing can catch stops the run with its
message; and the random keys Rust draws while a snapshot is made are fixed with the snapshot's.

`_rust_probe` is the program's own module: it panics on purpose and builds a Rust `HashMap`, so
these checks reach Rust's panic and hashing paths apart from any package.
"""

from __future__ import annotations

import json
from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import describe, python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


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


def test_orjson_is_not_in_the_set(artifacts_ready: Path) -> None:
    """orjson is neither built in nor importable, while the program's own Rust module is."""
    got = python_json(ORJSON_ABSENT)
    assert got == {"orjson_builtin": False, "probe_builtin": True, "imported": False}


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


def test_a_rust_panic_raises_panicexception(artifacts_ready: Path) -> None:
    """A panic inside a PyO3 function raises `pyo3_runtime.PanicException` with its message; the
    same run then calls rpds, a thousand panics in a loop are each caught, and the run exits 0."""
    got = python_json(PANICS)
    assert got["caught"] == [["pyo3_runtime", "PanicException", "probe"]], got
    assert (got["loop"], got["after"]) == (1000, [1, "x"]), got


def test_a_session_turn_that_panics_fails_and_the_next_runs(artifacts_ready: Path) -> None:
    """In a session, a turn whose panic is not caught fails as a Python error does, and the next
    turn of the same session runs."""
    with wasiverse.open_session("python") as session:
        first = session.run("import _rust_probe\n_rust_probe.panic('in a turn')")
        assert first.stopped is None and first.exit_code != 0, describe(first)
        assert b"PanicException" in first.stderr, describe(first)
        second = session.run(
            "import json, rpds\nprint(json.dumps(dict(rpds.HashTrieMap({'next': True}))))"
        )
        assert (second.exit_code, second.stopped) == (0, None), describe(second)
        assert second.stdout == b'{"next": true}\n'


def test_a_panic_in_c_stops_the_run_with_its_message(artifacts_ready: Path) -> None:
    """A panic inside a plain C entry point cannot unwind out of it: the run is stopped by a trap
    with the panic's message on stderr, and the next run starts clean."""
    done = python("import _rust_probe\n_rust_probe.panic_in_c('probe in c')")
    assert done.exit_code is None and done.stopped is not None, describe(done)
    assert b"probe in c" in done.stderr, describe(done)
    again = python("import rpds\nprint(rpds.HashTrieMap({'ok': 1})['ok'])")
    assert (again.exit_code, again.stopped, again.stdout) == (0, None, b"1\n"), describe(again)


KEYS = [f"key-{i:02d}" for i in range(32)]
PREPARE = f"import _rust_probe\nORDER = _rust_probe.hashed({KEYS!r})\n"


def _order_in_a_snapshot() -> list[str]:
    """The order a Rust `HashMap` held the keys in, made while a snapshot was made and read back
    by a run from that snapshot."""
    snapshot = wasiverse.make_snapshot("python", PREPARE)
    done = wasiverse.run(
        "python", ["-c", "import json\nprint(json.dumps(ORDER))"], snapshot=snapshot
    )
    assert (done.exit_code, done.stopped) == (0, None), describe(done)
    return list(json.loads(done.stdout))


def test_rust_draws_its_random_keys_from_the_snapshots_fixed_bytes(artifacts_ready: Path) -> None:
    """Two snapshots made alike hold a Rust `HashMap` in the same order: Rust's standard library
    drew its random keys from the bytes fixed while a snapshot is made, not from the host's."""
    first, second = _order_in_a_snapshot(), _order_in_a_snapshot()
    assert sorted(first) == KEYS, first
    assert first == second


PYDANTIC_PREPARE = """
from pydantic import BaseModel, ConfigDict

class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str

KEPT = Loose.model_validate_json('{"name": "a", "b": 1, "c": [2], "d": {"e": 3}}')
"""


def _saved_snapshot(path: Path) -> tuple[dict[str, object], bytes]:
    """A saved snapshot's header, less the time it was made, and its memory's bytes."""
    magic, header, memory = path.read_bytes().split(b"\n", 2)
    assert magic == b"wasiverse snapshot", magic
    fields = json.loads(header)
    fields["origin"].pop("made_at")
    return fields, memory


def test_two_snapshots_that_validate_with_pydantic_are_the_same_bytes(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """Two snapshots made alike by code that validates JSON into a model that keeps its extra
    keys, which pydantic-core keys by a random hash, hold the same memory: its hash keys come from
    the bytes fixed while a snapshot is made. Only the time each was made differs."""
    saved = []
    for name in ("first", "second"):
        path = tmp_path / f"{name}.snapshot"
        wasiverse.make_snapshot("python", PYDANTIC_PREPARE).save(path)
        saved.append(_saved_snapshot(path))
    (first_header, first), (second_header, second) = saved
    assert first_header == second_header
    assert len(first) == len(second)
    differ = [
        i // 65536
        for i in range(0, len(first), 65536)
        if first[i : i + 65536] != second[i : i + 65536]
    ]
    assert differ == [], f"the two snapshots differ in {len(differ)} pages, first {differ[:8]}"


PYDANTIC_BUILT_IN = """
import json, sys, pydantic, pydantic_core
print(json.dumps({
    "builtin": "pydantic_core._pydantic_core" in sys.builtin_module_names,
    "core": pydantic_core.__version__,
    "pydantic": pydantic.VERSION,
    "file": pydantic_core.__file__,
}))
"""


def test_pydantic_core_is_built_in(artifacts_ready: Path) -> None:
    """pydantic-core's compiled module is built in, its package and pydantic's are read from the
    archive, and the two are the pinned pair."""
    got = python_json(PYDANTIC_BUILT_IN)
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


def test_a_panic_after_pydantic_validates_is_caught(artifacts_ready: Path) -> None:
    """One unwinder serves every Rust module: a model validates, a panic in another module raises
    `PanicException`, and the same model validates again in the same run."""
    got = python_json(PYDANTIC_PANIC)
    assert got["before"] == {"x": 1, "y": 2.5}, got
    assert got["caught"] == [["pyo3_runtime", "PanicException", "probe"]], got
    assert got["after"] == {"x": 3, "y": 4.0}, got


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


def test_rpds_is_built_in(artifacts_ready: Path) -> None:
    """rpds-py's compiled module is built in, rpds', referencing's, jsonschema's and
    jsonschema-specifications' packages are read from the archive at their pinned versions, and a
    persistent map answers as natively."""
    got = python_json(JSONSCHEMA_BUILT_IN)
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


def test_a_panic_in_rpds_is_caught(artifacts_ready: Path) -> None:
    """rpds-py panics when a key's `__eq__` raises or answers anything but a bool: each insert
    raises `PanicException`, as natively, and the same run then validates with jsonschema."""
    got = python_json(RPDS_PANIC)
    assert got["caught"] == [["pyo3_runtime", "PanicException"]] * 2, got
    assert got["after"] == [True, ["'x' is not of type 'integer'"]], got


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


def test_python_calamine_is_built_in(artifacts_ready: Path) -> None:
    got = python_json(CALAMINE_BUILT_IN)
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


def test_calamine_reads_a_workbook_by_path_from_a_file_and_from_bytes(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A workbook one run writes into a writable folder is read by the next, from the same folder
    given read-only, three ways: by its path, from an open file and from bytes in memory. The last
    two read through a Python object while python-calamine has let go of the interpreter."""
    written = python(CALAMINE_WRITE, grants=[wasiverse.Grant(str(tmp_path), "/rw", writable=True)])
    assert (written.exit_code, written.stopped) == (0, None), describe(written)
    got = python_json(CALAMINE_READ, grants=[wasiverse.Grant(str(tmp_path), "/ro")])
    assert got == {"path": CALAMINE_ROWS, "file": CALAMINE_ROWS, "bytes": CALAMINE_ROWS}
