"""Mounts the caller serves: a path provider's staging adapter, a handle provider's dispatcher.

Handles both synchronous and `async def` Python providers seamlessly over `wasiverse-core`'s
18-operation handle-based `FsRequest` yield protocol. Catches `Exception` (never `BaseException`,
so `KeyboardInterrupt` and `SystemExit` propagate cleanly) and maps `OSError` by errno/class name
to WASI `Errno`. A provider that fails is answered as a fault with its reason, which the file
layer records in the run's `FileRecord`, as it records every library's.
"""

from __future__ import annotations

import errno as _host_errno
import hashlib
import inspect
from collections.abc import Generator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from wasiverse._types import Errno, Mount, Stat

if TYPE_CHECKING:
    from wasiverse._types import HandleFileProvider

# The methods `_PathMountAdapter` calls on a `Mount` provider: the first group on every mount, the
# second only on a writable one.
_READ_METHODS = ("stat", "list", "read")
_WRITE_METHODS = ("write", "mkdir", "remove", "rmdir", "rename")
_ALL_METHODS = (*_READ_METHODS, *_WRITE_METHODS)

_ERRNO_ALIASES = {"EOPNOTSUPP": "ENOTSUP"}
_HOST_ERRNO_MAP: dict[int, Errno] = {}
for _name, _member in [
    *((m.name, m) for m in Errno),
    *((alias, Errno[target]) for alias, target in _ERRNO_ALIASES.items()),
]:
    _host_num = getattr(_host_errno, _name, None)
    if type(_host_num) is int:
        _HOST_ERRNO_MAP.setdefault(_host_num, _member)

_OSERROR_SUBCLASS_MAP: tuple[tuple[type[OSError], Errno], ...] = (
    (FileNotFoundError, Errno.ENOENT),
    (FileExistsError, Errno.EEXIST),
    (IsADirectoryError, Errno.EISDIR),
    (NotADirectoryError, Errno.ENOTDIR),
    (PermissionError, Errno.EACCES),
    (TimeoutError, Errno.ETIMEDOUT),
)
_ERRNO_SLOT = OSError.__dict__["errno"]


def _oserror_to_errno(exc: BaseException) -> Errno | None:
    try:
        kind = type(exc)
        if not issubclass(kind, OSError):
            return None
        number = _ERRNO_SLOT.__get__(exc, kind)
        if number is None:
            for cls, code in _OSERROR_SUBCLASS_MAP:
                if issubclass(kind, cls):
                    return code
            return None
        if type(number) is int:
            return _HOST_ERRNO_MAP.get(number)
        return None
    except Exception:
        return None


def _described(exc: Exception) -> str:
    try:
        raw_name = type.__dict__["__name__"].__get__(type(exc))
        name = raw_name if type(raw_name) is str else "Exception"
    except BaseException:
        name = "Exception"
    try:
        raw_text = str(exc)
        if type(raw_text) is not str:
            return name[:200]
        lines = str.splitlines(str.strip(raw_text))
    except BaseException:
        return name[:200]
    return f"{name}: {lines[0]}"[:200] if lines else name[:200]


def _normalize_mount_path(path: str) -> str:
    stripped = path.strip("/")
    return "/" if not stripped else f"/{stripped}"


def _check_virtual_path(raw: str) -> str | None:
    # A provider may join the path onto a folder of its own. A drive or a stream, which a colon
    # spells on Windows, or a backslash, would take that join out of the folder, so none of
    # them reaches the provider, on any host.
    if "\\" in raw or ":" in raw or "\x00" in raw:
        return None
    return _normalize_mount_path(raw)


def _parent(path: str) -> str:
    """The folder that holds `path`, a path of the mount."""
    at = path.rfind("/")
    return "/" if at <= 0 else path[:at]


# A call that changes what a provider holds first checks what Linux checks, with the provider's
# `stat` and `list`, so a call Linux refuses reaches no method that changes anything. Each check
# yields the lookups it needs, `("stat", path)` or `("list", path)`, is sent each answer as
# `(value, errno)`, and returns the errno that refuses the call, or None.
_Lookups = Generator[tuple[str, str], tuple[Any, Errno | None], Errno | None]


def _parent_is_folder(path: str) -> _Lookups:
    """The folder that holds `path` is one: a missing one is ENOENT, and a file ENOTDIR."""
    parent = _parent(path)
    if parent == "/":
        return None
    st, err = yield ("stat", parent)
    if err is not None:
        return err
    return None if st["kind"] == "dir" else Errno.ENOTDIR


def _missing(path: str) -> _Lookups:
    """The answer for a path `stat` found missing: its folder's, or ENOENT."""
    err = yield from _parent_is_folder(path)
    return Errno.ENOENT if err is None else err


def _check_mkdir(path: str) -> _Lookups:
    _, err = yield ("stat", path)
    if err is None:
        return Errno.EEXIST
    if err != Errno.ENOENT:
        return err
    return (yield from _parent_is_folder(path))


def _check_remove(path: str, folder: bool) -> _Lookups:
    """A `remove` takes a file, and a folder is EISDIR. An `rmdir` takes an empty folder, a
    file is ENOTDIR, and a folder that holds anything ENOTEMPTY."""
    st, err = yield ("stat", path)
    if err == Errno.ENOENT:
        return (yield from _missing(path))
    if err is not None:
        return err
    if not folder:
        return Errno.EISDIR if st["kind"] == "dir" else None
    if st["kind"] != "dir":
        return Errno.ENOTDIR
    entries, err = yield ("list", path)
    if err is not None:
        return err
    return Errno.ENOTEMPTY if entries else None


def _check_rename(src: str, dst: str) -> _Lookups:
    """A file onto a folder is EISDIR, a folder onto a file ENOTDIR, and a folder onto one that
    holds anything ENOTEMPTY. A folder into itself the file layer refuses before this."""
    st, err = yield ("stat", src)
    if err == Errno.ENOENT:
        return (yield from _missing(src))
    if err is not None:
        return err
    if dst == src:
        return None
    dst_st, err = yield ("stat", dst)
    if err == Errno.ENOENT:
        # The folder that holds the source is one, since the source is in it.
        return None if _parent(dst) == _parent(src) else (yield from _parent_is_folder(dst))
    if err is not None:
        return err
    if st["kind"] != "dir" and dst_st["kind"] == "dir":
        return Errno.EISDIR
    if st["kind"] == "dir" and dst_st["kind"] != "dir":
        return Errno.ENOTDIR
    if dst_st["kind"] == "dir":
        entries, err = yield ("list", dst)
        if err is not None:
            return err
        if entries:
            return Errno.ENOTEMPTY
    return None


# An inode number's width. A JavaScript number holds an integer exactly up to 53 bits, so Node
# computes the same numbers, and two of a mount's files share one by chance only once in 2^53.
_INO_MASK = (1 << 53) - 1


