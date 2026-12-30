"""Snapshots (`Snapshot`, `make_snapshot`).

A snapshot holds a program's memory and where it came from (`SnapshotOrigin`). `save()`,
`load()` and `check()` guard and verify its file.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from typing import Any, NamedTuple

from wasiverse import _validate
from wasiverse._process import process, translate_native_error
from wasiverse._types import (
    _UNSET,
    Grant,
    Mount,
    SnapshotFailed,
    SnapshotMismatch,
    SnapshotOrigin,
    _check_text,
)


def _origin_from_dict(d: dict[str, Any]) -> SnapshotOrigin:
    return SnapshotOrigin(
        code=str(d["code"]),
        code_sha256=str(d["code_sha256"]),
        code_fuel_used=d["code_fuel_used"],
        memory_bytes=int(d["memory_bytes"]),
        memory_sha256=str(d["memory_sha256"]),
        home=str(d["home"]),
        sandbox_paths=tuple(d["sandbox_paths"]),
        env_names=tuple(d["env_names"]),
        wasm_sha256=str(d["wasm_sha256"]),
        library_sha256=str(d["library_sha256"]),
        wasiverse_version=str(d["wasiverse_version"]),
        made_at=str(d["made_at"]),
        made_from=str(d.get("made_from", "code")),
        parent_memory_sha256=d.get("parent_memory_sha256"),
        program=str(d.get("program", "python")),
    )


class Snapshot:
    """A program's captured memory, immutable, paired with its validated `SnapshotOrigin`.

    `make_snapshot()` and `Session.snapshot()` make one, and `Snapshot.load()` reads one from a
    file. It cannot be made directly."""

    _native: Any
    _origin: SnapshotOrigin
    # Where the call that made it keeps its programs; None for one read from a file.
    _place: Mapping[str, Any] | None

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise TypeError(
            "Snapshot cannot be made directly: make one with make_snapshot() or "
            "Session.snapshot(), or read one with Snapshot.load()"
        )

    @classmethod
    def _of(cls, native_snapshot: Any, place: Mapping[str, Any] | None = None) -> Snapshot:
        """The snapshot wasiverse made, as the library hands it to a caller, with where the call
        that made it keeps its programs."""
        snapshot = cls.__new__(cls)
        snapshot._native = native_snapshot
        snapshot._place = place
        snapshot._origin = _origin_from_dict(native_snapshot.origin())
        return snapshot

    @property
    def origin(self) -> SnapshotOrigin:
        return self._origin

    def save(self, path: str | os.PathLike[str]) -> None:
        """Save this snapshot atomically to `path` (`0600`) after checking grant overlap."""
        target = _check_file(path)
        try:
            self._native.save(target)
        except BaseException as exc:
            raise translate_native_error(exc) from None

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> Snapshot:
        """Load and verify a snapshot file from `path`."""
        target = _check_file(path)
        native = process().load_native()
        try:
            return cls._of(native.NativeSnapshot.load(target))
        except BaseException as exc:
            raise translate_native_error(exc) from None

    def check(self) -> None:
        """Verify that the program that made this snapshot is in the store with the same files,
        so a session can start from it, and a run of any program but `js` and `perl`. The store is
        that of the `Wasiverse` that made it, and the default one for a snapshot that `load()`
        read."""
        from wasiverse import _run

        door = _run.front_door(self._place)
        try:
            door.check_snapshot(self._native)
        except BaseException as exc:
            raise translate_native_error(exc) from None


def _check_file(path: Any) -> str:
    """The host path of a snapshot's file, which names a file and so cannot be empty."""
    target = _validate._check_host_path("path", path)
    if not target:
        raise ValueError("path is empty")
    return target


class _SnapshotArgs(NamedTuple):
    """A snapshot maker's arguments, checked before the Python set is looked up."""

    root: str | bool | None
    grants: tuple[Grant, ...]
    mounts: tuple[Mount, ...]
    import_path: tuple[str, ...]
    env: dict[str, str]
    host: Callable[[bytes], bytes | bytearray | memoryview] | None
    limits: Mapping[str, Any]


