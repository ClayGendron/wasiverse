"""Public data types, protocols, enums, and exceptions for wasiverse.

These are what a caller passes and gets back. The package has no Python dependency at run
time.
"""

from __future__ import annotations

import asyncio
import collections
import enum
import inspect
import json
import math
import operator
import os
import re
import types
from collections.abc import AsyncIterator, Awaitable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, overload

from wasiverse.tools import ToolRecord

_UNSET: Any = object()

# The words that say how a run, a session, and a write ended, as the core's `as_str` gives them.
# A type checker reads the words; a trap's text, or the line of a session whose working
# directory could not be entered, is any other `str`.

# Why the program was stopped: one of these words, or a trap's text.
StopReason = (
    Literal[
        "timeout",
        "out of fuel",
        "out of file calls",
        "cancelled",
        "memory limit exceeded",
        "uncaught exception",
    ]
    | str
)

# Why a session ended: one of these words, a `StopReason` of the turn that ended it, or the line
# of a first turn that could not enter the working directory.
SessionEnd = (
    Literal["closed", "idle", "lifetime", "quit", "exit", "error", "forked", "snapshot error"]
    | StopReason
)

# How the program's own shutdown went once its session ended.
ShutdownOutcome = Literal["finished", "stopped", "skipped"]

# Where a write was refused.
RefusedAt = Literal["call", "close", "sync", "end"]

# Why a write was refused.
RefusedCause = Literal["read-only", "denied", "fault", "limit", "stopped"]


def _default_async_workers() -> int:
    return min(8, os.cpu_count() or 1)


class NotDownloaded(RuntimeError):
    """The program is in the catalog and its files are not in the store, or do not match
    their pins."""


class DownloadFailed(RuntimeError):
    """A download could not fetch a program's file, or could not write it where it goes. A file
    that arrives and does not match its pin is `NotDownloaded`."""


class UnknownProgram(ValueError):
    """The name is not in the catalog."""


class NotSupported(ValueError):
    """The program has no sessions, snapshots, tools or package listing."""


class PoolExhausted(RuntimeError):
    """Every instance of a pooling `Wasiverse` is in use: the run did not start."""


class SessionEnded(RuntimeError):
    """Raised when a session operation is attempted after the session has ended."""

    def __init__(self, reason: SessionEnd) -> None:
        self.reason: SessionEnd = reason
        super().__init__(f"the session has ended: {reason}")


class SessionBusy(RuntimeError):
    """Raised when a turn or a snapshot is asked for while the session does something else: a
    turn runs in it, a step of that turn is under way, or a snapshot of it is being made."""


class SnapshotFailed(RuntimeError):
    """Raised when making a snapshot fails."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "error",
        completed: Completed | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.completed = completed


class SnapshotMismatch(ValueError):
    """Raised when a snapshot is corrupt, incompatible with the runtime set, or unsafe."""


class Errno(enum.IntEnum):
    """Closed set of WASI preview1 errno values a mount provider may return."""

    EACCES = 2
    EBADF = 8
    EBUSY = 10
    ECANCELED = 11
    EDQUOT = 19
    EEXIST = 20
    EFBIG = 22
    EINVAL = 28
    EIO = 29
    EISDIR = 31
    ELOOP = 32
    ENAMETOOLONG = 37
    ENOENT = 44
    ENOSPC = 51
    ENOSYS = 52
    ENOTDIR = 54
    ENOTEMPTY = 55
    ENOTSUP = 58
    EPERM = 63
    EROFS = 69
    ESTALE = 72
    ETIMEDOUT = 73
    EXDEV = 75


@dataclass(frozen=True)
class Stat:
    """Metadata returned by a mount provider's `stat` operation."""

    kind: str
    size: int = 0
    mtime_ns: int = 0


class FileProvider(Protocol):
    """Read-only path-based virtual filesystem provider protocol."""

    def stat(self, path: str) -> Any: ...
    def list(self, path: str) -> Any: ...
    def read(self, path: str) -> Any: ...


# What a method that changes files returns: nothing, or the `Errno` it failed with, at once or
# when awaited. Any other value is the provider's fault when it runs, so a type checker refuses
# it too, such as the count `Path.write_bytes` returns.
_Changed = Errno | None | Awaitable[Errno | None]