def _path_ino(path: str) -> int:
    """A path's inode number: the low 53 bits of the SHA-256 of its path, little-endian, or 1
    where those are 0. Node computes the same number."""
    h = hashlib.sha256(path.encode("utf-8", "surrogatepass")).digest()
    return (int.from_bytes(h[:7], "little") & _INO_MASK) or 1


def _validate_stat(val: Any, *, path: str | None = None) -> dict[str, Any] | None:
    if type(val) is not Stat:
        return None
    if val.kind not in ("file", "dir"):
        return None
    if path == "/" and val.kind != "dir":
        return None
    if type(val.size) is not int or not 0 <= val.size < 2**63:
        return None
    if type(val.mtime_ns) is not int or not 0 <= val.mtime_ns < 2**64:
        return None
    return {"kind": val.kind, "size": val.size, "mtime_ns": val.mtime_ns}


@dataclass
class _StagedHandle:
    path: str
    is_dir: bool
    writable: bool
    append: bool
    buf: bytearray
    dirty: bool
    mtime_ns: int
    dir_entries: list[tuple[str, str, int]] | None = None
    held: int = 0
    unlinked: bool = False
    ino: int = 0


class _Staging:
    """The bytes the open handles of all of a run's path mounts hold, against one limit."""

    def __init__(self, *, staging_limit: int) -> None:
        self.staging_limit: int = max(0, staging_limit)
        self.staged_bytes: int = 0

    def try_reserve(self, old_held: int, new_held: int) -> bool:
        """Reserve `new_held` bytes in place of `old_held`, returning False if over the limit."""
        if new_held < 0:
            return False
        if new_held <= old_held:
            self.staged_bytes = max(0, self.staged_bytes - (old_held - new_held))
            return True
        delta = new_held - old_held
        if self.staged_bytes + delta > self.staging_limit:
            return False
        self.staged_bytes += delta
        return True

    def release(self, held: int) -> None:
        if held > 0:
            self.staged_bytes = max(0, self.staged_bytes - held)


# What a fault for a change that returned a value tells its provider: the change was made before
# the value was read, and the program was told it failed. Most such values are what the last
# call of the method gave, such as the count `Path.write_bytes` returns. The record keeps a
# reason's first 200 characters, so each such reason is short enough to keep this advice after
# the longest method and type it names.
_CHANGE_MAY_STAND = "The program got EIO, but the change may stand."


def _shortened(text: str) -> str:
    """`text`, as a reason names it: its first 40 characters, and "..." when it is longer."""
    return f"{text[:40]}..." if len(text) > 40 else text


def _kind(value: Any) -> str:
    """The name of `value`'s type, as a reason names it."""
    return _shortened(type(value).__name__)


def _change_returned(value: Any) -> str:
    """The reason a method that changes files returned `value`, which is no answer."""
    return (
        f"returned {_kind(value)}. {_CHANGE_MAY_STAND} Return None or an Errno, not what the last "
        "call gave."
    )


def _err_reply(
    seq: int, errno: Errno, *, is_fault: bool = False, message: str = ""
) -> dict[str, Any]:
    return {
        "seq": seq,
        "kind": "fs",
        "errno": int(errno),
        "is_fault": is_fault,
        "message": message or errno.name,
    }


