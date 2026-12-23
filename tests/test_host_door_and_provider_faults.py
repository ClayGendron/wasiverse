"""A hostile program at the host door, and a host whose own code misbehaves.

The door is the one call a program makes into its host's code. A program can hand it a pointer
past its memory, call it again from inside the allocator the host uses to answer, or answer the
allocator with a place that does not fit. And the host's own code (an `on_host_call` function or a
mount provider) can raise, answer with the wrong type, or answer with an object whose methods lie.
Each must end as a refusal the program sees, a fault the caller is told of, or the caller's own
exception: never a crash, a hang, a write the program never asked for, or a warning.
"""

from __future__ import annotations

import array
import asyncio
import errno
import gc
import json
import struct
import threading
import warnings
from collections.abc import Callable
from typing import Any

import pytest
import wasiverse
from wasiverse import Errno, Mount, RefusedWrite, Stat

from tests._embedding_cases import MemoryProvider
from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import run_child, wasm_of
from tests.test_python_session_endings import StagingHandles

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

EIO, EFBIG, ENOENT, EACCES, ENOSPC = 29, 22, 44, 2, 51  # as a WASI program numbers them
EBADF, ELOOP = 8, 32


def door_module(ptr: int, length: int, nested: int | str | None = None) -> bytes:
    """A program that calls the door once with the request at `ptr`, `length` and writes four
    numbers to its stdout: the door's return code, the answer's length, how many bytes of the
    answer are not zero, and what a nested call from inside `host_alloc` returned (7 if none
    was made). `nested` is how many nested calls `host_alloc` makes, or "always"."""
    if nested is None:
        guard = "(i32.const 0)"
    elif nested == "always":
        guard = "(i32.const 1)"
    else:
        guard = f"(i32.lt_u (global.get $depth) (i32.const {nested}))"
    return wasm_of(f"""
(module
  (import "wasiverse_host" "call" (func $door (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 16) "abc")
  (global $next (mut i32) (i32.const 1024))
  (global $depth (mut i32) (i32.const 0))
  (global $nested (mut i32) (i32.const 7))
  (func (export "host_alloc") (param $n i32) (result i32) (local $p i32)
    (if {guard} (then
      (global.set $depth (i32.add (global.get $depth) (i32.const 1)))
      (global.set $nested
        (call $door (i32.const 16) (i32.const 3) (i32.const 200) (i32.const 204)))))
    (local.set $p (global.get $next))
    (global.set $next (i32.add (global.get $next) (local.get $n)))
    (local.get $p))
  (func (export "_start") (local $rc i32) (local $p i32) (local $i i32)
    (local.set $rc
      (call $door (i32.const {ptr}) (i32.const {length}) (i32.const 100) (i32.const 104)))
    (if (i32.eqz (local.get $rc)) (then
      (local.set $p (i32.load (i32.const 100)))
      (block $end (loop $next
        (br_if $end (i32.ge_u (i32.add (local.get $p) (local.get $i)) (i32.const 65536)))
        (br_if $end (i32.eqz (i32.load8_u (i32.add (local.get $p) (local.get $i)))))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (br $next)))))
    (i32.store (i32.const 300) (local.get $rc))
    (i32.store (i32.const 304) (i32.load (i32.const 104)))
    (i32.store (i32.const 308) (local.get $i))
    (i32.store (i32.const 312) (global.get $nested))
    (i32.store (i32.const 400) (i32.const 300))
    (i32.store (i32.const 404) (i32.const 16))
    (drop (call $write (i32.const 1) (i32.const 400) (i32.const 1) (i32.const 408)))))
""")


def through_door(module: bytes, host: Callable[[bytes], Any]) -> tuple[int, int, int, int]:
    done = wasiverse.run_wasm(module, on_host_call=host)
    assert (done.exit_code, done.stopped, len(done.stdout)) == (0, None, 16), done
    return struct.unpack("<4i", done.stdout)


