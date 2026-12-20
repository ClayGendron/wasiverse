"""Unit tests for `wasiverse.run_wasm` `allow_host_call` and non-Python `/usr/local/lib` grants."""

from __future__ import annotations

import pathlib

import pytest
import wasiverse

from tests_wasiverse._stored_modules import raises_both, run_wasm_both


def _section(sec_id: int, body: bytes) -> bytes:
    assert len(body) < 128
    return bytes([sec_id, len(body)]) + body


def _build_door_probe_wasm() -> bytes:
    """Build a minimal valid Wasm module importing `wasiverse_host::call` and `proc_exit`."""
    types = _section(
        1,
        b"\x04"
        b"\x60\x04\x7f\x7f\x7f\x7f\x01\x7f"  # type 0: (i32,i32,i32,i32) -> i32
        b"\x60\x01\x7f\x00"  # type 1: (i32) -> ()
        b"\x60\x01\x7f\x01\x7f"  # type 2: (i32) -> i32
        b"\x60\x00\x00",  # type 3: () -> ()
    )
    imports = _section(
        2,
        b"\x02\x0ewasiverse_host\x04call\x00\x00\x16wasi_snapshot_preview1\x09proc_exit\x00\x01",
    )
    funcs = _section(3, b"\x02\x02\x03")
    mem = _section(5, b"\x01\x00\x01")
    exports = _section(
        7,
        b"\x03\x06memory\x02\x00\x0ahost_alloc\x00\x02\x06_start\x00\x03",
    )
    body_alloc = b"\x00\x41\xc0\x00\x0b"
    body_start = (
        b"\x00\x41\x00\x41\x00\x41\x10\x41\x14\x10\x00"
        b"\x41\x7f\x46\x04\x7f\x41\x2a\x05\x41\x01\x0b\x10\x01\x0b"
    )
    code = _section(
        10,
        b"\x02" + bytes([len(body_alloc)]) + body_alloc + bytes([len(body_start)]) + body_start,
    )
    return b"\x00asm\x01\x00\x00\x00" + types + imports + funcs + mem + exports + code


_DOOR_PROBE_WASM = _build_door_probe_wasm()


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