class WritableFileProvider(FileProvider, Protocol):
    """Writable path-based virtual filesystem provider protocol. Each method that changes files
    returns `None`, or an `Errno`."""

    def write(self, path: str, data: bytes) -> _Changed: ...
    def mkdir(self, path: str) -> _Changed: ...
    def remove(self, path: str) -> _Changed: ...
    def rmdir(self, path: str) -> _Changed: ...
    def rename(self, old_path: str, new_path: str) -> _Changed: ...


class HandleFileProvider(Protocol):
    """Handle-based virtual filesystem provider protocol (9 handle ops + 5 path ops + optional).
    A method that changes files, or an open file's state, returns `None` or an `Errno`, and
    `write` returns the count of bytes it wrote, an `int` from 0 to the bytes it was given. A
    `bool` is an `int` to a type checker, but no count, and is the provider's fault. `open`
    returns an `(int, Stat)` pair, and `readdir_page` a pair of its entries, each a `(name,
    kind)` pair, and the next cursor."""

    def open(
        self,
        path: str,
        *,
        folder_only: bool,
        follow_symlinks: bool,
        create: bool,
        exclusive: bool,
        truncate: bool,
        access: str,
        append: bool,
    ) -> Any: ...
    def read_at(self, handle: int, offset: int, max_bytes: int) -> Any: ...
    def write(
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int | Errno | Awaitable[int | Errno]: ...
    def set_size(self, handle: int, size: int) -> _Changed: ...
    def set_flags(
        self, handle: int, *, append: bool = False, nonblock: bool = False
    ) -> _Changed: ...
    def stat_handle(self, handle: int) -> Any: ...
    def sync(self, handle: int, *, data_only: bool = False) -> _Changed: ...
    def close(self, handle: int, *, commit: bool = True) -> _Changed: ...
    def readdir_page(
        self, handle: int, cursor: str | None = None, max_entries: int = 256
    ) -> Any: ...
    def stat_path(self, path: str, *, follow_symlinks: bool = True) -> Any: ...
    def mkdir(self, path: str) -> _Changed: ...
    def remove(self, path: str) -> _Changed: ...
    def rmdir(self, path: str) -> _Changed: ...
    def rename(self, old_path: str, new_path: str) -> _Changed: ...


class MemorySource:
    """Files a mount holds in memory. `files` maps each path within the mount to its bytes, or
    to text, kept as UTF-8, and `dirs` names empty folders. A path may begin with one `/`, and a
    folder may end with one. A name the mount would lose is refused here, with `ValueError`: an
    empty one, one with an empty, `.`, or `..` part, a file's that ends in `/`, one with a NUL, a
    backslash, or a colon, one with a part longer than a program can open, one with a lone
    surrogate, two that name one file, and a file that another name makes a folder. Text with a
    lone surrogate, which UTF-8 cannot hold, is refused too.
    A name whose whole path is longer than a program can open is refused when a run or a
    session starts with it mounted.
    The source copies what it is given, so a change to it after never reaches a mount. A
    writable mount keeps the program's writes for the run or the session alone."""

    __slots__ = ("_dirs", "_files")

    def __init__(
        self, files: Mapping[str, bytes | bytearray | memoryview | str], dirs: Iterable[str] = ()
    ) -> None:
        if not isinstance(files, Mapping):
            raise TypeError(
                f"a MemorySource's files must be a mapping of paths to bytes or text, not "
                f"{type(files).__name__}"
            )
        kept: dict[str, bytes] = {}
        keys: dict[str, str] = {}
        for path, data in files.items():
            if not isinstance(path, str):
                raise TypeError(f"a MemorySource's path must be a str, not {type(path).__name__}")
            if isinstance(data, str):
                try:
                    held = data.encode("utf-8")
                except UnicodeEncodeError:
                    raise ValueError(
                        f"a MemorySource's file {_quoted(path)} is text with "
                        f"{_not_text(data, 'which UTF-8 cannot hold')}"
                    ) from None
            elif isinstance(data, (bytes, bytearray, memoryview)):
                try:
                    held = bytes(data)
                except ValueError:
                    raise ValueError(
                        f"a MemorySource's file {_quoted(path)} is a memoryview that was released"
                    ) from None
            else:
                raise TypeError(
                    f"a MemorySource's file {_quoted(path)} must be bytes or text, not "
                    f"{type(data).__name__}"
                )
            name = _memory_name(path, folder=False)
            if name in keys:
                raise ValueError(
                    f"a MemorySource's file {_quoted(path)} names the same file as "
                    f"{_quoted(keys[name])}"
                )
            keys[name] = path
            kept[name] = held
        if isinstance(dirs, (str, bytes)) or not isinstance(dirs, Iterable):
            raise TypeError(f"a MemorySource's dirs must be paths, not {type(dirs).__name__}")
        folders: dict[str, str] = {}
        for d in tuple(dirs):
            if not isinstance(d, str):
                raise TypeError(f"a MemorySource's folder must be a str, not {type(d).__name__}")
            folders.setdefault(_memory_name(d, folder=True), d)
        # A folder named twice loses nothing, but a file that is also a folder loses its bytes.
        made_folders: dict[str, str] = {}
        for name, key in [*keys.items(), *folders.items()]:
            parts = name.split("/")
            for n in range(1, len(parts)):
                made_folders.setdefault("/".join(parts[:n]), key)
        for name, key in keys.items():
            by = folders.get(name, made_folders.get(name))
            if by is not None:
                raise ValueError(
                    f"a MemorySource's file {_quoted(key)} is also a folder, by {_quoted(by)}"
                )
        self._files = types.MappingProxyType(kept)
        self._dirs = tuple(folders)

    @property
    def files(self) -> Mapping[str, bytes]:
        """Each file's path within the mount, with no leading `/`, and its bytes."""
        return self._files

    @property
    def dirs(self) -> tuple[str, ...]:
        """The empty folders, by path within the mount, with no leading or trailing `/`."""
        return self._dirs

    def __repr__(self) -> str:
        return f"MemorySource({len(self._files)} files, {len(self._dirs)} folders)"


# A surrogate that JSON's text kept as it is, which can only be a lone one.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _not_text(text: str, lone: str) -> str:
    """What the first surrogate in `text` is, for a refusal: a pair Python kept as two, a byte
    that `os.fsdecode` or `surrogateescape` kept as one, or a lone one, of which `lone` is said."""
    at = _LONE_SURROGATE.search(text)
    first, second = (text[at.start()], text[at.end() : at.end() + 1]) if at else ("", "")
    if "\ud800" <= first <= "\udbff" and "\udc00" <= second <= "\udfff":
        return "a surrogate pair, where text holds the one character it stands for"
    if "\udc80" <= first <= "\udcff":
        return f"the byte 0x{ord(first) - 0xDC00:02x}, which is not UTF-8"
    return f"a lone surrogate, {lone}"


def _quoted(name: str) -> str:
    """A name as a memory source's refusals give it, the same in each library: as JSON spells
    it, with a lone surrogate escaped, so the words can be printed."""
    spelt = json.dumps(name, ensure_ascii=False)
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", spelt)


def _memory_name(key: str, *, folder: bool) -> str:
    """A memory source's name for `key`, without its one leading `/`, or a folder's one trailing
    `/`; refused when the mount could not serve a file or folder by it. A program cannot reach
    a name with a NUL or a backslash, or with a part longer than the engine opens, and a colon is
    refused as a served mount refuses it."""
    kind = "folder" if folder else "file"
    name = key[1:] if key.startswith("/") else key
    if folder and name.endswith("/"):
        name = name[:-1]
    reason = None
    if _LONE_SURROGATE.search(name):
        reason = f"holds {_not_text(name, 'which is not text')}"
    elif not name:
        reason = "is empty"
    elif not folder and name.endswith("/"):
        reason = "ends in a slash, which names a folder"
    elif any(c in name for c in "\0\\:"):
        reason = "holds a NUL, a backslash, or a colon"
    elif "" in name.split("/"):
        reason = "has an empty part"
    elif any(part in (".", "..") for part in name.split("/")):
        reason = 'has a "." or ".." part'
    else:
        # The process module imports this one, so it is imported when a name is first checked.
        from wasiverse._process import process

        most = process().load_native().MAX_NAME_BYTES
        long = next((n for n in map(len, name.encode("utf-8").split(b"/")) if n > most), None)
        if long is not None:
            reason = f"has a part of {long} bytes, more than the {most} a part may hold"
    if reason is not None:
        raise ValueError(f"a MemorySource's {kind} {_quoted(key)} {reason}")
    return name


@dataclass(frozen=True)
class Grant:
    """A folder of the host, `host_path`, that a program sees at `sandbox_path`; read-only unless
    `writable=True`."""

    host_path: str | os.PathLike[str]
    sandbox_path: str
    writable: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class Mount:
    """A folder a program sees at `sandbox_path`, whose files `source` serves.

    A source is a `MemorySource`, or the caller's code, which answers by path (`FileProvider`,
    or `WritableFileProvider` for a writable mount) or by open handle (`HandleFileProvider`):
    one with a `read_at` method is taken as the latter."""

    source: MemorySource | FileProvider | HandleFileProvider
    sandbox_path: str
    writable: bool = field(default=False, kw_only=True)

    # A mount that may be writable takes a path provider as a `WritableFileProvider`, so a type
    # checker holds each method that changes files to its answer in the call that makes the
    # mount, as the adapter does when it runs: a write that returns the count
    # `Path.write_bytes` gives is refused here.
    @overload
    def __init__(
        self,
        source: MemorySource | WritableFileProvider | HandleFileProvider,
        sandbox_path: str,
        *,
        writable: Literal[True],
    ) -> None: ...
    @overload
    def __init__(
        self,
        source: MemorySource | FileProvider | HandleFileProvider,
        sandbox_path: str,
        *,
        writable: Literal[False] = False,
    ) -> None: ...
    @overload
    def __init__(
        self,
        source: MemorySource | WritableFileProvider | HandleFileProvider,
        sandbox_path: str,
        *,
        writable: bool,
    ) -> None: ...
    def __init__(
        self,
        source: MemorySource | FileProvider | HandleFileProvider,
        sandbox_path: str,
        *,
        writable: bool = False,
    ) -> None:
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "sandbox_path", sandbox_path)
        object.__setattr__(self, "writable", writable)

    @property
    def kind(self) -> Literal["memory", "paths", "handles"]:
        """What the source serves: `"memory"` for files held in memory, `"handles"` for code
        that answers by open handle, and `"paths"` for code that answers by path."""
        if isinstance(self.source, MemorySource):
            return "memory"
        return "handles" if self._serves_handles else "paths"

    @property
    def _serves_handles(self) -> bool:
        """Whether the source is code that answers by open handle rather than by path."""
        if isinstance(self.source, MemorySource):
            return False
        return callable(getattr(self.source, "read_at", None))

    @property
    def _held_in_memory(self) -> bool:
        """Whether the engine serves the source's files itself, with no code of the caller's."""
        return isinstance(self.source, MemorySource)