def test_a_request_past_the_programs_memory_never_reaches_the_host() -> None:
    """A request whose bytes run past the end of the program's memory fails the call with the
    host-fault code, -2, and the host is never called; a good request from the same program is
    answered with its bytes."""
    seen: list[bytes] = []

    def host(request: bytes) -> bytes:
        seen.append(bytes(request))
        return b"yyy"

    assert through_door(door_module(65530, 16), host)[0] == -2
    assert seen == []
    assert through_door(door_module(16, 3), host) == (0, 3, 3, 7)
    assert seen == [b"abc"]


def test_a_host_failure_or_an_answer_that_does_not_fit_is_a_fault_code() -> None:
    """A host function that raises, and an answer larger than the program's memory, each return
    -2 to the program, which runs on to its end. An empty answer is an answer."""

    def raises(request: bytes) -> bytes:
        raise RuntimeError("the host failed")

    assert through_door(door_module(16, 3), raises)[0] == -2
    assert through_door(door_module(16, 3), lambda r: b"y" * 200_000)[0] == -2
    assert through_door(door_module(16, 3), lambda r: b"") == (0, 0, 0, 7)


class _Converts(bytes):
    """bytes whose own `__bytes__` gives a different, longer value."""

    def __bytes__(self) -> bytes:
        return b"q" * 5000


class _ConvertsArray(bytearray):
    def __bytes__(self) -> bytes:
        return b"q" * 5000


class _ShortLen(bytes):
    def __len__(self) -> int:
        return 1


class _ConvertsToLiar(bytes):
    """Converts to bytes that say they are one byte long."""

    def __bytes__(self) -> bytes:
        return _ShortLen(b"q" * 3000)


@pytest.mark.parametrize(
    ("make", "count"),
    [
        (lambda: _Converts(b"ok"), 5000),
        (lambda: _ConvertsArray(b"ok"), 5000),
        (lambda: _ConvertsToLiar(b"x"), 3000),
        (lambda: bytearray(b"q" * 3000), 3000),
        (lambda: memoryview(array.array("i", [0x71717171] * 300)), 1200),
    ],
    ids=["bytes subclass", "bytearray subclass", "length that lies", "bytearray", "memoryview"],
)
def test_an_answer_is_copied_as_the_bytes_it_converts_to(
    make: Callable[[], Any], count: int
) -> None:
    """An answer is copied as the bytes `bytes()` makes of it, all of them, whatever the object
    says of its own length: the program's buffer is exactly as long as the bytes written."""
    assert through_door(door_module(16, 3), lambda r: make()) == (0, count, count, 7)


@pytest.mark.parametrize("answer", ["abc", None, 5], ids=["str", "None", "int"])
def test_an_answer_that_is_not_bytes_is_a_fault_code(answer: Any) -> None:
    """A host function that answers with something other than bytes fails the call with -2."""
    assert through_door(door_module(16, 3), lambda r: answer)[0] == -2


@pytest.mark.parametrize("nested", [3, "always"], ids=["three times", "always"])
def test_a_door_call_from_inside_the_answer_is_refused(nested: int | str) -> None:
    """A program whose allocator calls the door again while the host is answering gets -2 from
    the inner call, the outer call is answered, and the host was called once."""
    seen: list[bytes] = []

    def host(request: bytes) -> bytes:
        seen.append(bytes(request))
        return b"cba"

    assert through_door(door_module(16, 3, nested), host) == (0, 3, 3, -2)
    assert len(seen) == 1


@pytest.mark.parametrize("error", [SystemExit, KeyboardInterrupt])
def test_a_host_function_that_raises_to_stop_stops_the_caller(error: type[BaseException]) -> None:
    """SystemExit or KeyboardInterrupt from the host function is the caller's to handle: it is
    raised from `run_wasm`, and the next run is unharmed."""

    def host(request: bytes) -> bytes:
        raise error()

    with pytest.raises(error):
        wasiverse.run_wasm(door_module(16, 3), on_host_call=host)
    assert through_door(door_module(16, 3), lambda r: b"yyy") == (0, 3, 3, 7)


