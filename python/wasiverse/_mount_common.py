"""Shared helpers for mounts the caller serves: error mapping, stat checks, inode numbers, and
replies."""

from __future__ import annotations

import errno as _host_errno
from typing import Any

from wasiverse._types import Errno, Stat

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


# An inode number's width. A JavaScript number holds an integer exactly up to 53 bits, so Node
# computes the same numbers, and two of a mount's files share one by chance only once in 2^53.
_INO_MASK = (1 << 53) - 1


def _ino_bytes(path: str) -> bytes:
    """What an inode number hashes of `path`, or of a part of one."""
    return path.encode("utf-8", "surrogatepass")


def _digest_ino(digest: bytes) -> int:
    """A path's inode number, from the SHA-256 of the path: its low 53 bits, little-endian, or 1
    where those are 0. Node computes the same number."""
    return (int.from_bytes(digest[:7], "little") & _INO_MASK) or 1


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
