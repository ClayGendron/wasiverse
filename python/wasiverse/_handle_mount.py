"""Direct 18-operation dispatcher for mounts whose provider answers by handle."""

from __future__ import annotations

import contextlib
import inspect
from typing import TYPE_CHECKING, Any, cast

from wasiverse._inodes import _Inodes
from wasiverse._mount_common import (
    _CHANGE_MAY_STAND,
    _change_returned,
    _described,
    _err_reply,
    _kind,
    _normalize_mount_path,
    _oserror_to_errno,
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


# The most bytes a file holds on Linux, and so its largest size and the offset of its end.
_LARGEST_FILE = 2**63 - 1


def _past_the_largest_file(seq: int, req: dict[str, Any]) -> dict[str, Any] | None:
    """The answer to a request for bytes past the largest file, or `None` for any other. A
    program names an offset and a size in 64 bits, and may seek anywhere. No provider is asked
    such a request, as Linux asks no file system one: a read there finds the file's end, and a
    write or a change of size is EFBIG. So a provider's offsets and sizes all fit an `off_t`."""
    op = req["op"]
    if op == "read_at" and int(req["offset"]) > _LARGEST_FILE:
        return {"seq": seq, "kind": "fs", "reply": "bytes", "data": b""}
    if op == "set_size" and int(req["size"]) > _LARGEST_FILE:
        return _err_reply(seq, Errno.EFBIG)
    if op == "write" and not req["append"]:
        if int(req["offset"]) + len(req["data"]) > _LARGEST_FILE:
            return _err_reply(seq, Errno.EFBIG)
    return None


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


def _opened_handle(op: str, res: Any) -> int | None:
    """The handle in `res`, what a provider's method `op` returned, if that is an open's."""
    if op != "open" or not _is_pair(res):
        return None
    handle = res[0]
    return int(handle) if isinstance(handle, int) and not isinstance(handle, bool) else None


def _failed(seq: int, e: Exception) -> dict[str, Any]:
    """The answer for a provider's method that raised `e`."""
    code = _oserror_to_errno(e) if isinstance(e, OSError) else None
    if code is not None:
        return _err_reply(seq, code)
    return _err_reply(seq, Errno.EIO, is_fault=True, message=_described(e))


class _HandleMountAdapter:
    """Direct 18-operation dispatcher for a mount whose provider answers by handle."""

    def __init__(self, mount: Mount) -> None:
        self.mount = mount
        self.provider = cast("HandleFileProvider", mount.source)
        self.guest = mount.sandbox_path
        self.writable = mount.writable
        self._inodes = _Inodes()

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
            return op, "", p.stat_handle(handle)
        if op == "sync":
            return op, "", p.sync(int(req["handle"]), data_only=bool(req["data_only"]))
        if op == "close":
            handle, commit, close = int(req["handle"]), bool(req["commit"]), p.close
            self._inodes.closed(handle)
            # Said just before the call, so whoever was cut short here knows whether to ask again.
            req["asked"] = True
            return op, "", close(handle, commit=commit)
        if op == "readdir_page":
            handle = int(req["handle"])
            return op, "", p.readdir_page(handle, req["cursor"], int(req["max_entries"]))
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
            self._inodes.renamed(path, _normalize_mount_path(req["new_path"]))
        if op in ("remove", "rmdir"):
            self._inodes.removed(path)
        if op == "open":
            handle, stat_obj = res
            st = _validate_stat(stat_obj, path=path)
            if st is None:
                return _err_reply(
                    seq, Errno.EIO, is_fault=True, message=f"bad answer: {type(stat_obj).__name__}"
                )
            st["ino"] = self._inodes.opened(int(handle), path)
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
            held = self._inodes.of_open(int(req["handle"])) if op == "stat_handle" else None
            st["ino"] = self._inodes.of(path) if held is None else held
            return {"seq": seq, "kind": "fs", "reply": "stat", "stat": st}
        if op == "readdir_page":
            listed = _listed_page(res)
            if isinstance(listed, str):
                return _err_reply(seq, Errno.EIO, is_fault=True, message=f"{op}: {listed}")
            entries, next_cursor = listed
            handle = int(req["handle"])
            norm = [(n, k, self._inodes.in_open(handle, n)) for n, k in entries]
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
        past = _past_the_largest_file(seq, req)
        if past is not None:
            return past
        op, res = req["op"], None
        # A signal's handler may raise at any call made here, and not between the provider's
        # return and the store of what it gave, nor between a good answer and its return.
        try:
            try:
                op, path, res = self._invoke_op(req)
                if inspect.isawaitable(res):
                    close = getattr(res, "close", None)
                    if callable(close):
                        close()
                    return _err_reply(
                        seq, Errno.EIO, is_fault=True, message=f"bad answer: {type(res).__name__}"
                    )
                reply = self._encode_result(seq, op, path, res, req)
            except Exception as e:
                reply = _failed(seq, e)
        except BaseException:
            handle = _opened_handle(op, res)
            if handle is not None:
                with contextlib.suppress(BaseException):
                    self._close_untold(handle)
            raise
        if op == "open" and "errno" in reply:
            handle = _opened_handle(op, res)
            if handle is not None:
                with contextlib.suppress(Exception):
                    self._close_untold(handle)
        return reply

    async def handle_async(self, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        past = _past_the_largest_file(seq, req)
        if past is not None:
            return past
        op, res = req["op"], None
        try:
            op, path, res = self._invoke_op(req)
            if inspect.isawaitable(res):
                res = await res
            reply = self._encode_result(seq, op, path, res, req)
        except Exception as e:
            reply = _failed(seq, e)
        if op == "open" and "errno" in reply:
            handle = _opened_handle(op, res)
            if handle is not None:
                with contextlib.suppress(Exception):
                    closing: Any = self._close_untold(handle)
                    if inspect.isawaitable(closing):
                        await closing
        return reply

    def _close_untold(self, handle: int) -> object:
        """Close a file the provider opened and the program is never told of, keeping nothing."""
        self._inodes.closed(handle)
        return self.provider.close(handle, commit=False)