@pytest.mark.usefixtures("artifacts_ready")
def test_an_answer_larger_than_python_may_hold_is_an_error_in_python() -> None:
    """A 300 MiB answer to a Python program limited to 256 MiB of memory is an OSError in the
    program, which catches it and runs on to exit 0."""
    code = (
        "import _host\n"
        "try:\n"
        "    _host.call(b'big')\n"
        "except OSError:\n"
        "    print('refused')\n"
        "print('after')\n"
    )
    done = wasiverse.run(
        "python", ["-c", code], on_host_call=lambda r: bytes(300 << 20), max_memory_bytes=256 << 20
    )
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"refused\nafter\n"), done


class _Faulty:
    """A read-only provider that answers one method with `how(path)`, and every other well."""

    def __init__(self, method: str, how: Callable[[str], Any]) -> None:
        self.method, self.how = method, how
        self.calls = {"stat": 0, "list": 0, "read": 0}

    def _answer(self, method: str, path: str, normal: Any) -> Any:
        self.calls[method] += 1
        return self.how(path) if method == self.method else normal

    def stat(self, path: str) -> Any:
        return self._answer("stat", path, Stat("dir" if path == "/" else "file", 1))

    def list(self, path: str) -> Any:
        return self._answer("list", path, [("x", "file")])

    def read(self, path: str) -> Any:
        return self._answer("read", path, b"x")


def _broken(path: str) -> Any:
    raise ValueError("the provider broke\nsecond line")


async def _coroutine() -> bytes:
    return b"x"


class _BrokenIterator:
    def __iter__(self) -> _BrokenIterator:
        return self

    def __next__(self) -> Any:
        raise RuntimeError("the iterator broke")


class _BrokenBuffer(bytearray):
    def __buffer__(self, flags: int) -> memoryview:
        raise BufferError("no buffer today")


class _Masked:
    """An object whose `__class__` raises when asked."""

    @property
    def __class__(self) -> type:  # type: ignore[override]
        raise RuntimeError("no class")


class _FakeErrno:
    """An object that says it is an Errno and is not one."""

    def __init__(self, value: int) -> None:
        self.value = value

    @property
    def __class__(self) -> type:  # type: ignore[override]
        return Errno

    def __int__(self) -> int:
        return self.value

    __index__ = __int__

    def __eq__(self, other: object) -> bool:
        return False

    __hash__ = object.__hash__


class _NameRaises(type):
    @property
    def __name__(cls) -> str:  # type: ignore[override]
        raise ValueError("metaclass name")


class _Nameless(Exception, metaclass=_NameRaises):
    """An exception whose class name raises when read."""


class _HostileText(str):
    def strip(self, *args: Any) -> str:
        raise ValueError("strip")


class _TextRaises(Exception):
    def __str__(self) -> str:
        return _HostileText("text")


def _raising(error: BaseException) -> Callable[..., Any]:
    def answer(*args: Any) -> Any:
        raise error

    return answer


def _past_the_bound(path: str) -> memoryview:
    import mmap

    return memoryview(mmap.mmap(-1, 512 << 20))


