"""Small WebAssembly modules assembled byte by byte, and file providers that record their calls.

The modules stand in for a stored module an embedder keeps in its own file store. Each is built
from a few WASI calls so that a test can read exactly what the guest does: open one file under the
first preopened directory, read it, write what it read to standard output, and then either exit or
spin until its fuel, its deadline or a cancel ends it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import uuid
from typing import Any

import pytest
import wasiverse

I32 = 0x7F
I64 = 0x7E

# The WASI calls the modules import, with their parameter and result types.
_IMPORTS: tuple[tuple[str, tuple[int, ...], tuple[int, ...]], ...] = (
    ("path_open", (I32, I32, I32, I32, I32, I64, I64, I32, I32), (I32,)),
    ("fd_read", (I32, I32, I32, I32), (I32,)),
    ("fd_write", (I32, I32, I32, I32), (I32,)),
    ("proc_exit", (I32,), ()),
)
_PATH_OPEN, _FD_READ, _FD_WRITE, _PROC_EXIT = range(4)

# Where the module keeps its values in linear memory.
_OPENED_FD = 0
_SPARE_FD = 4
_NREAD = 8
_READ_IOV = 16
_WRITE_IOV = 32
_NWRITTEN = 40
_PATH = 64
_BUFFER = 1024
_BUFFER_LEN = 4096

# The right to read from a file descriptor, the only one the module asks for.
_RIGHT_FD_READ = 1 << 1


def _uleb(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _sleb(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        done = (n == 0 and not byte & 0x40) or (n == -1 and byte & 0x40)
        out.append(byte if done else byte | 0x80)
        if done:
            return bytes(out)


def _vec(items: list[bytes]) -> bytes:
    return _uleb(len(items)) + b"".join(items)


def _name(text: str) -> bytes:
    raw = text.encode()
    return _uleb(len(raw)) + raw


def _section(sec_id: int, body: bytes) -> bytes:
    return bytes([sec_id]) + _uleb(len(body)) + body


def _i32(n: int) -> bytes:
    return b"\x41" + _sleb(n)


def _i64(n: int) -> bytes:
    return b"\x42" + _sleb(n)


def _call(idx: int) -> bytes:
    return b"\x10" + _uleb(idx)


def _store(addr: int, value: bytes) -> bytes:
    return _i32(addr) + value + b"\x36\x02\x00"


def _load(addr: int) -> bytes:
    return _i32(addr) + b"\x28\x02\x00"


def _exit_if_nonzero(code: int) -> bytes:
    return b"\x04\x40" + _i32(code) + _call(_PROC_EXIT) + b"\x0b"


def _open(path_len: int, fd_slot: int, exit_code: int) -> bytes:
    return b"".join(
        [
            _i32(3),
            _i32(1),
            _i32(_PATH),
            _i32(path_len),
            _i32(0),
            _i64(_RIGHT_FD_READ),
            _i64(0),
            _i32(0),
            _i32(fd_slot),
            _call(_PATH_OPEN),
            _exit_if_nonzero(exit_code),
        ]
    )


def cat_module(
    path: str = "data.txt",
    *,
    spin_after: bool = False,
    open_twice: bool = False,
    repeat: bool = False,
) -> bytes:
    """Open `path` under file descriptor 3, print what one read returns, then exit 0 or spin.

    It exits 1 when the open fails and 2 when the read fails, so a test sees which call a limit
    refused. With `open_twice` it first opens the file once more and keeps that descriptor, so a
    limit of one open file refuses the second open. With `spin_after` it loops forever once it has
    printed. With `repeat` it opens, reads and prints again and again, never closing what it
    opened, so it calls its provider until a limit or a cancel ends it.
    """
    raw_path = path.encode()
    open_read_print = b"".join(
        [
            _open(len(raw_path), _OPENED_FD, 1),
            _store(_READ_IOV, _i32(_BUFFER)),
            _store(_READ_IOV + 4, _i32(_BUFFER_LEN)),
            _load(_OPENED_FD),
            _i32(_READ_IOV),
            _i32(1),
            _i32(_NREAD),
            _call(_FD_READ),
            _exit_if_nonzero(2),
            _store(_WRITE_IOV, _i32(_BUFFER)),
            _store(_WRITE_IOV + 4, _load(_NREAD)),
            _i32(1),
            _i32(_WRITE_IOV),
            _i32(1),
            _i32(_NWRITTEN),
            _call(_FD_WRITE),
            b"\x1a",
        ]
    )
    if repeat:
        open_read_print = b"\x03\x40" + open_read_print + b"\x0c\x00\x0b"
    body = b"".join(
        [
            _open(len(raw_path), _SPARE_FD, 3) if open_twice else b"",
            open_read_print,
            b"\x03\x40\x0c\x00\x0b" if spin_after else b"",
            _i32(0),
            _call(_PROC_EXIT),
        ]
    )
    return _assemble(body, data=[(_PATH, raw_path)])


def spin_module() -> bytes:
    """Loop forever, so only fuel, a deadline or a cancel ends the guest."""
    return _assemble(b"\x03\x40\x0c\x00\x0b", data=[])


def with_nonce(wasm: bytes) -> bytes:
    """The same module with a custom section of fresh bytes, so no cache has compiled it yet."""
    return wasm + _section(0, _name("nonce") + uuid.uuid4().bytes)


def _assemble(start_body: bytes, *, data: list[tuple[int, bytes]]) -> bytes:
    types = [
        b"\x60" + _vec([bytes([p]) for p in ps]) + _vec([bytes([r]) for r in rs])
        for _, ps, rs in _IMPORTS
    ]
    types.append(b"\x60\x00\x00")
    imports = [
        _name("wasi_snapshot_preview1") + _name(name) + b"\x00" + _uleb(i)
        for i, (name, _, _) in enumerate(_IMPORTS)
    ]
    start_idx = len(_IMPORTS)
    code = _vec([]) + start_body + b"\x0b"
    data_segs = [b"\x00" + _i32(off) + b"\x0b" + _uleb(len(raw)) + raw for off, raw in data]
    return b"".join(
        [
            b"\x00asm\x01\x00\x00\x00",
            _section(1, _vec(types)),
            _section(2, _vec(imports)),
            _section(3, _vec([_uleb(start_idx)])),
            _section(5, _vec([b"\x00\x01"])),
            _section(
                7,
                _vec([_name("memory") + b"\x02\x00", _name("_start") + b"\x00" + _uleb(start_idx)]),
            ),
            _section(10, _vec([_uleb(len(code)) + code])),
            _section(11, _vec(data_segs)),
        ]
    )


class RecordingProvider:
    """A read-only `FileProvider` over a dict of files that records every call it answers."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def _dirs(self) -> set[str]:
        out = {"/"}
        for p in self.files:
            parts = p.split("/")[1:-1]
            for i in range(1, len(parts) + 1):
                out.add("/" + "/".join(parts[:i]))
        return out

    def do_stat(self, path: str) -> Any:
        self.calls.append(("stat", path))
        if path in self._dirs():
            return wasiverse.Stat("dir", 0, 1)
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]), 1)
        return wasiverse.Errno.ENOENT

    def do_list(self, path: str) -> Any:
        self.calls.append(("list", path))
        prefix = "/" if path == "/" else path + "/"
        names = {p[len(prefix) :].split("/")[0] for p in self.files if p.startswith(prefix)}
        return [(n, "dir" if prefix + n in self._dirs() else "file") for n in sorted(names)]

    def do_read(self, path: str) -> Any:
        self.calls.append(("read", path))
        return self.files.get(path, wasiverse.Errno.ENOENT)