def _check_snapshot_args(p: Mapping[str, Any]) -> _SnapshotArgs:
    checked_root = _validate._check_root(p["root"])
    checked_grants = _validate._check_grants(p["grants"])
    checked_mounts = _validate._check_mounts(p["mounts"])
    checked_import_path = _validate._check_import_path(p["import_path"])
    # An image carries no directory of a call: `cwd` is not taken here, and the front door
    # refuses `PWD` in `env`.
    checked_env = _validate._check_env(p["env"])
    host = _validate._check_sync_host(p["on_host_call"])
    cl = _validate._check_limits(p)
    return _SnapshotArgs(
        checked_root, checked_grants, checked_mounts, checked_import_path, checked_env, host, cl
    )


def _check_snapshot_source(code: Any, packages: Any) -> tuple[str | None, list[str] | None]:
    """The code, or the distribution names, a snapshot is made from: exactly one of the two,
    with `packages=True` for every package the program lists."""
    if code is not None and packages is not None:
        raise TypeError("make_snapshot() takes code or packages, not both")
    if code is not None:
        return _check_text("code", code), None
    if packages is True:
        return None, None
    if packages is None:
        raise TypeError("make_snapshot() takes code, or packages: a list of names or True")
    if isinstance(packages, (str, bytes, bytearray)) or not isinstance(packages, Iterable):
        raise TypeError(
            f"packages must be an iterable of str or True, not {type(packages).__name__}"
        )
    return None, [_check_text("package", p) for p in packages]


def _raw_host(
    host: Callable[[bytes], bytes | bytearray | memoryview] | None,
) -> Callable[[bytes], bytes | None] | None:
    """The caller's `on_host_call` as wasiverse calls it: an answer, or None for no answer."""
    if host is None:
        return None

    def answer(frame: bytes) -> bytes | None:
        try:
            reply = host(bytes(frame))
        except Exception:
            return None
        return bytes(reply) if isinstance(reply, (bytes, bytearray, memoryview)) else None

    return answer


def make_snapshot(
    program: str,
    code: str | None = None,
    packages: Iterable[str] | bool | None = None,
    *,
    root: str | os.PathLike[str] | bool | None = False,
    grants: Iterable[Grant] = (),
    mounts: Iterable[Mount] = (),
    import_path: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    on_host_call: Callable[[bytes], bytes | bytearray | memoryview] | None = None,
    max_fuel: int | None = None,
    timeout_s: float | None = _UNSET,
    max_memory_bytes: int | None = _UNSET,
    max_output_bytes: int | None = _UNSET,
    max_file_calls: int | None = _UNSET,
    max_open_files: int | None = _UNSET,
    max_staged_bytes: int | None = None,
) -> Snapshot:
    """Run `code`, or import `packages` (`True` for every package the program lists), once in a
    new session of `program`, and keep its memory as a `Snapshot`. Clocks and random bytes are
    fixed while it runs, so nothing of the host's is kept in the snapshot."""
    from wasiverse import _run

    return _make_snapshot(_run.call_params(locals()))


def _make_snapshot(p: Mapping[str, Any]) -> Snapshot:
    from wasiverse import _run

    program, packages = p["program"], p["packages"]
    _validate._check_program(program, entry="make_snapshot")
    checked_code, wanted = _check_snapshot_source(p["code"], packages)
    checked = _check_snapshot_args(p)
    opts = _run.options(
        layout=_run.Layout(checked.root, checked.grants, checked.mounts),
        env=checked.env,
        cwd=None,
        stdin=b"",
        host=checked.host is not None,
        on_output=None,
        output_keep="head",
        limits=checked.limits,
        determinism=None,
        import_path=checked.import_path,
    )
    dispatcher = _run.dispatcher(checked.mounts, checked.limits)

    def serve(req: dict[str, Any]) -> dict[str, Any]:
        return dispatcher.handle_sync(0, req)

    source = (checked_code, wanted, packages is True)
    door = _run.front_door(p)
    native = _run.make_snapshot(door, program, source, opts, serve, _raw_host(checked.host))
    return Snapshot._of(native, _run.place_of(p))


__all__ = [
    "Snapshot",
    "SnapshotFailed",
    "SnapshotMismatch",
    "SnapshotOrigin",
    "make_snapshot",
]