@dataclass(frozen=True)
class FileFault:
    """One file call that your code answered wrongly: `method` is the file call, `path` the path
    in the sandbox, and `error` the reason. For a mount served by path, the reason begins with
    the name of the provider's method that failed."""

    method: str
    path: str
    error: str


@dataclass(frozen=True)
class RefusedWrite:
    """One write that did not reach its folder. `mount` is the mount's or grant's path in the
    sandbox, `method` the file call, and `paths` the paths in the sandbox. `at` is where it was
    refused: at the `"call"`, a `"close"`, a `"sync"`, or the `"end"` of the run or the turn.
    `cause` is `"read-only"`, `"denied"` by the folder, a `"fault"` of your code, a `"limit"`, or
    `"stopped"`, a write a stop threw away."""

    mount: str
    method: str
    paths: tuple[str, ...]
    errno: Errno
    at: RefusedAt
    cause: RefusedCause


@dataclass(frozen=True)
class FileRecord:
    """What a run's or a turn's file calls did. `calls` counts the file calls the program made to
    its root, grants, and mounts, by name, the calls `max_file_calls` limits. `faults` and
    `refused` keep the first 1,000 of each, and `refused_total` counts every refused write."""

    calls: Mapping[str, int] = field(default_factory=lambda: types.MappingProxyType({}))
    faults: tuple[FileFault, ...] = ()
    refused: tuple[RefusedWrite, ...] = ()
    refused_total: int = 0


