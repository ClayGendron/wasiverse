"""The build's checks of a linked Python binary: its static constructors, its target features and
its imports, each compared whole with the reviewed list. One more constructor with a name already
reviewed, a missing one, or another order each fails; the real list passes."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest
import wasmtime

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import constructors, import_list, wasm  # noqa: E402

REVIEWED = list(constructors.REVIEWED_CONSTRUCTORS)


def test_the_reviewed_list_passes() -> None:
    assert constructors.list_errors(REVIEWED, REVIEWED) == []


@pytest.mark.parametrize("name", ["__cxx_global_var_init", "_GLOBAL__I_000100"])
def test_one_more_constructor_with_a_reviewed_name_fails(name: str) -> None:
    found = [*REVIEWED, name]
    assert constructors.list_errors(found, REVIEWED) == [
        f"{name}: a static constructor no review has read (1 more than reviewed)"
    ]


def test_a_new_name_and_a_missing_one_fail() -> None:
    found = [*REVIEWED[:-1], "_GLOBAL__sub_I_ft2font_wrapper.cpp"]
    assert constructors.list_errors(found, REVIEWED) == [
        "_GLOBAL__sub_I_ft2font_wrapper.cpp: a static constructor no review has read",
        f"{REVIEWED[-1]}: reviewed, but no longer linked",
    ]


def test_another_order_fails() -> None:
    found = [REVIEWED[1], REVIEWED[0], *REVIEWED[2:]]
    (error,) = constructors.list_errors(found, REVIEWED)
    assert error.startswith("the constructors run in another order than reviewed")


def _leb(n: int) -> bytes:
    out = b""
    while True:
        byte, n = n & 0x7F, n >> 7
        out += bytes([byte | (0x80 if n else 0)])
        if not n:
            return out


def _name(s: str) -> bytes:
    return _leb(len(s)) + s.encode()


def _with_features(module: bytes, features: list[str]) -> bytes:
    """The module with a `target_features` custom section appended, as wasm-ld writes it: a count,
    then a prefix byte and a name for each feature."""
    payload = _leb(len(features)) + b"".join(f[0].encode() + _name(f[1:]) for f in features)
    body = _name("target_features") + payload
    return module + b"\x00" + _leb(len(body)) + body


# A reactor's constructor runner as wasm-ld writes it: direct calls to each constructor, in order.
CTORS = """
(module
  (func $first)
  (func $second)
  (func $__wasm_call_ctors (call $first) (call $second))
  (func (export "_initialize") (call $__wasm_call_ctors)))
"""

# A runner that does more than call: whatever it does is named, so the list cannot hide it.
CTORS_WITH_A_STORE = """
(module
  (memory 1)
  (func $first)
  (func $__wasm_call_ctors (call $first) (i32.store (i32.const 0) (i32.const 1)))
  (func (export "_initialize") (call $__wasm_call_ctors)))
"""


def test_the_constructors_are_read_from_the_runner_by_name() -> None:
    assert wasm.call_ctors(wasm.parse(wasmtime.wat2wasm(CTORS))) == ["first", "second"]
    odd = wasm.call_ctors(wasm.parse(wasmtime.wat2wasm(CTORS_WITH_A_STORE)))
    assert odd == ["first", "<op 0x41>"]


def test_a_binary_without_the_runner_is_named() -> None:
    mod = wasm.parse(wasmtime.wat2wasm("(module (func $other))"))
    assert constructors.constructor_errors(mod) == [
        "the static constructors cannot be read: "
        "0 functions named __wasm_call_ctors in the name section"
    ]


def test_the_features_are_compared_whole() -> None:
    module = wasmtime.wat2wasm("(module)")
    exact = wasm.parse(_with_features(module, list(constructors.FEATURES)))
    assert wasm.target_features(exact) == list(constructors.FEATURES)
    assert constructors.feature_errors(exact) == []
    more = wasm.parse(_with_features(module, [*constructors.FEATURES, "+atomics"]))
    assert constructors.feature_errors(more) == [
        "+atomics: a feature the line does not compile for"
    ]
    fewer = wasm.parse(_with_features(module, list(constructors.FEATURES[1:])))
    assert constructors.feature_errors(fewer) == [
        f"{constructors.FEATURES[0]}: missing from target_features"
    ]
    assert constructors.feature_errors(wasm.parse(module)) == ["no target_features section"]


def test_the_import_list_is_the_recipe() -> None:
    assert import_list.LIST == REPO_ROOT / "recipes" / "guest-imports.txt"
    listed = import_list.listed()
    assert listed[("host", "call")] == 1
    assert all(n == 1 for n in listed.values())


def test_an_import_list_line_must_be_module_and_field(tmp_path: Path) -> None:
    bad = tmp_path / "imports.txt"
    bad.write_text("# comment\n\nhost call\nhost\n", encoding="utf-8")
    with pytest.raises(ValueError, match="imports.txt:4"):
        import_list.listed(bad)


def test_one_import_more_or_fewer_than_the_list_is_named() -> None:
    door = '(import "host" "call" (func (param i32 i32 i32 i32) (result i32)))'
    want = Counter({("host", "call"): 1, ("wasi_snapshot_preview1", "fd_write"): 1})
    mod = wasm.parse(wasmtime.wat2wasm(f'(module {door} (import "env" "sneak" (func)))'))
    assert import_list.errors(mod, want) == [
        "a new import: env sneak",
        "a listed import the binary lacks: wasi_snapshot_preview1 fd_write",
    ]
    exact = wasm.parse(
        wasmtime.wat2wasm(
            f'(module {door} (import "wasi_snapshot_preview1" "fd_write" '
            "(func (param i32 i32 i32 i32) (result i32))))"
        )
    )
    assert import_list.errors(exact, want) == []
