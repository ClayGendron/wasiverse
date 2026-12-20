"""Direct 18-operation dispatcher for mounts whose provider answers by handle."""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, Any, cast

from wasiverse._mount_common import (
    _CHANGE_MAY_STAND,
    _change_returned,
    _described,
    _err_reply,
    _kind,
    _normalize_mount_path,
    _oserror_to_errno,
    _path_ino,
    _shortened,
    _validate_stat,
)
from wasiverse._types import Errno, Mount

if TYPE_CHECKING:
    from wasiverse._types import HandleFileProvider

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