class SyncProvider(RecordingProvider):
    def stat(self, path: str) -> Any:
        return self.do_stat(path)

    def list(self, path: str) -> Any:
        return self.do_list(path)

    def read(self, path: str) -> Any:
        return self.do_read(path)


class AsyncProvider(RecordingProvider):
    """Every method a run can reach is `async def`."""

    async def stat(self, path: str) -> Any:
        return self.do_stat(path)

    async def list(self, path: str) -> Any:
        return self.do_list(path)

    async def read(self, path: str) -> Any:
        return self.do_read(path)


class CountingExecutor(concurrent.futures.ThreadPoolExecutor):
    """A worker pool that keeps every future it is given, so a test counts the work it received."""

    def __init__(self) -> None:
        super().__init__(max_workers=2, thread_name_prefix="test-owned")
        self.futures: list[concurrent.futures.Future[Any]] = []

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> concurrent.futures.Future[Any]:
        fut = super().submit(fn, *args, **kwargs)
        self.futures.append(fut)
        return fut


def run_wasm_through_async(wasm: Any, *args: Any, **kwargs: Any) -> wasiverse.Completed:
    """Run `run_wasm_async` to its end on a fresh event loop."""
    return asyncio.run(wasiverse.run_wasm_async(wasm, *args, **kwargs))


def run_wasm_both(wasm: Any, *args: Any, **kwargs: Any) -> wasiverse.Completed:
    """Run one module through `run_wasm` and `run_wasm_async`; both must give the same result.

    The comparison covers what the guest did: its exit code, both streams, how it trapped and the
    fuel it used. It returns the synchronous entry's result for the caller's own assertions.
    """
    sync = wasiverse.run_wasm(wasm, *args, **kwargs)
    via_async = run_wasm_through_async(wasm, *args, **kwargs)
    for field in ("exit_code", "stdout", "stderr", "stopped", "fuel_used"):
        assert getattr(via_async, field) == getattr(sync, field), field
    return sync


def raises_both(exc: type[BaseException], match: str, wasm: Any, **kwargs: Any) -> None:
    """Both entries refuse the same call with the same exception."""
    with pytest.raises(exc, match=match):
        wasiverse.run_wasm(wasm, **kwargs)
    with pytest.raises(exc, match=match):
        run_wasm_through_async(wasm, **kwargs)