# Each wrong answer, the method it is given for, and the fault the caller is told of.
WRONG_ANSWERS: dict[str, tuple[str, Callable[[str], Any], str]] = {
    "raises": ("read", _broken, "ValueError: the provider broke"),
    "None": ("read", lambda p: None, "bad answer: NoneType"),
    "text": ("read", lambda p: "text", "bad answer: str"),
    "object": ("stat", lambda p: object(), "bad answer: object"),
    "int": ("read", lambda p: 44, "bad answer: int"),
    "coroutine": ("read", lambda p: _coroutine(), "bad answer: coroutine"),
    "iterator raises": ("list", lambda p: _BrokenIterator(), "RuntimeError: the iterator broke"),
    "buffer raises": ("read", lambda p: _BrokenBuffer(b"x"), "BufferError: no buffer today"),
    "slash": (
        "list",
        lambda p: [("a/b", "file")],
        "bad answer: list invalid entry ('a/b', 'file')",
    ),
    "NUL": (
        "list",
        lambda p: [("a\0", "file")],
        "bad answer: list invalid entry ('a\\x00', 'file')",
    ),
    "dotdot": ("list", lambda p: [("..", "dir")], "bad answer: list invalid entry ('..', 'dir')"),
    "surrogate": (
        "list",
        lambda p: [("\udcff", "file")],
        "bad answer: list entry has lone surrogate",
    ),
    "256 bytes": ("list", lambda p: [("x" * 256, "file")], "bad answer: list entry name too long"),
    "duplicate": (
        "list",
        lambda p: [("x", "file"), ("x", "dir")],
        "bad answer: list invalid entry ('x', 'dir')",
    ),
    "link": ("list", lambda p: [("x", "link")], "bad answer: list invalid entry ('x', 'link')"),
    "not a pair": ("list", lambda p: [("x",)], "bad answer: list entry must be (name, kind)"),
    "size True": ("stat", lambda p: Stat("file", True), "bad answer: Stat"),
    "size negative": ("stat", lambda p: Stat("file", -1), "bad answer: Stat"),
    "kind": ("stat", lambda p: Stat("fifo"), "bad answer: Stat"),
    "root a file": ("stat", lambda p: Stat("file"), "bad answer: the root is a file"),
    "class raises (read)": ("read", lambda p: _Masked(), "bad answer: _Masked"),
    "class raises (stat)": ("stat", lambda p: _Masked(), "bad answer: _Masked"),
    "class raises (list)": ("list", lambda p: _Masked(), "bad answer: _Masked"),
    "item class raises": (
        "list",
        lambda p: [_Masked()],
        "bad answer: list entry must be (name, kind)",
    ),
    "fake Errno 0": ("list", lambda p: _FakeErrno(0), "bad answer: _FakeErrno"),
    "fake Errno past i32": ("stat", lambda p: _FakeErrno(2**32 + 8), "bad answer: _FakeErrno"),
    "nameless": ("read", _raising(_Nameless("x")), "_Nameless: x"),
    "hostile text": ("read", _raising(_TextRaises()), "_TextRaises"),
    "past the bound": ("read", _past_the_bound, ""),
}

