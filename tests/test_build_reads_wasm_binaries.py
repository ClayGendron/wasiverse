"""The build's reader of the wasm binary format and its wall rule, on small modules of known shape.

The modules are written here in the text format and assembled with wasmtime's `wat2wasm`, so the
reader is held to what an engine's own assembler writes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import wasmtime

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import wasm  # noqa: E402

WASI = "wasi_snapshot_preview1"
DOOR_IMPORT = '(import "host" "call" (func $door (param i32 i32 i32 i32) (result i32)))'

# A reactor with the door, one WASI import, and the exports a Python reactor has.
PLAIN_REACTOR = f"""
(module
  {DOOR_IMPORT}
  (import "{WASI}" "random_get" (func $random (param i32 i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "_initialize"))
  (func (export "wizer.initialize"))
  (func (export "run") (result i32) (i32.const 0))
  (func (export "host_alloc") (param i32) (result i32) (i32.const 1024))
)
"""

# The same with a third import, from neither WASI nor the door.
THIRD_IMPORT = f"""
(module
  {DOOR_IMPORT}
  (import "env" "sneak" (func $sneak (param i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "_initialize"))
)
"""

WRONG_DOOR_TYPE = """
(module
  (import "host" "call" (func $door (param i32) (result i32)))
  (memory (export "memory") 1)
  (func (export "run") (result i32) (i32.const 0)))
"""

COMMAND_EXIT_7 = f"""
(module
  (import "{WASI}" "proc_exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (func (export "_start") (call $exit (i32.const 7))))
"""

# The exception-handling proposal's standard form: a tag, and a function type naming exnref.
EXCEPTIONS = """
(module
  (type (func (param exnref)))
  (tag $e (param i32))
  (func (export "throws") (throw $e (i32.const 1))))
"""

# One imported tag and one defined: the module's tag count is two.
IMPORTED_AND_DEFINED_TAGS = """
(module
  (import "env" "outer" (tag $outer (param i32)))
  (tag $inner (param i32))
  (func (export "throws") (throw $inner (i32.const 1))))
"""


def _parse(tmp_path: Path, wat: str) -> wasm.Module:
    """The module assembled into a file and read back by the path, as the build reads a binary."""
    path = tmp_path / "module.wasm"
    path.write_bytes(wasmtime.wat2wasm(wat))
    return wasm.parse_file(path)


def test_reads_imports_types_and_exports(tmp_path: Path) -> None:
    mod = _parse(tmp_path, PLAIN_REACTOR)
    door = [i for i in mod.imports if i.module == "host"]
    assert [(i.name, i.kind, i.type) for i in door] == [("call", "func", wasm.DOOR_TYPE)]
    assert {"memory", "_initialize", "wizer.initialize", "run", "host_alloc"} <= set(mod.exports)
    assert mod.exports["memory"] == "memory"


def test_wall_holds_for_wasi_and_the_door(tmp_path: Path) -> None:
    assert wasm.wall_errors(_parse(tmp_path, PLAIN_REACTOR)) == []


def test_wall_names_a_third_import(tmp_path: Path) -> None:
    mod = _parse(tmp_path, THIRD_IMPORT)
    assert wasm.wall_errors(mod) == ["third import env::sneak (func)"]


def test_wall_names_a_door_of_the_wrong_type(tmp_path: Path) -> None:
    mod = _parse(tmp_path, WRONG_DOOR_TYPE)
    assert wasm.wall_errors(mod) == [
        "host::call has type (i32) -> (i32), not " + str(wasm.DOOR_TYPE)
    ]


def test_wall_requires_the_door(tmp_path: Path) -> None:
    mod = _parse(tmp_path, COMMAND_EXIT_7)
    assert {i.module for i in mod.imports} == {WASI}
    assert set(mod.exports) == {"memory", "_start"}
    assert wasm.wall_errors(mod) == ["no host::call import (the door)"]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\x7fELF\x02\x01\x01\x00", "bad magic"),
        (b"\0asm\x0d\x00\x01\x00", "not a core module"),
        (b"\0asm\x01\0\0\0\x02\x05\x01", "runs past the end"),
    ],
)
def test_rejects_what_is_not_a_core_module(data: bytes, message: str) -> None:
    with pytest.raises(wasm.WasmError, match=message):
        wasm.parse(data)


def test_reads_exnref_and_the_tag_section(tmp_path: Path) -> None:
    mod = _parse(tmp_path, EXCEPTIONS)
    assert mod.types[0].params == ("exnref",)
    assert wasm.TAG_SECTION in mod.sections


def test_a_module_without_exceptions_has_no_tag_section(tmp_path: Path) -> None:
    assert wasm.TAG_SECTION not in _parse(tmp_path, PLAIN_REACTOR).sections


def test_counts_defined_and_imported_tags(tmp_path: Path) -> None:
    """The tag count reads the tag section and the tag imports, so an odd count is seen."""
    defined = _parse(tmp_path, EXCEPTIONS)
    assert (defined.tags, wasm.tag_count(defined)) == (1, 1)
    both = _parse(tmp_path, IMPORTED_AND_DEFINED_TAGS)
    assert (both.tags, wasm.tag_count(both)) == (1, 2)
    assert wasm.tag_count(_parse(tmp_path, PLAIN_REACTOR)) == 0