@dataclass(frozen=True)
class OutputChunk:
    """One streamed piece of stdout or stderr delivered to `on_output`."""

    stream: str
    data: bytes
    truncated: bool = False


class OutputFeed:
    """Async iterator adapter passed as `on_output=` to `run_async` or `Session.run_async`."""

    def __init__(self) -> None:
        self._chunks: collections.deque[OutputChunk] = collections.deque()
        self._waiter: asyncio.Future[None] | None = None
        self._used = False
        self._ended = False

    def __call__(self, chunk: OutputChunk) -> None:
        self._chunks.append(chunk)
        self._wake()

    async def follow(self, task: asyncio.Future[Any]) -> AsyncIterator[OutputChunk]:
        while True:
            if self._chunks:
                yield self._chunks.popleft()
                continue
            if self._ended or task.done():
                return
            waiter = self._waiter = asyncio.get_running_loop().create_future()
            try:
                await asyncio.wait({waiter, task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                self._waiter = None
                waiter.cancel()

    def _claim(self) -> None:
        if self._used:
            raise TypeError("this OutputFeed has served a call already; a feed serves one call")
        self._used = True

    def _end(self) -> None:
        self._ended = True
        self._wake()

    def _wake(self) -> None:
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)


@dataclass(frozen=True, slots=True)
class Display:
    """One rich value or `display()` output captured from a program when `results=True`."""

    __hash__ = None  # type: ignore[assignment]  # unhashable dataclass with Mapping field

    data: Mapping[str, str | bytes]
    truncated: tuple[str, ...] = ()
    stdout_at: int = 0
    stderr_at: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", types.MappingProxyType(dict(self.data)))
        object.__setattr__(self, "truncated", tuple(self.truncated))


@dataclass(frozen=True)
class SnapshotOrigin:
    """Where a snapshot came from: the program that made it and the exact files it ran.

    `program` is the catalog name of that program; a start of any other program is refused by
    name. `wasm_sha256` is the SHA-256 of the WebAssembly file whose memory the snapshot holds,
    `library_sha256` that of the program's library file (empty when it has none), and
    `wasiverse_version` the version of the engine that made it."""

    code: str
    code_sha256: str
    code_fuel_used: int | None
    memory_bytes: int
    memory_sha256: str
    home: str
    sandbox_paths: tuple[str, ...]
    env_names: tuple[str, ...]
    wasm_sha256: str
    library_sha256: str
    wasiverse_version: str
    made_at: str
    made_from: str = "code"
    parent_memory_sha256: str | None = None
    program: str = "python"


@dataclass(frozen=True)
class Program:
    """One catalog program: its names, version, license and description, whether the store
    holds the files a run of it reads, and whether it has sessions, snapshots, tools and a
    package listing."""

    name: str
    aliases: tuple[str, ...]
    version: str
    license: str
    description: str
    downloaded: bool
    sessions: bool
    snapshots: bool
    tools: bool
    packages: bool


@dataclass(frozen=True)
class DownloadedFile:
    """One file `download()` placed in the store and checked against its pin: the program it
    belongs to, its role in that program, where it is, its SHA-256 and its size in bytes."""

    program: str
    role: str
    path: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class Determinism:
    """WASI-boundary determinism configuration for repeatable program replay."""

    seed: bytes | None = None
    realtime_start_ns: int | None = None
    monotonic_start_ns: int | None = None
    tick_per_call_ns: int = 0
    advance_on_poll_sleep: bool = False
    sort_readdir: bool = False
    normalize_filestat: bool = False
    canonicalize_nans: bool = False

    def __post_init__(self) -> None:
        if self.seed is not None:
            if not isinstance(self.seed, (bytes, bytearray)) or len(self.seed) != 32:
                raise ValueError("Determinism.seed must be exactly 32 bytes or None")
            object.__setattr__(self, "seed", bytes(self.seed))
        for name in ("realtime_start_ns", "monotonic_start_ns"):
            val = getattr(self, name)
            if val is not None and (type(val) is not int or val < 0):
                raise ValueError(f"Determinism.{name} must be a non-negative int or None")
        if type(self.tick_per_call_ns) is not int or self.tick_per_call_ns < 0:
            raise ValueError("Determinism.tick_per_call_ns must be a non-negative int")

    @classmethod
    def deterministic(cls, seed: bytes) -> Determinism:
        """Preset for deterministic replay, as wasiverse defines it: seeded random bytes,
        virtual clocks, sorted folders, fixed file times, and canonical NaNs."""
        from wasiverse._process import process

        if not isinstance(seed, (bytes, bytearray)) or len(seed) != 32:
            raise ValueError("Determinism.seed must be exactly 32 bytes or None")
        preset: dict[str, Any] = process().load_native().deterministic_preset(bytes(seed))
        return cls(**preset)


@dataclass(frozen=True)
class Completed:
    """Result of one sandboxed execution or session turn.

    `truncated` names each output stream cut to its limit. `displays_truncated` is true when a
    display was cut to fit, or refused, for want of room. `peak_memory_bytes` is the most memory
    the program held: its WebAssembly memories and tables at their largest, the same on every
    platform, or 0 when it did not start. A turn counts from the session's start."""

    exit_code: int | None
    stdout: bytes
    stderr: bytes
    stopped: StopReason | None
    fuel_used: int | None
    truncated: tuple[str, ...] = ()
    files: FileRecord = field(default_factory=FileRecord)
    tools: ToolRecord | None = None
    snapshot_memory_sha256: str | None = None
    value: Display | None = None
    displays: tuple[Display, ...] = ()
    displays_truncated: bool = False
    peak_memory_bytes: int = 0


# The most an unsigned 64-bit field holds, which is what a count or a size is sent as.
_MAX_COUNT = 2**64 - 1


def _check_count(
    name: str, value: Any, *, allow_none: bool = True, positive: bool = False
) -> int | None:
    """A count or a size: an int that an unsigned 64-bit field can hold, so not negative and not
    past its top. Whether zero or a large value below that is allowed is wasiverse's to
    say. A `positive` limit, which takes no zero, says so when it is given a negative value."""
    if value is None:
        if allow_none:
            return None
        raise TypeError(f"{name} must be an int, not None")
    if isinstance(value, bool):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    try:
        iv = operator.index(value)
    except TypeError:
        raise TypeError(f"{name} must be an int, not {type(value).__name__}") from None
    if iv < 0 and positive:
        raise ValueError(f"{name} must be positive, or None for no limit; got {iv}")
    if iv < 0:
        raise ValueError(f"{name} must be >= 0; got {iv}")
    if iv > _MAX_COUNT:
        raise ValueError(f"{name} must be at most {_MAX_COUNT}; got {iv}")
    return int(iv)


def _check_seconds(name: str, value: Any, *, allow_none: bool = True) -> float | None:
    """Seconds: a number that is finite and not negative, which no duration can hold otherwise.
    Whether zero is allowed is wasiverse's to say."""
    if value is None:
        if allow_none:
            return None
        raise TypeError(f"{name} must be a number, not None")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, not {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite; got {value!r}")
    if f < 0.0:
        raise ValueError(f"{name} must be >= 0; got {value}")
    return f


def _check_text(name: str, value: Any, *, refuse_nul: bool = True) -> str:
    """A `str` that UTF-8 can encode. A NUL is refused here only where wasiverse does not
    refuse it: `refuse_nul=False` leaves it to wasiverse."""
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, not {type(value).__name__}")
    if refuse_nul and "\x00" in value:
        raise ValueError(f"{name} must not contain NUL bytes")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError(f"{name} is not valid UTF-8: {e}") from None
    return str.__str__(value)


def _is_async_callable(fn: Any) -> bool:
    if inspect.iscoroutinefunction(fn):
        return True
    return inspect.iscoroutinefunction(type(fn).__call__)