ASK_EACH = r"""
import json, os, sys
out = {}
for i, (name, method) in enumerate(json.loads(sys.argv[1])):
    base = f"/c{i}"
    try:
        if name == "root a file":
            os.stat(base)
        elif method == "stat":
            os.stat(base + "/x")
        elif method == "list":
            os.listdir(base)
        else:
            open(base + "/x", "rb").read()
        out[name] = "answered"
    except OSError as e:
        out[name] = e.errno
print(json.dumps(out))
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_each_wrong_answer_from_a_provider_is_an_error_and_a_fault() -> None:
    """Each wrong answer a mount provider can give (it raises, answers with the wrong type, names
    an entry that could climb or collide, gives a Stat with a lie in it, or answers with an
    object whose class or name raises when read) is EIO to the program and a fault, with the
    file call, the path in the sandbox and a readable reason that begins with the provider's
    method, to the caller; an answer past the size bound is EFBIG and no fault. The program
    runs on to exit 0, says nothing on stderr, and nothing is warned of (not even a coroutine
    never awaited)."""
    names = list(WRONG_ANSWERS)
    providers = [_Faulty(WRONG_ANSWERS[n][0], WRONG_ANSWERS[n][1]) for n in names]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        done = wasiverse.run(
            "python",
            ["-c", ASK_EACH, json.dumps([[n, WRONG_ANSWERS[n][0]] for n in names])],
            mounts=[Mount(p, f"/c{i}") for i, p in enumerate(providers)],
            max_memory_bytes=256 << 20,
        )
        gc.collect()
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done.stderr[-1500:]
    want = dict.fromkeys(names, EIO)
    want["past the bound"] = EFBIG
    assert json.loads(done.stdout) == want
    faults = [(f.method, f.path, f.error) for f in done.files.faults]
    expected = []
    file_call = {"read": "open", "stat": "stat_path", "list": "readdir_page"}
    for i, name in enumerate(names[:-1]):
        method, _, error = WRONG_ANSWERS[name]
        path = f"/c{i}" if method == "list" or name == "root a file" else f"/c{i}/x"
        expected.append((file_call[method], path, f"{method}: {error}"))
    assert faults == expected
    assert [str(w.message) for w in caught] == []


# What a method of a provider by handle returns that no program can be given, and the fault.
WRONG_BY_HANDLE: dict[str, tuple[str, Any, str]] = {
    "name off the disk": (
        "readdir_page",
        ([("caf\udce9", "file")], None),
        "returned the name 'caf\\udce9', which is not valid Unicode",
    ),
    "name of bytes": (
        "readdir_page",
        ([(b"x", "file")], None),
        "returned an entry of (bytes, str), where it returns (entries, cursor)",
    ),
    "kind of an int": (
        "readdir_page",
        ([("x", 4)], None),
        "returned an entry of (str, int), where it returns (entries, cursor)",
    ),
    "cursor of an int": (
        "readdir_page",
        ([("x", "file")], 7),
        "returned int as the cursor, where it returns (entries, cursor)",
    ),
    "cursor off the disk": (
        "readdir_page",
        ([("x", "file")], "\udce9"),
        "returned text that is not valid Unicode as the cursor",
    ),
    "target off the disk": (
        "readlink",
        "\udce9",
        "returned the target '\\udce9', which is not valid Unicode",
    ),
    "handle below 0": (
        "open",
        (-5, Stat("file")),
        "returned the handle -5, where a handle is from 0 to 2**64 - 1",
    ),
    "handle past 64 bits": (
        "open",
        (2**64, Stat("file")),
        "returned the handle 18446744073709551616, where a handle is from 0 to 2**64 - 1",
    ),
}


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("how", ["run", "run_async", "session"])
@pytest.mark.parametrize("name", WRONG_BY_HANDLE)
def test_an_answer_by_handle_that_no_program_can_be_given_is_an_error_and_a_fault(
    name: str, how: str
) -> None:
    """The program sees EIO and goes on, and the caller is told what came. An open's file is
    closed by the handle the provider gave, whatever it was, and is told to keep nothing."""
    method, answer, error = WRONG_BY_HANDLE[name]
    source = StagingHandles("")
    closed: list[tuple[int, bool]] = []
    opens, close = source.open, source.close

    def answers(*args: Any, **how: Any) -> Any:
        return opens(*args, **how) if method == "open" and args[0] == "/" else answer

    def logged(handle: int, *, commit: bool = True) -> None:
        closed.append((handle, commit))
        close(handle, commit=commit)

    setattr(source, method, answers)
    source.close = logged  # type: ignore[method-assign]
    ask, asks_open = (
        {"readdir_page": "os.listdir('/w')", "readlink": "os.readlink('/w/x')"},
        "open('/w/x')",
    )
    code = (
        f"import os\ntry: {ask.get(method) or asks_open}\n"
        "except OSError as e: print(e.errno)\nprint('on')"
    )
    mounts = [Mount(source, "/w")]
    if how == "run":
        done = wasiverse.run("python", ["-c", code], mounts=mounts)
    elif how == "run_async":
        done = asyncio.run(wasiverse.run_async("python", ["-c", code], mounts=mounts))
    else:
        done = wasiverse.open_session("python", mounts=mounts).run(code)
    assert done.stdout == b"%d\non\n" % EIO, done
    [fault] = done.files.faults
    assert fault.method == method and fault.error.startswith(f"{method}: {error}"), fault
    if method == "open":
        assert [c for c in closed if c[0] == answer[0]] == [(answer[0], False)]


class _ErrnoProperty(OSError):
    """An OSError whose errno is a property that records being read."""

    read_by: list[str] = []

    @property
    def errno(self) -> int:  # type: ignore[override]
        self.read_by.append("errno")
        return errno.ENOENT


class _MaskedOSError(OSError):
    read_by: list[str] = []

    @property
    def __class__(self) -> type:  # type: ignore[override]
        self.read_by.append("class")
        return FileNotFoundError


class _MaskedError(Exception):
    read_by: list[str] = []

    @property
    def __class__(self) -> type:  # type: ignore[override]
        self.read_by.append("class")
        return FileNotFoundError


class _AlwaysEqual(int):
    def __eq__(self, other: object) -> bool:
        return True

    def __hash__(self) -> int:
        return hash(errno.ENOENT)


def _errno_set_later(value: Any) -> OSError:
    error = OSError("x")
    error.errno = value
    return error


# Each exception a provider raises, the errno the program sees, and the fault the caller is told
# of, or None where the exception is an answer and no fault.
RAISED: list[tuple[str, Callable[[], BaseException], int, str | None]] = [
    ("EINTR", lambda: InterruptedError(errno.EINTR, "x"), EIO, "InterruptedError: [Errno 4] x"),
    ("EAGAIN", lambda: BlockingIOError(errno.EAGAIN, "x"), EIO, "BlockingIOError: "),
    ("EBADF", lambda: OSError(errno.EBADF, "x"), EBADF, None),
    ("EFAULT", lambda: OSError(errno.EFAULT, "x"), EIO, "OSError: [Errno 14] x"),
    ("ELOOP", lambda: OSError(errno.ELOOP, "x"), ELOOP, None),
    ("0", lambda: OSError(0, "x"), EIO, "OSError: [Errno 0] x"),
    ("99999", lambda: OSError(99999, "x"), EIO, "OSError: [Errno 99999] x"),
    ("2**70", lambda: _errno_set_later(2**70), EIO, "OSError: x"),
    ("True", lambda: _errno_set_later(True), EIO, "OSError: x"),
    ("equal to all", lambda: _errno_set_later(_AlwaysEqual(errno.ENOENT)), EIO, "OSError: x"),
    ("errno property", lambda: _ErrnoProperty(errno.EINTR, "x"), EIO, "_ErrnoProperty: "),
    ("masked OSError", lambda: _MaskedOSError("x"), EIO, "_MaskedOSError: x"),
    ("masked Exception", lambda: _MaskedError("x"), EIO, "_MaskedError: x"),
    ("ValueError", lambda: ValueError("x"), EIO, "ValueError: x"),
    ("ENOENT set later", lambda: _errno_set_later(errno.ENOENT), ENOENT, None),
    ("FileNotFoundError", lambda: FileNotFoundError(errno.ENOENT, "x"), ENOENT, None),
    ("PermissionError", lambda: PermissionError(errno.EACCES, "x"), EACCES, None),
    ("ENOSPC", lambda: OSError(errno.ENOSPC, "x"), ENOSPC, None),
]

READ_EACH = r"""
import json, sys
out = {}
for i, name in enumerate(json.loads(sys.argv[1])):
    try:
        with open(f"/c{i}/x", "rb") as f:
            f.read()
        out[name] = "answered"
    except OSError as e:
        out[name] = e.errno