class _PathMountAdapter:
    """Adapts a path-based `FileProvider` / `WritableFileProvider` to the 18-op handle protocol."""

    def __init__(self, mount: Mount, staging: _Staging) -> None:
        self.mount = mount
        self.provider: Any = mount.source
        self.guest = mount.sandbox_path
        self.writable = mount.writable
        self.rec = staging
        self._next_handle = 1
        self._handles: dict[int, _StagedHandle] = {}
        # The inode numbers of the paths a rename moved a file to, and of those it left, so a
        # file keeps its number across a rename and a new file at the old path gets a new one.
        self._inos: dict[str, int] = {}
        # The path that holds each of the table's numbers, so it gives no number twice.
        self._held: dict[int, str] = {}
        # The first way the provider failed while one request was answered, which its error
        # reply carries to the file layer's record: the method that failed and why.
        self._failed: str | None = None

    def _ino(self, path: str) -> int:
        """The inode number of the file at `path`."""
        ino = self._inos.get(path)
        if ino is not None:
            return ino
        ino = _path_ino(path)
        if ino in self._held:
            # A file that moved away took this path's own number, so a file here gets one of
            # its own.
            ino = self._fresh_ino(path)
            self._hold_ino(path, ino)
        return ino

    def _fresh_ino(self, path: str) -> int:
        """A number for `path` that the table holds for no path."""
        k = 1
        while (ino := _path_ino(f"{path}\x00{k}")) in self._held:
            k += 1
        return ino

    def _hold_ino(self, path: str, ino: int) -> None:
        self._inos[path] = ino
        self._held[ino] = path

    def _drop_ino(self, path: str) -> None:
        ino = self._inos.pop(path, None)
        if ino is not None and self._held.get(ino) == path:
            del self._held[ino]

    def _fault(self, method: str, reason: str) -> None:
        if self._failed is None:
            self._failed = f"{method}: {reason}"

    def _as_answered(self, reply: dict[str, Any]) -> dict[str, Any]:
        """The reply, marked a fault with the provider's reason when the provider failed."""
        failed, self._failed = self._failed, None
        if failed is not None and "errno" in reply:
            reply["is_fault"] = True
            reply["message"] = failed
        return reply

    def _call_sync(self, method: str, path: str, fn: Any, *args: Any) -> tuple[bool, Any]:
        try:
            res = fn(*args)
            try:
                is_aw = inspect.isawaitable(res)
            except Exception:
                is_aw = False
            if is_aw:
                close = getattr(res, "close", None)
                if callable(close):
                    close()
                self._fault(method, f"bad answer: {type(res).__name__}")
                return False, Errno.EIO
            return True, res
        except OSError as e:
            code = _oserror_to_errno(e)
            if code is not None:
                return False, code
            self._fault(method, _described(e))
            return False, Errno.EIO
        except Exception as e:
            self._fault(method, _described(e))
            return False, Errno.EIO

    async def _call_async(self, method: str, path: str, fn: Any, *args: Any) -> tuple[bool, Any]:
        try:
            res = fn(*args)
            try:
                is_aw = inspect.isawaitable(res)
            except Exception:
                is_aw = False
            if is_aw:
                res = await res
            return True, res
        except OSError as e:
            code = _oserror_to_errno(e)
            if code is not None:
                return False, code
            self._fault(method, _described(e))
            return False, Errno.EIO
        except Exception as e:
            self._fault(method, _described(e))
            return False, Errno.EIO

    def _parse_stat_result(
        self, path: str, ok: bool, res: Any
    ) -> tuple[dict[str, Any] | None, Errno | None]:
        if not ok:
            return None, res if type(res) is Errno else Errno.EIO
        if type(res) is Errno:
            return None, res
        st = _validate_stat(res)
        if st is None:
            self._fault("stat", f"bad answer: {type(res).__name__}")
            return None, Errno.EIO
        if path == "/" and st["kind"] != "dir":
            self._fault("stat", "bad answer: the root is a file")
            return None, Errno.EIO
        st["ino"] = self._ino(path)
        return st, None

    def _parse_read_result(
        self, path: str, ok: bool, res: Any
    ) -> tuple[bytes | None, Errno | None]:
        if not ok:
            return None, res if type(res) is Errno else Errno.EIO
        if type(res) is Errno:
            return None, res
        if issubclass(type(res), (bytes, bytearray, memoryview)):
            try:
                with memoryview(res) as view:
                    if self.rec.staged_bytes + view.nbytes > self.rec.staging_limit:
                        return None, Errno.EFBIG
                    return view.tobytes(), None
            except Exception as e:
                self._fault("read", _described(e))
                return None, Errno.EIO
        self._fault("read", f"bad answer: {type(res).__name__}")
        return None, Errno.EIO

    def _parse_write_result(
        self, method: str, paths: tuple[str, ...], at: str, ok: bool, res: Any
    ) -> Errno | None:
        if not ok:
            return res if type(res) is Errno else Errno.EIO
        # A returned `Errno` is that error, and `None` the change made. Any other value is the
        # provider's fault, never a success, so the program is not told of a change the provider
        # may not have made, as in Node.
        if type(res) is Errno:
            return res
        if res is not None:
            self._fault(method, _change_returned(res))
            return Errno.EIO
        return None

    def _parse_list_result(
        self, path: str, ok: bool, res: Any
    ) -> tuple[list[tuple[str, str, int]] | None, Errno | None]:
        if not ok:
            return None, res if type(res) is Errno else Errno.EIO
        if type(res) is Errno:
            return None, res
        if issubclass(type(res), (str, bytes, bytearray)):
            self._fault("list", f"bad answer: {type(res).__name__}")
            return None, Errno.EIO
        try:
            it = iter(res)
        except TypeError:
            self._fault("list", f"bad answer: {type(res).__name__}")
            return None, Errno.EIO
        except Exception as e:
            self._fault("list", _described(e))
            return None, Errno.EIO
        entries: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        try:
            for item in it:
                if type(item) is not tuple or len(item) != 2:
                    self._fault("list", "bad answer: list entry must be (name, kind)")
                    return None, Errno.EIO
                name, kind = item
                if (
                    type(name) is not str
                    or not name
                    or name in (".", "..")
                    or "/" in name
                    or "\x00" in name
                    or name in seen
                    or kind not in ("file", "dir")
                ):
                    self._fault("list", f"bad answer: list invalid entry {item!r}")
                    return None, Errno.EIO
                try:
                    encoded = name.encode("utf-8")
                except UnicodeEncodeError:
                    self._fault("list", "bad answer: list entry has lone surrogate")
                    return None, Errno.EIO
                if len(encoded) > 255:
                    self._fault("list", "bad answer: list entry name too long")
                    return None, Errno.EIO
                seen.add(name)
                child = f"/{name}" if path == "/" else f"{path}/{name}"
                entries.append((name, kind, self._ino(child)))
        except OSError as e:
            code = _oserror_to_errno(e)
            if code is not None:
                return None, code
            self._fault("list", _described(e))
            return None, Errno.EIO
        except Exception as e:
            self._fault("list", _described(e))
            return None, Errno.EIO
        return entries, None

    def _alloc_handle(self, st: _StagedHandle) -> int:
        h = self._next_handle
        self._next_handle += 1
        self._handles[h] = st
        return h

    def _opened_empty_reply(self, seq: int, path: str, append: bool) -> dict[str, Any]:
        ino = self._ino(path)
        h = self._alloc_handle(
            _StagedHandle(path, False, True, append, bytearray(), False, 0, ino=ino)
        )
        return {
            "seq": seq,
            "kind": "fs",
            "reply": "opened",
            "handle": h,
            "stat": {"kind": "file", "size": 0, "mtime_ns": 0, "ino": ino},
        }

    def _opened_bytes_reply(
        self, seq: int, path: str, data: bytes, want_write: bool, append: bool
    ) -> dict[str, Any]:
        if not self.rec.try_reserve(0, len(data)):
            return _err_reply(seq, Errno.EFBIG)
        buf = bytearray(data)
        ino = self._ino(path)
        h = self._alloc_handle(
            _StagedHandle(path, False, want_write, append, buf, False, 0, held=len(buf), ino=ino)
        )
        return {
            "seq": seq,
            "kind": "fs",
            "reply": "opened",
            "handle": h,
            "stat": {"kind": "file", "size": len(buf), "mtime_ns": 0, "ino": ino},
        }

    def _mark_handles_unlinked(self, path: str) -> None:
        prefix = f"{path}/"
        for st in self._handles.values():
            if st.path == path or st.path.startswith(prefix):
                st.unlinked = True
                st.dirty = False

    def _rewrite_handles_renamed(self, src: str, dst: str) -> None:
        dst_prefix = f"{dst}/"
        src_prefix = f"{src}/"
        self._move_inos(src, dst)
        for st in self._handles.values():
            if st.path == dst or st.path.startswith(dst_prefix):
                st.unlinked = True
                st.dirty = False
        for st in self._handles.values():
            if st.unlinked:
                continue
            if st.path == src:
                st.path = dst
            elif st.path.startswith(src_prefix):
                st.path = dst + st.path[len(src) :]

    def _move_inos(self, src: str, dst: str) -> None:
        """Carry the inode numbers of `src`, of what is under it, and of the files open there,
        to their new paths, and give `src` a new number for a file made there later."""
        src_prefix = f"{src}/"
        dst_prefix = f"{dst}/"
        moved = {dst: self._ino(src)}
        for path, ino in self._inos.items():
            if path.startswith(src_prefix):
                moved[dst + path[len(src) :]] = ino
        for st in self._handles.values():
            if not st.unlinked and st.path.startswith(src_prefix):
                moved[dst + st.path[len(src) :]] = st.ino
        for path in list(self._inos):
            if path in (src, dst) or path.startswith((src_prefix, dst_prefix)):
                self._drop_ino(path)
        for path, ino in moved.items():
            self._hold_ino(path, ino)
        self._hold_ino(src, self._fresh_ino(src))

    def _lookups_sync(self, checks: _Lookups) -> Errno | None:
        """Make the lookups `checks` asks for, and give its answer."""
        try:
            ask = next(checks)
            while True:
                method, path = ask
                if method == "stat":
                    ok, res = self._call_sync("stat", path, self.provider.stat, path)
                    ask = checks.send(self._parse_stat_result(path, ok, res))
                else:
                    ok, res = self._call_sync("list", path, self.provider.list, path)
                    ask = checks.send(self._parse_list_result(path, ok, res))
        except StopIteration as done:
            answer: Errno | None = done.value
            return answer

    async def _lookups_async(self, checks: _Lookups) -> Errno | None:
        """Make the lookups `checks` asks for, and give its answer."""
        try:
            ask = next(checks)
            while True:
                method, path = ask
                if method == "stat":
                    ok, res = await self._call_async("stat", path, self.provider.stat, path)
                    ask = checks.send(self._parse_stat_result(path, ok, res))
                else:
                    ok, res = await self._call_async("list", path, self.provider.list, path)
                    ask = checks.send(self._parse_list_result(path, ok, res))
        except StopIteration as done:
            answer: Errno | None = done.value
            return answer

    def handle_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        self._failed = None
        return self._as_answered(self._answer_sync(seq, req))

    async def handle_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        self._failed = None
        return self._as_answered(await self._answer_async(seq, req))

    def _answer_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        op = req["op"]
        if op == "stat_path":
            path = _check_virtual_path(req["path"])
            if path is None:
                return _err_reply(seq, Errno.EINVAL)
            ok, res = self._call_sync("stat", path, self.provider.stat, path)
            st, err = self._parse_stat_result(path, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            return {"seq": seq, "kind": "fs", "reply": "stat", "stat": st}
        if op == "open":
            return self._open_sync(seq, req)
        if op == "read_at":
            return self._read_at(seq, req)
        if op == "write":
            return self._write_handle(seq, req)
        if op == "set_size":
            return self._set_size(seq, req)
        if op == "set_flags":
            return self._set_flags(seq, req)
        if op == "stat_handle":
            return self._stat_handle(seq, req)
        if op == "readdir_page":
            return self._readdir_sync(seq, req)
        if op == "sync":
            return self._flush_sync(seq, req["handle"], at="sync")
        if op == "close":
            return self._close_sync(seq, req["handle"], req["commit"])
        if op == "set_times":
            return self._set_times_sync(seq, req)
        if op == "readlink":
            return self._readlink_sync(seq, req)
        if op in ("mkdir", "remove", "rmdir", "rename"):
            return self._path_write_sync(seq, op, req)
        return _err_reply(seq, Errno.ENOTSUP)

    async def _answer_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        op = req["op"]
        if op == "stat_path":
            path = _check_virtual_path(req["path"])
            if path is None:
                return _err_reply(seq, Errno.EINVAL)
            ok, res = await self._call_async("stat", path, self.provider.stat, path)
            st, err = self._parse_stat_result(path, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            return {"seq": seq, "kind": "fs", "reply": "stat", "stat": st}
        if op == "open":
            return await self._open_async(seq, req)
        if op == "read_at":
            return self._read_at(seq, req)
        if op == "write":
            return self._write_handle(seq, req)
        if op == "set_size":
            return self._set_size(seq, req)
        if op == "set_flags":
            return self._set_flags(seq, req)
        if op == "stat_handle":
            return self._stat_handle(seq, req)
        if op == "readdir_page":
            return await self._readdir_async(seq, req)
        if op == "sync":
            return await self._flush_async(seq, req["handle"], at="sync")
        if op == "close":
            return await self._close_async(seq, req["handle"], req["commit"])
        if op == "set_times":
            return await self._set_times_async(seq, req)
        if op == "readlink":
            return await self._readlink_async(seq, req)
        if op in ("mkdir", "remove", "rmdir", "rename"):
            return await self._path_write_async(seq, op, req)
        return _err_reply(seq, Errno.ENOTSUP)

    def _readlink_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        path = _check_virtual_path(str(req.get("path", "")))
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        ok, res = self._call_sync("stat", path, self.provider.stat, path)
        _, err = self._parse_stat_result(path, ok, res)
        return _err_reply(seq, err if err is not None else Errno.EINVAL)

    async def _readlink_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        path = _check_virtual_path(str(req.get("path", "")))
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        ok, res = await self._call_async("stat", path, self.provider.stat, path)
        _, err = self._parse_stat_result(path, ok, res)
        return _err_reply(seq, err if err is not None else Errno.EINVAL)

    def _set_times_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        if not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if req.get("handle") is not None:
            if req["handle"] not in self._handles:
                return _err_reply(seq, Errno.EINVAL)
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        path = _check_virtual_path(str(req.get("path", "")))
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        if path == "/":
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        ok, res = self._call_sync("stat", path, self.provider.stat, path)
        _, err = self._parse_stat_result(path, ok, res)
        if err is not None:
            return _err_reply(seq, err)
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    async def _set_times_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        if not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if req.get("handle") is not None:
            if req["handle"] not in self._handles:
                return _err_reply(seq, Errno.EINVAL)
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        path = _check_virtual_path(str(req.get("path", "")))
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        if path == "/":
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        ok, res = await self._call_async("stat", path, self.provider.stat, path)
        _, err = self._parse_stat_result(path, ok, res)
        if err is not None:
            return _err_reply(seq, err)
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    def _open_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        path = _check_virtual_path(req["path"])
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        create, excl, trunc = bool(req["create"]), bool(req["exclusive"]), bool(req["truncate"])
        want_dir = bool(req["folder_only"])
        append = bool(req["append"])
        want_write = req["access"] in ("wo", "rw") or create or trunc
        if want_write and not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if want_dir or (create and excl) or trunc:
            ok, res = self._call_sync("stat", path, self.provider.stat, path)
            st, err = self._parse_stat_result(path, ok, res)
            if err == Errno.ENOENT and create and (excl or trunc):
                perr = self._lookups_sync(_parent_is_folder(path))
                if perr is not None:
                    return _err_reply(seq, perr)
            elif err is not None:
                return _err_reply(seq, err)
            elif create and excl:
                return _err_reply(seq, Errno.EEXIST)
            else:
                assert st is not None
                if st["kind"] == "dir":
                    if want_write:
                        return _err_reply(seq, Errno.EISDIR)
                    h = self._alloc_handle(
                        _StagedHandle(
                            path,
                            True,
                            False,
                            False,
                            bytearray(),
                            False,
                            st["mtime_ns"],
                            ino=st["ino"],
                        )
                    )
                    return {"seq": seq, "kind": "fs", "reply": "opened", "handle": h, "stat": st}
                if want_dir:
                    return _err_reply(seq, Errno.ENOTDIR)
        if (create and excl) or trunc:
            wok, wres = self._call_sync("write", path, self.provider.write, path, b"")
            werr = self._parse_write_result("write", (path,), "open", wok, wres)
            if werr is not None:
                return _err_reply(seq, werr)
            return self._opened_empty_reply(seq, path, append)
        rok, rres = self._call_sync("read", path, self.provider.read, path)
        data, rerr = self._parse_read_result(path, rok, rres)
        if rerr == Errno.ENOENT and create:
            perr = self._lookups_sync(_parent_is_folder(path))
            if perr is not None:
                return _err_reply(seq, perr)
            wok, wres = self._call_sync("write", path, self.provider.write, path, b"")
            werr = self._parse_write_result("write", (path,), "open", wok, wres)
            if werr is not None:
                return _err_reply(seq, werr)
            return self._opened_empty_reply(seq, path, append)
        if rerr == Errno.EISDIR and not want_write:
            h = self._alloc_handle(
                _StagedHandle(path, True, False, False, bytearray(), False, 0, ino=self._ino(path))
            )
            st_dir = {"kind": "dir", "size": 0, "mtime_ns": 0, "ino": self._ino(path)}
            return {"seq": seq, "kind": "fs", "reply": "opened", "handle": h, "stat": st_dir}
        if rerr is not None:
            return _err_reply(seq, rerr)
        assert data is not None
        return self._opened_bytes_reply(seq, path, data, want_write, append)

    async def _open_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        path = _check_virtual_path(req["path"])
        if path is None:
            return _err_reply(seq, Errno.EINVAL)
        create, excl, trunc = bool(req["create"]), bool(req["exclusive"]), bool(req["truncate"])
        want_dir = bool(req["folder_only"])
        append = bool(req["append"])
        want_write = req["access"] in ("wo", "rw") or create or trunc
        if want_write and not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if want_dir or (create and excl) or trunc:
            ok, res = await self._call_async("stat", path, self.provider.stat, path)
            st, err = self._parse_stat_result(path, ok, res)
            if err == Errno.ENOENT and create and (excl or trunc):
                perr = await self._lookups_async(_parent_is_folder(path))
                if perr is not None:
                    return _err_reply(seq, perr)
            elif err is not None:
                return _err_reply(seq, err)
            elif create and excl:
                return _err_reply(seq, Errno.EEXIST)
            else:
                assert st is not None
                if st["kind"] == "dir":
                    if want_write:
                        return _err_reply(seq, Errno.EISDIR)
                    h = self._alloc_handle(
                        _StagedHandle(
                            path,
                            True,
                            False,
                            False,
                            bytearray(),
                            False,
                            st["mtime_ns"],
                            ino=st["ino"],
                        )
                    )
                    return {"seq": seq, "kind": "fs", "reply": "opened", "handle": h, "stat": st}
                if want_dir:
                    return _err_reply(seq, Errno.ENOTDIR)
        if (create and excl) or trunc:
            wok, wres = await self._call_async("write", path, self.provider.write, path, b"")
            werr = self._parse_write_result("write", (path,), "open", wok, wres)
            if werr is not None:
                return _err_reply(seq, werr)
            return self._opened_empty_reply(seq, path, append)
        rok, rres = await self._call_async("read", path, self.provider.read, path)
        data, rerr = self._parse_read_result(path, rok, rres)
        if rerr == Errno.ENOENT and create:
            perr = await self._lookups_async(_parent_is_folder(path))
            if perr is not None:
                return _err_reply(seq, perr)
            wok, wres = await self._call_async("write", path, self.provider.write, path, b"")
            werr = self._parse_write_result("write", (path,), "open", wok, wres)
            if werr is not None:
                return _err_reply(seq, werr)
            return self._opened_empty_reply(seq, path, append)
        if rerr == Errno.EISDIR and not want_write:
            h = self._alloc_handle(
                _StagedHandle(path, True, False, False, bytearray(), False, 0, ino=self._ino(path))
            )
            st_dir = {"kind": "dir", "size": 0, "mtime_ns": 0, "ino": self._ino(path)}
            return {"seq": seq, "kind": "fs", "reply": "opened", "handle": h, "stat": st_dir}
        if rerr is not None:
            return _err_reply(seq, rerr)
        assert data is not None
        return self._opened_bytes_reply(seq, path, data, want_write, append)

    def _read_at(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        if st.is_dir:
            return _err_reply(seq, Errno.EISDIR)
        off, n = int(req["offset"]), int(req["max_bytes"])
        chunk = b"" if off >= len(st.buf) else bytes(st.buf[off : off + n])
        return {"seq": seq, "kind": "fs", "reply": "bytes", "data": chunk}

    def _write_handle(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        if not st.writable or not self.writable:
            return _err_reply(seq, Errno.EPERM)
        data = bytes(req["data"])
        pos = len(st.buf) if req["append"] or st.append else int(req["offset"])
        if pos < 0:
            return _err_reply(seq, Errno.EINVAL)
        end = pos + len(data)
        new_size = max(len(st.buf), end)
        if new_size > len(st.buf):
            if not self.rec.try_reserve(st.held, new_size):
                return _err_reply(seq, Errno.EFBIG)
            st.held = new_size
            st.buf.extend(b"\x00" * (new_size - len(st.buf)))
        st.buf[pos:end] = data
        if not st.unlinked:
            st.dirty = True
        return {"seq": seq, "kind": "fs", "reply": "written", "written": len(data)}

    def _set_size(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        if not st.writable or not self.writable:
            return _err_reply(seq, Errno.EPERM)
        size = int(req["size"])
        if size < 0:
            return _err_reply(seq, Errno.EINVAL)
        if size > len(st.buf):
            if not self.rec.try_reserve(st.held, size):
                return _err_reply(seq, Errno.EFBIG)
            st.held = size
            st.buf.extend(b"\x00" * (size - len(st.buf)))
        elif size < len(st.buf):
            del st.buf[size:]
            self.rec.try_reserve(st.held, size)
            st.held = size
        if not st.unlinked:
            st.dirty = True
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    def _set_flags(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        st.append = bool(req["append"])
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    def _stat_handle(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        return {
            "seq": seq,
            "kind": "fs",
            "reply": "stat",
            "stat": {
                "kind": "dir" if st.is_dir else "file",
                "size": 0 if st.is_dir else len(st.buf),
                "mtime_ns": st.mtime_ns,
                "ino": st.ino,
            },
        }

    def _slice_dir_page(
        self, seq: int, entries: list[tuple[str, str, int]], cursor: str | None, max_entries: int
    ) -> dict[str, Any]:
        start = 0
        if cursor is not None:
            try:
                start = int(cursor)
            except ValueError:
                start = len(entries)
        page = entries[start : start + max_entries]
        nxt = str(start + len(page)) if start + len(page) < len(entries) else None
        return {"seq": seq, "kind": "fs", "reply": "dir_page", "entries": page, "next_cursor": nxt}

    def _cache_dir_entries(
        self, st: _StagedHandle, entries: list[tuple[str, str, int]]
    ) -> Errno | None:
        entry_bytes = sum(len(n.encode("utf-8")) + 64 for n, _, _ in entries)
        if not self.rec.try_reserve(st.held, entry_bytes):
            return Errno.EFBIG
        st.held = entry_bytes
        st.dir_entries = entries
        return None

    def _readdir_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None or not st.is_dir:
            return _err_reply(seq, Errno.ENOTDIR)
        if st.unlinked:
            return _err_reply(seq, Errno.ENOENT)
        if req["cursor"] is None or st.dir_entries is None:
            ok, res = self._call_sync("list", st.path, self.provider.list, st.path)
            entries, err = self._parse_list_result(st.path, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            assert entries is not None
            cap_err = self._cache_dir_entries(st, entries)
            if cap_err is not None:
                return _err_reply(seq, cap_err)
        assert st.dir_entries is not None
        return self._slice_dir_page(seq, st.dir_entries, req["cursor"], int(req["max_entries"]))

    async def _readdir_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        st = self._handles.get(req["handle"])
        if st is None or not st.is_dir:
            return _err_reply(seq, Errno.ENOTDIR)
        if st.unlinked:
            return _err_reply(seq, Errno.ENOENT)
        if req["cursor"] is None or st.dir_entries is None:
            ok, res = await self._call_async("list", st.path, self.provider.list, st.path)
            entries, err = self._parse_list_result(st.path, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            assert entries is not None
            cap_err = self._cache_dir_entries(st, entries)
            if cap_err is not None:
                return _err_reply(seq, cap_err)
        assert st.dir_entries is not None
        return self._slice_dir_page(seq, st.dir_entries, req["cursor"], int(req["max_entries"]))

    def _flush_sync(self, seq: int, handle: int, *, at: str) -> dict[str, Any]:
        st = self._handles.get(handle)
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        if st.dirty and not st.unlinked and self.writable:
            w_fn = self.provider.write
            ok, res = self._call_sync("write", st.path, w_fn, st.path, bytes(st.buf))
            err = self._parse_write_result("write", (st.path,), at, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            st.dirty = False
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    async def _flush_async(self, seq: int, handle: int, *, at: str) -> dict[str, Any]:
        st = self._handles.get(handle)
        if st is None:
            return _err_reply(seq, Errno.EINVAL)
        if st.dirty and not st.unlinked and self.writable:
            w_fn = self.provider.write
            ok, res = await self._call_async("write", st.path, w_fn, st.path, bytes(st.buf))
            err = self._parse_write_result("write", (st.path,), at, ok, res)
            if err is not None:
                return _err_reply(seq, err)
            st.dirty = False
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    def end(self) -> None:
        """Let go of each open file and the bytes staged for it. The session or the run has
        ended, so no file of it is written or closed again."""
        handles, self._handles = self._handles, {}
        for st in handles.values():
            self.rec.release(st.held)
            st.held = 0

    def _close_sync(self, seq: int, handle: int, commit: bool) -> dict[str, Any]:
        st = self._handles.pop(handle, None)
        if st is None:
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        try:
            if commit and st.dirty and not st.unlinked and self.writable:
                w_fn = self.provider.write
                ok, res = self._call_sync("write", st.path, w_fn, st.path, bytes(st.buf))
                err = self._parse_write_result("write", (st.path,), "close", ok, res)
                if err is not None:
                    return _err_reply(seq, err)
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        finally:
            self.rec.release(st.held)
            st.held = 0

    async def _close_async(self, seq: int, handle: int, commit: bool) -> dict[str, Any]:
        st = self._handles.pop(handle, None)
        if st is None:
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        try:
            if commit and st.dirty and not st.unlinked and self.writable:
                w_fn = self.provider.write
                ok, res = await self._call_async("write", st.path, w_fn, st.path, bytes(st.buf))
                err = self._parse_write_result("write", (st.path,), "close", ok, res)
                if err is not None:
                    return _err_reply(seq, err)
            return {"seq": seq, "kind": "fs", "reply": "unit"}
        finally:
            self.rec.release(st.held)
            st.held = 0

    def _path_write_sync(self, seq: int, op: str, req: dict[str, Any]) -> dict[str, Any]:
        if not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if op == "rename":
            src = _check_virtual_path(req["old_path"])
            dst = _check_virtual_path(req["new_path"])
            if src is None or dst is None:
                return _err_reply(seq, Errno.EINVAL)
            refused = self._lookups_sync(_check_rename(src, dst))
            if refused is not None:
                return _err_reply(seq, refused)
            if src == dst:
                return {"seq": seq, "kind": "fs", "reply": "unit"}
            fn = self.provider.rename
            ok, res = self._call_sync("rename", src, fn, src, dst)
            err = self._parse_write_result("rename", (src, dst), "call", ok, res)
            if err is None:
                self._rewrite_handles_renamed(src, dst)
        else:
            method = op
            path = _check_virtual_path(req["path"])
            if path is None:
                return _err_reply(seq, Errno.EINVAL)
            checks = _check_mkdir(path) if op == "mkdir" else _check_remove(path, op == "rmdir")
            refused = self._lookups_sync(checks)
            if refused is not None:
                return _err_reply(seq, refused)
            fn = getattr(self.provider, method)
            ok, res = self._call_sync(method, path, fn, path)
            err = self._parse_write_result(method, (path,), "call", ok, res)
            if err is None and op in ("remove", "rmdir"):
                self._mark_handles_unlinked(path)
        if err is not None:
            return _err_reply(seq, err)
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    async def _path_write_async(self, seq: int, op: str, req: dict[str, Any]) -> dict[str, Any]:
        if not self.writable:
            return _err_reply(seq, Errno.EPERM)
        if op == "rename":
            src = _check_virtual_path(req["old_path"])
            dst = _check_virtual_path(req["new_path"])
            if src is None or dst is None:
                return _err_reply(seq, Errno.EINVAL)
            refused = await self._lookups_async(_check_rename(src, dst))
            if refused is not None:
                return _err_reply(seq, refused)
            if src == dst:
                return {"seq": seq, "kind": "fs", "reply": "unit"}
            fn = self.provider.rename
            ok, res = await self._call_async("rename", src, fn, src, dst)
            err = self._parse_write_result("rename", (src, dst), "call", ok, res)
            if err is None:
                self._rewrite_handles_renamed(src, dst)
        else:
            method = op
            path = _check_virtual_path(req["path"])
            if path is None:
                return _err_reply(seq, Errno.EINVAL)
            checks = _check_mkdir(path) if op == "mkdir" else _check_remove(path, op == "rmdir")
            refused = await self._lookups_async(checks)
            if refused is not None:
                return _err_reply(seq, refused)
            fn = getattr(self.provider, method)
            ok, res = await self._call_async(method, path, fn, path)
            err = self._parse_write_result(method, (path,), "call", ok, res)
            if err is None and op in ("remove", "rmdir"):
                self._mark_handles_unlinked(path)
        if err is not None:
            return _err_reply(seq, err)
        return {"seq": seq, "kind": "fs", "reply": "unit"}


# The methods `_HandleMountAdapter` calls on a handle provider by name: the first group on
# every mount, the second only on a writable one, whose descriptors alone carry the rights to
# write, sync, resize, create, remove or rename. Any other operation is optional.
_HANDLE_READ_METHODS = (
    "open",
    "read_at",
    "stat_handle",
    "close",
    "readdir_page",
    "stat_path",
    "set_flags",
)
_HANDLE_WRITE_METHODS = ("write", "set_size", "sync", "mkdir", "remove", "rmdir", "rename")


# The operations whose answer carries a value. Every other one changes files, or a file's state,
# and answers with nothing.
_HANDLE_VALUE_OPS = (
    "open",
    "read_at",
    "write",
    "stat_handle",
    "stat_path",
    "readdir_page",
    "readlink",
)


# What an open and a page of a listing return, as a fault for any other answer says.
_OPEN_TAKES = "where it returns an (int, Stat) pair or an Errno"
_LIST_TAKES = "where it returns (entries, cursor), each entry a (name, kind) pair, or an Errno"


def _items(value: Any) -> str:
    """`value` as a reason names it: a tuple or a list by its length, any other by its type."""
    if isinstance(value, (tuple, list)):
        return f"a {_kind(value)} of {len(value)} items"
    return _kind(value)


def _is_pair(value: Any) -> bool:
    return isinstance(value, (tuple, list)) and len(value) == 2


def _listed_page(res: Any) -> tuple[list[tuple[Any, Any]], Any] | str:
    """A handle provider's page of a listing, `(entries, cursor)`, its entries any iterable but
    text, each a `(name, kind)` pair, read once; or the reason it is the provider's fault."""
    if not _is_pair(res):
        return f"returned {_items(res)}, {_LIST_TAKES}"
    entries, cursor = res
    if isinstance(entries, (str, bytes, bytearray)) or not hasattr(entries, "__iter__"):
        return f"returned entries of {_kind(entries)}, {_LIST_TAKES}"
    listed = []
    for entry in entries:
        if not _is_pair(entry):
            return f"returned an entry of {_items(entry)}, {_LIST_TAKES}"
        listed.append((entry[0], entry[1]))
    return listed, cursor


def _wrong_handle_answer(op: str, res: Any, req: dict[str, Any]) -> str | None:
    """Why `res`, an answer of a handle provider's method `op` that is not an `Errno`, is the
    provider's fault, or `None` when it is an answer. Each method's value is taken as it is and
    never made into another: a count is not read as that many bytes, nor `None` as a link's
    target, nor `False` as a change made. An open's handle is an int, as a count is, and a
    bool is neither."""
    kind = _kind(res)
    if op == "open":
        if not _is_pair(res):
            return f"returned {_items(res)}, {_OPEN_TAKES}"
        if not isinstance(res[0], int) or isinstance(res[0], bool):
            return f"returned a pair whose handle is {_kind(res[0])}, {_OPEN_TAKES}"
        return None
    if op == "read_at":
        if isinstance(res, (bytes, bytearray, memoryview)):
            return None
        return f"returned {kind}, where it returns bytes or an Errno"
    if op == "readlink":
        return (
            None if isinstance(res, str) else f"returned {kind}, where it returns a str or an Errno"
        )
    if op == "write":
        given = len(req["data"])
        if isinstance(res, bool):
            kind = "bool, which is no count"
        elif isinstance(res, int):
            if 0 <= res <= given:
                return None
            kind = _shortened(f"the count {int(res)}")
        return (
            f"returned {kind}. {_CHANGE_MAY_STAND} Return the bytes written, an int from 0 to "
            f"{given}, or an Errno."
        )
    if op in _HANDLE_VALUE_OPS or res is None:
        return None
    return _change_returned(res)


class _HandleMountAdapter:
    """Direct 18-operation dispatcher for a mount whose provider answers by handle."""

    def __init__(self, mount: Mount) -> None:
        self.mount = mount
        self.provider = cast("HandleFileProvider", mount.source)
        self.guest = mount.sandbox_path
        self.writable = mount.writable
        # The path each open handle names, where it was opened or where a rename moved it.
        self._opened_at: dict[int, str] = {}
        # The inode numbers of the paths a rename moved a file to, and of those it left, as the
        # path adapter keeps them, so a file keeps its number across a rename and a new file at
        # the old path gets a new one. Any other path's number is made from its full path, the
        # same number a stat by path gives.
        self._inos: dict[str, int] = {}
        self._held: dict[int, str] = {}
        # The number each handle keeps whose file a rename replaced, so the open file keeps its
        # own, as on a disk, while its path takes the moved file's.
        self._replaced: dict[int, int] = {}

    def _taken(self, ino: int) -> bool:
        """Whether a path or an open file the table holds has the number `ino`."""
        return ino in self._held or ino in self._replaced.values()

    def _ino(self, path: str) -> int:
        """The inode number of the file at `path`."""
        ino = self._inos.get(path)
        if ino is not None:
            return ino
        ino = _path_ino(path)
        if self._taken(ino):
            ino = self._fresh_ino(path)
            self._hold_ino(path, ino)
        return ino

    def _fresh_ino(self, path: str) -> int:
        """A number for `path` that the table holds for no path and no open file."""
        k = 1
        while self._taken(ino := _path_ino(f"{path}\x00{k}")):
            k += 1
        return ino

    def _hold_ino(self, path: str, ino: int) -> None:
        self._inos[path] = ino
        self._held[ino] = path

    def _moved(self, src: str, dst: str) -> None:
        """Carry the inode numbers of `src`, of what is under it, and of the handles open there
        to their new paths, give `src` a new number for a file made there later, and move the
        path each of those handles names. A rename of a path onto itself changes nothing, as on
        Linux, so every number stays."""
        if src == dst:
            return
        src_prefix = f"{src}/"
        dst_prefix = f"{dst}/"
        # A file open at `dst`, or under it, that the move replaces keeps the number it had.
        for handle, at in self._opened_at.items():
            if (at == dst or at.startswith(dst_prefix)) and handle not in self._replaced:
                self._replaced[handle] = self._ino(at)
        moved = {dst: self._ino(src)}
        for path in [*self._inos, *self._opened_at.values()]:
            if path.startswith(src_prefix):
                moved[dst + path[len(src) :]] = self._ino(path)
        for path in list(self._inos):
            if path in (src, dst) or path.startswith((src_prefix, dst_prefix)):
                ino = self._inos.pop(path)
                if self._held.get(ino) == path:
                    del self._held[ino]
        for path, ino in moved.items():
            self._hold_ino(path, ino)
        self._hold_ino(src, self._fresh_ino(src))
        for handle, at in self._opened_at.items():
            if at == src or at.startswith(src_prefix):
                self._opened_at[handle] = dst + at[len(src) :]

    def _invoke_op(self, req: dict[str, Any]) -> tuple[str, str, Any]:
        op: str = req["op"]
        p = self.provider
        path = (
            _normalize_mount_path(req["path"]) if "path" in req and req["path"] is not None else ""
        )
        if op == "open":
            return (
                op,
                path,
                p.open(
                    path,
                    folder_only=bool(req["folder_only"]),
                    follow_symlinks=bool(req["follow_symlinks"]),
                    create=bool(req["create"]),
                    exclusive=bool(req["exclusive"]),
                    truncate=bool(req["truncate"]),
                    access=str(req["access"]),
                    append=bool(req["append"]),
                ),
            )
        if op == "read_at":
            return op, "", p.read_at(int(req["handle"]), int(req["offset"]), int(req["max_bytes"]))
        if op == "write":
            return (
                op,
                "",
                p.write(
                    int(req["handle"]),
                    bytes(req["data"]),
                    offset=req["offset"],
                    append=bool(req["append"]),
                ),
            )
        if op == "set_size":
            return op, "", p.set_size(int(req["handle"]), int(req["size"]))
        if op == "set_flags":
            return (
                op,
                "",
                p.set_flags(
                    int(req["handle"]), append=bool(req["append"]), nonblock=bool(req["nonblock"])
                ),
            )
        if op == "stat_handle":
            handle = int(req["handle"])
            return op, self._opened_at.get(handle, ""), p.stat_handle(handle)
        if op == "sync":
            return op, "", p.sync(int(req["handle"]), data_only=bool(req["data_only"]))
        if op == "close":
            handle = int(req["handle"])
            self._opened_at.pop(handle, None)
            self._replaced.pop(handle, None)
            return op, "", p.close(handle, commit=bool(req["commit"]))
        if op == "readdir_page":
            handle = int(req["handle"])
            return (
                op,
                self._opened_at.get(handle, ""),
                p.readdir_page(handle, req["cursor"], int(req["max_entries"])),
            )
        if op == "stat_path":
            return op, path, p.stat_path(path, follow_symlinks=bool(req["follow_symlinks"]))
        if op == "mkdir":
            return op, path, p.mkdir(path)
        if op == "remove":
            return op, path, p.remove(path)
        if op == "rmdir":
            return op, path, p.rmdir(path)
        if op == "rename":
            src = _normalize_mount_path(req["old_path"])
            dst = _normalize_mount_path(req["new_path"])
            return op, src, p.rename(src, dst)
        opt_fn = getattr(p, op, None)
        if not callable(opt_fn):
            return op, path, Errno.ENOTSUP
        return op, path, opt_fn(req)

    def _encode_result(
        self, seq: int, op: str, path: str, res: Any, req: dict[str, Any]
    ) -> dict[str, Any]:
        if isinstance(res, Errno):
            return _err_reply(seq, res)
        wrong = _wrong_handle_answer(op, res, req)
        if wrong is not None:
            return _err_reply(seq, Errno.EIO, is_fault=True, message=f"{op}: {wrong}")
        if op == "rename":
            self._moved(path, _normalize_mount_path(req["new_path"]))
        if op == "open":
            handle, stat_obj = res
            st = _validate_stat(stat_obj, path=path)
            if st is None:
                return _err_reply(
                    seq, Errno.EIO, is_fault=True, message=f"bad answer: {type(stat_obj).__name__}"
                )
            st["ino"] = self._ino(path)
            self._opened_at[int(handle)] = path
            return {"seq": seq, "kind": "fs", "reply": "opened", "handle": int(handle), "stat": st}
        if op == "read_at":
            return {"seq": seq, "kind": "fs", "reply": "bytes", "data": bytes(res)}
        if op == "write":
            return {"seq": seq, "kind": "fs", "reply": "written", "written": int(res)}
        if op in ("stat_handle", "stat_path"):
            st = _validate_stat(res, path=path)
            if st is None:
                return _err_reply(
                    seq, Errno.EIO, is_fault=True, message=f"bad answer: {type(res).__name__}"
                )
            kept = self._replaced.get(int(req["handle"])) if op == "stat_handle" else None
            st["ino"] = self._ino(path) if kept is None else kept
            return {"seq": seq, "kind": "fs", "reply": "stat", "stat": st}
        if op == "readdir_page":
            listed = _listed_page(res)
            if isinstance(listed, str):
                return _err_reply(seq, Errno.EIO, is_fault=True, message=f"{op}: {listed}")
            entries, next_cursor = listed
            norm = [(n, k, self._ino(f"{path.rstrip('/')}/{n}")) for n, k in entries]
            return {
                "seq": seq,
                "kind": "fs",
                "reply": "dir_page",
                "entries": norm,
                "next_cursor": next_cursor,
            }
        if op == "readlink":
            return {"seq": seq, "kind": "fs", "reply": "link_target", "target": str(res)}
        return {"seq": seq, "kind": "fs", "reply": "unit"}

    def handle_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        op = req["op"]
        try:
            op, path, res = self._invoke_op(req)
            if inspect.isawaitable(res):
                close = getattr(res, "close", None)
                if callable(close):
                    close()
                return _err_reply(
                    seq, Errno.EIO, is_fault=True, message=f"bad answer: {type(res).__name__}"
                )
            return self._encode_result(seq, op, path, res, req)
        except OSError as e:
            code = _oserror_to_errno(e)
            if code is not None:
                return _err_reply(seq, code)
            return _err_reply(seq, Errno.EIO, is_fault=True, message=_described(e))
        except Exception as e:
            return _err_reply(seq, Errno.EIO, is_fault=True, message=_described(e))

    async def handle_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        op = req["op"]
        try:
            op, path, res = self._invoke_op(req)
            if inspect.isawaitable(res):
                res = await res
            return self._encode_result(seq, op, path, res, req)
        except OSError as e:
            code = _oserror_to_errno(e)
            if code is not None:
                return _err_reply(seq, code)
            return _err_reply(seq, Errno.EIO, is_fault=True, message=_described(e))
        except Exception as e:
            return _err_reply(seq, Errno.EIO, is_fault=True, message=_described(e))


class _MountDispatcher:
    """Dispatches `FsRequest` dicts across all `Mount` entries for one call."""

    def __init__(
        self,
        mounts: tuple[Mount, ...],
        *,
        staging_limit: int,
    ) -> None:
        self.staging = _Staging(staging_limit=staging_limit)
        self._adapters: dict[int, _PathMountAdapter | _HandleMountAdapter] = {}
        self.native_specs: list[dict[str, Any]] = []
        for idx, m in enumerate(mounts, start=1):
            # The engine serves a mount held in memory itself. Its place still counts, since
            # the engine numbers the mounts in the order the caller gave them.
            if m._held_in_memory:
                continue
            if m._serves_handles:
                self._adapters[idx] = _HandleMountAdapter(m)
            else:
                self._adapters[idx] = _PathMountAdapter(m, self.staging)
            self.native_specs.append(
                {
                    "kind": "host",
                    "mount_id": idx,
                    "guest": m.sandbox_path,
                    "writable": m.writable,
                }
            )

    def end(self) -> None:
        """Let go of what each mount holds for the program: an ending calls this, whatever the
        ending was."""
        for adapter in self._adapters.values():
            if isinstance(adapter, _PathMountAdapter):
                adapter.end()

    def handle_sync(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        adapter = self._adapters.get(int(req["mount_id"]))
        if adapter is None:
            return _err_reply(seq, Errno.ENOENT)
        return adapter.handle_sync(seq, req)

    async def handle_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        adapter = self._adapters.get(int(req["mount_id"]))
        if adapter is None:
            return _err_reply(seq, Errno.ENOENT)
        return await adapter.handle_async(seq, req)
