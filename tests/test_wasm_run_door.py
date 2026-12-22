"""Unit tests for `wasiverse.run_wasm` `allow_host_call` and non-Python `/usr/local/lib` grants."""

from __future__ import annotations

import pathlib

import pytest
import wasiverse
import wasmtime

from tests._stored_modules import raises_both, run_wasm_both

# Calls the host door once, and exits 42 when the door answers that there is no host.
_DOOR_PROBE_WASM = bytes(
    wasmtime.wat2wasm(
        """(module
  (import "wasiverse_host" "call" (func $call (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (func (export "host_alloc") (param i32) (result i32) i32.const 64)
  (func (export "_start")
    i32.const 0 i32.const 0 i32.const 16 i32.const 20 call $call
    i32.const -1 i32.eq
    if (result i32) i32.const 42 else i32.const 1 end
    call $exit))"""
    )
)


def test_run_wasm_allow_host_door_validation_and_no_host_code() -> None:
    """Default `allow_host_call=False` rejects door-importing Wasm; `True` exposes DOOR_NO_HOST."""
    raises_both(
        TypeError, "allow_host_call must be a bool", _DOOR_PROBE_WASM, allow_host_call="yes"
    )

    raises_both(RuntimeError, "wasiverse_host::call", _DOOR_PROBE_WASM)

    res = run_wasm_both(_DOOR_PROBE_WASM, allow_host_call=True)
    assert not res.stopped
    assert res.exit_code == 42


def test_run_wasm_allows_usr_local_lib_grant_while_python_run_reserves_it(
    tmp_path: pathlib.Path,
) -> None:
    """Non-Python `run_wasm` permits `/usr/local/lib` grants while Python `run` reserves it."""
    lib_dir = tmp_path / "perl5"
    lib_dir.mkdir()
    grant = wasiverse.Grant(str(lib_dir), "/usr/local/lib/perl5", writable=False)

    with pytest.raises(ValueError) as refused:
        wasiverse.run("python", ["-c", "pass"], grants=[grant])
    assert str(refused.value) == (
        "mounting the library of 'python' failed: sandbox path '/usr/local/lib/perl5' is "
        "reserved for Python's library (/usr/local/lib)"
    )

    res = run_wasm_both(_DOOR_PROBE_WASM, grants=[grant], allow_host_call=True)
    assert res.exit_code == 42


def _blocks_and_locals(n_locals: int, n_loops: int) -> bytes:
    """One `_start` with `n_locals` i64 locals, `n_loops` loops that each hold a `br_if`, then a
    read of each local. Each loop is two branches, each after the last. The compiler's work on
    such a function grows with its branches times its locals, and with the square of its run of
    branches."""
    from tests._stored_modules import _section as section
    from tests._stored_modules import _uleb as uleb

    body = (
        b"\x01"
        + uleb(n_locals)
        + b"\x7e"
        + b"\x03\x40\x41\x00\x0d\x00\x0b" * n_loops
        + b"".join(b"\x20" + uleb(i) + b"\x1a" for i in range(n_locals))
        + b"\x0b"
    )
    return (
        b"\x00asm\x01\x00\x00\x00"
        + section(1, b"\x01\x60\x00\x00")
        + section(3, b"\x01\x00")
        + section(5, b"\x01\x00\x01")
        + section(7, b"\x02\x06_start\x00\x00\x06memory\x02\x00")
        + section(10, b"\x01" + uleb(len(body)) + body)
    )


def test_a_file_over_a_compile_limit_is_refused_before_it_is_compiled() -> None:
    """Compiling is outside the time limit, so a file whose function's shape would make the
    compiler's work grow far faster than the file is refused before it is compiled, by the
    limit it is over."""
    import time

    started = time.monotonic()
    raises_both(
        ValueError,
        r"estimated compile cost of at least 1001, over max_wasm_function_cost \(1000\), "
        r"mostly from 1496 branches across 3000 locals",
        _blocks_and_locals(3000, 3000),
    )
    raises_both(
        ValueError,
        r"over max_wasm_function_cost \(1000\), "
        r"mostly from 22250 branches that follow one another$",
        _blocks_and_locals(0, 12_501),
    )
    assert time.monotonic() - started < 10, "the refusal came after a compile"

    small = _blocks_and_locals(10, 1000)
    raises_both(ValueError, r"over max_wasm_bytes \(100\)", small, max_wasm_bytes=100)
    raises_both(ValueError, r"over max_wasm_function_cost \(1\)", small, max_wasm_function_cost=1)
    for name in ("max_wasm_bytes", "max_wasm_function_cost"):
        raises_both(
            ValueError, f"{name} must be positive, or None for no limit", small, **{name: -1}
        )
        raises_both(ValueError, f"{name} must be positive", small, **{name: 0})
        assert run_wasm_both(small, **{name: None}).exit_code == 0
    assert run_wasm_both(small, max_wasm_bytes=len(small)).exit_code == 0


def test_the_time_a_compile_takes_counts_against_the_time_limit() -> None:
    """A compile that uses the whole time limit leaves the program none: it ends as a timeout
    with none of its code run, not as a finish within the limit."""
    from tests._stored_modules import run_wasm_through_async

    # A compiled file is kept, so each entry gets a file of its own to compile.
    slow = _blocks_and_locals(1500, 1500)
    for run, wasm in (
        (wasiverse.run_wasm, slow),
        (run_wasm_through_async, _blocks_and_locals(1501, 1500)),
    ):
        done = run(wasm, timeout_s=0.01, max_wasm_function_cost=None)
        assert (done.stopped, done.exit_code, done.fuel_used) == ("timeout", None, None)
    # Once compiled, the file is kept, so the same call has the whole limit for the program.
    again = wasiverse.run_wasm(slow, timeout_s=5, max_wasm_function_cost=None)
    assert (again.stopped, again.exit_code) == (None, 0)