print(json.dumps(out))
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_an_os_error_a_provider_raises_maps_to_its_errno_or_to_eio() -> None:
    """A provider's OSError with an errno `Errno` names (ENOENT, EACCES, ENOSPC, EBADF, ELOOP) is
    that errno to the program and no fault. Every other one (an errno that would make a program
    retry, one out of range, one that is not a plain int, one behind a property, or an exception
    that lies about its class) is EIO and a fault. Each read asks the provider once,
    and no property of the exception is run."""
    for cls in (_ErrnoProperty, _MaskedOSError, _MaskedError):
        cls.read_by.clear()

    def raising(make: Callable[[], BaseException]) -> Callable[[str], Any]:
        def answer(path: str) -> Any:
            raise make()

        return answer

    providers = [_Faulty("read", raising(make)) for _, make, _, _ in RAISED]
    done = wasiverse.run(
        "python",
        ["-c", READ_EACH, json.dumps([name for name, *_ in RAISED])],
        mounts=[Mount(p, f"/c{i}") for i, p in enumerate(providers)],
        max_file_calls=40,
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done.stderr[-1500:]
    assert json.loads(done.stdout) == {name: seen for name, _, seen, _ in RAISED}
    assert [p.calls["read"] for p in providers] == [1] * len(RAISED)
    faults = [f.error for f in done.files.faults]
    expected = [fault for *_, fault in RAISED if fault is not None]
    assert len(faults) == len(expected), faults
    for got, want in zip(faults, expected, strict=True):
        assert got.startswith(f"read: {want}"), (got, want)
    assert _ErrnoProperty.read_by == _MaskedOSError.read_by == _MaskedError.read_by == []


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("error", [SystemExit, KeyboardInterrupt])
def test_a_provider_that_raises_to_stop_stops_the_caller(error: type[BaseException]) -> None:
    """SystemExit or KeyboardInterrupt from a provider is raised from `run`, and the next run
    is unharmed."""
    with pytest.raises(error):
        wasiverse.run(
            "python",
            ["-c", "open('/w/x').read()"],
            mounts=[Mount(_Faulty("read", _raising(error())), "/w")],
        )
    assert wasiverse.run("python", ["-c", "print('next')"]).stdout == b"next\n"


# Wrong answers from the write half, each given at each point a write reaches the provider: when a
# file is opened for writing, when a written file is closed, at a call that is not a write, and
# for a file still open when the program exits. A coroutine in a run that blocks never ran, so
# the change was not made. A value that is neither None nor an `Errno` is no answer either,
# whatever the method did, so the program is never told of a change that may not have been made.
# Its reason says the change may stand all the same, and what to return.
NOT_NOTHING = (
    "The program got EIO, but the change may stand. Return None or an Errno, not what the last "
    "call gave."
)
WRONG_WRITE_ANSWERS: dict[str, tuple[Callable[[], Any], str]] = {
    "a coroutine": (lambda: _coroutine(), "bad answer: coroutine"),
    "a nameless exception": (lambda: _raising(_Nameless("x"))(), "_Nameless: x"),
    "a fake Errno 0": (lambda: _FakeErrno(0), f"returned _FakeErrno. {NOT_NOTHING}"),
    "a fake Errno past i32": (
        lambda: _FakeErrno(2**32 + 8),
        f"returned _FakeErrno. {NOT_NOTHING}",
    ),
    "0": (lambda: 0, f"returned int. {NOT_NOTHING}"),
    "a str": (lambda: "ok", f"returned str. {NOT_NOTHING}"),
    "True": (lambda: True, f"returned bool. {NOT_NOTHING}"),
}

WRITE_EACH = r"""
import json, os, sys
out = {}
for i in range(int(sys.argv[1])):
    try:
        open(f"/w/open{i}", "w")
        out[f"open{i}"] = "answered"
    except OSError as e:
        out[f"open{i}"] = e.errno
    f = open(f"/w/close{i}", "w")
    f.write("x")
    try:
        f.close()
        out[f"close{i}"] = "answered"
    except OSError as e:
        out[f"close{i}"] = e.errno
    try:
        os.mkdir(f"/w/call{i}")
        out[f"call{i}"] = "answered"
    except OSError as e:
        out[f"call{i}"] = e.errno
    fd = os.open(f"/w/exit{i}", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    os.write(fd, b"x")
print(json.dumps(out))
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_each_wrong_answer_to_a_write_is_an_error_a_refusal_and_a_fault() -> None:
    """A wrong answer from a writable provider is EIO where the program can see it (at open, at
    close, at the call), and for every point, the exit too, a RefusedWrite with cause "fault" and
    a fault with a readable reason that begins with the provider's method, each named by the
    file call that failed. Nothing is warned of."""
    provider = MemoryProvider({})
    names = list(WRONG_WRITE_ANSWERS)
    for i, name in enumerate(names):
        make = WRONG_WRITE_ANSWERS[name][0]

        def always(path: str, data: bytes = b"", make: Callable[[], Any] = make) -> Any:
            return make()

        def with_content(path: str, data: bytes = b"", make: Callable[[], Any] = make) -> Any:
            return make() if data else None

        provider.answers[("write", f"/open{i}")] = always
        provider.answers[("write", f"/close{i}")] = with_content
        provider.answers[("write", f"/exit{i}")] = with_content
        provider.answers[("mkdir", f"/call{i}")] = always
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        done = wasiverse.run(
            "python",
            ["-c", WRITE_EACH, str(len(names))],
            mounts=[Mount(provider, "/w", writable=True)],
        )
        gc.collect()
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done.stderr[-1500:]
    out = json.loads(done.stdout)
    assert out == dict.fromkeys(out, EIO) and len(out) == 3 * len(names), out
    refused = sorted(
        (r.paths[0], r.method, r.errno, r.at, r.cause, r.mount) for r in done.files.refused
    )
    want = []
    for i in range(len(names)):
        want += [
            (f"/w/open{i}", "open", Errno.EIO, "call", "fault", "/w"),
            (f"/w/close{i}", "close", Errno.EIO, "close", "fault", "/w"),
            (f"/w/call{i}", "mkdir", Errno.EIO, "call", "fault", "/w"),
            (f"/w/exit{i}", "close", Errno.EIO, "end", "fault", "/w"),
        ]
    assert refused == sorted(want)
    assert all(isinstance(r, RefusedWrite) for r in done.files.refused)
    faults = {(f.method, f.path): f.error for f in done.files.faults}
    for i, name in enumerate(names):
        error = WRONG_WRITE_ANSWERS[name][1]
        for file_call, path, method in (
            ("open", "open", "write"),
            ("close", "close", "write"),
            ("mkdir", "call", "mkdir"),
            ("close", "exit", "write"),
        ):
            got = faults.get((file_call, f"/w/{path}{i}"))
            assert got == f"{method}: {error}", (name, path, faults)
    assert len(faults) == 4 * len(names)
    assert [str(w.message) for w in caught] == []


# Two files opened for writing and written, then left open at an ending.
DIRTY = (
    "import _host, os\n"
    "fds = [os.open(f'/w/{n}.txt', os.O_WRONLY | os.O_CREAT) for n in (1, 2)]\n"
    "for fd in fds:\n"
    "    os.write(fd, b'dirty')\n"
)
CREATES_ONLY = [("write", "/1.txt", b""), ("write", "/2.txt", b"")]


@pytest.mark.usefixtures("artifacts_ready")
def test_a_cancelled_task_writes_back_nothing_it_left_open() -> None:
    """A run whose asyncio task is cancelled writes back none of the files it had open: the
    provider saw their creation and nothing else."""
    provider = MemoryProvider({})
    host_called = threading.Event()

    async def main() -> None:
        task = asyncio.ensure_future(
            wasiverse.run_async(
                "python",
                ["-c", DIRTY + "_host.call(b'x')\nimport time\ntime.sleep(100)\n"],
                mounts=[Mount(provider, "/w", writable=True)],
                on_host_call=lambda frame: host_called.set() or b"",
            )
        )
        while not host_called.is_set():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert provider.log == CREATES_ONLY


@pytest.mark.usefixtures("artifacts_ready")
def test_a_host_that_raises_to_stop_writes_back_nothing() -> None:
    """KeyboardInterrupt from the host function, or from the provider while it writes back the
    first file, is raised from `run`, and nothing more is written: the second file is never
    written back."""
    provider = MemoryProvider({})

    def interrupts(frame: bytes) -> bytes:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        wasiverse.run(
            "python",
            ["-c", DIRTY + "_host.call(b'stop')\n"],
            mounts=[Mount(provider, "/w", writable=True)],
            on_host_call=interrupts,
        )
    assert provider.log == CREATES_ONLY
    provider = MemoryProvider({})

    def stop_at_first(path: str, data: bytes) -> None:
        provider.tree[path] = bytes(data)
        if data:
            raise KeyboardInterrupt

    provider.answers[("write", "/1.txt")] = stop_at_first
    with pytest.raises(KeyboardInterrupt):
        wasiverse.run("python", ["-c", DIRTY], mounts=[Mount(provider, "/w", writable=True)])
    assert provider.log == [*CREATES_ONLY, ("write", "/1.txt", b"dirty")]


UNBOUNDED_DOOR = r"""
import struct, sys
import wasiverse
from tests.test_host_door_and_provider_faults import door_module
done = wasiverse.run_wasm(door_module(16, 3, "always"), on_host_call=lambda r: b"cba")
print(done.exit_code, done.stopped, struct.unpack("<4i", done.stdout))
"""


def test_an_unbounded_nested_door_call_leaves_the_process_running() -> None:
    """An allocator that calls the door every time it runs would nest without end if the inner
    call were answered. In a child process, so that a crash is the child's: the child ends
    normally, the outer call answered and the inner refused."""
    out = run_child(UNBOUNDED_DOOR, timeout=120)
    assert out.returncode == 0, (out.returncode, out.stderr[-1500:])
    assert out.stdout.strip().splitlines()[-1] == "0 None (0, 3, 3, -2)", out.stdout
