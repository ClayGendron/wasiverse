"""A `Wasiverse`: a store of programs and a compile cache of the caller's choosing, with every
function of the package as a method."""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Iterable
from typing import Any

from wasiverse import (
    _artifacts,
    _download,
    _packages,
    _run,
    _runner,
    _session,
    _snapshot,
    _wasm_run,
)
from wasiverse._packages import Package
from wasiverse._session import Session
from wasiverse._snapshot import Snapshot
from wasiverse._types import Completed, DownloadedFile, Program


def _bound(fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """The call's arguments as the function of the same name takes them, defaults filled in. A
    keyword it does not take is refused as the function refuses it."""
    try:
        bound = inspect.signature(fn).bind(*args, **kwargs)
    except TypeError as exc:
        raise TypeError(f"{fn.__name__}() {exc}") from None
    bound.apply_defaults()
    return dict(bound.arguments)


class Wasiverse:
    """Programs kept in the store folder `store`, and the modules compiled from them in
    `cache_dir`, or nowhere with `disable_cache=True`. `None` is the default for each:
    `$WASIVERSE_STORE` or the platform's folder for the store, `$WASIVERSE_CACHE` or the
    platform's cache folder for the modules. `pooling=True` keeps instances of at most 1 GiB
    ready in a pool, and a run past the pool's size raises `PoolExhausted`.
    `trust_copied_cache=True` loads compiled programs from a cache copied from another folder or
    host; by default such a cache is not used, and each program is compiled again. A compiled
    program is native code, so copy only a cache you made, from a place only you can write. Each
    method takes what the function of the same name takes."""

    def __init__(
        self,
        store: str | os.PathLike[str] | None = None,
        *,
        cache_dir: str | os.PathLike[str] | None = None,
        disable_cache: bool = False,
        pooling: bool = False,
        trust_copied_cache: bool = False,
    ) -> None:
        if store is not None and not isinstance(store, (str, os.PathLike)):
            raise TypeError(f"store must be a path or None, not {type(store).__name__}")
        if cache_dir is not None and not isinstance(cache_dir, (str, os.PathLike)):
            raise TypeError(f"cache_dir must be a path or None, not {type(cache_dir).__name__}")
        for name, flag in (
            ("disable_cache", disable_cache),
            ("pooling", pooling),
            ("trust_copied_cache", trust_copied_cache),
        ):
            if type(flag) is not bool:
                raise TypeError(f"{name} must be True or False, not {type(flag).__name__}")
        folder = None if store is None else os.path.abspath(os.fspath(store))
        self._place = _run.Place(folder, cache_dir, disable_cache, pooling, trust_copied_cache)

    @property
    def store(self) -> str | None:
        """The store's folder, or None for the default one."""
        return self._place.store

    def __repr__(self) -> str:
        p = self._place
        return (
            f"Wasiverse(store={p.store!r}, cache_dir={p.cache_dir!r}, "
            f"disable_cache={p.disable_cache!r}, pooling={p.pooling!r}, "
            f"trust_copied_cache={p.trust_copied_cache!r})"
        )

    def _params(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        return _run.call_params(_bound(fn, args, kwargs), self._place)

    def download(self, programs: str | Iterable[str], **options: Any) -> list[DownloadedFile]:
        """Download programs into this store."""
        rows = _download.fetch(self._params(_download.download, programs, **options))
        return _download.downloaded_files(rows)

    def run(self, program: str, args: Iterable[str] = (), **options: Any) -> Completed:
        """Run a program from this store."""
        return _runner._run_sync_impl(self._params(_runner.run, program, args, **options))

    async def run_async(self, program: str, args: Iterable[str] = (), **options: Any) -> Completed:
        """Run a program from this store, without blocking."""
        params = self._params(_runner.run_async, program, args, **options)
        executor = params.pop("executor")
        return await _runner._run_async_impl(params, executor)

    def run_wasm(self, wasm: Any, args: Iterable[str] = (), **options: Any) -> Completed:
        """Run a WebAssembly file of the caller's own, with this instance's compiled modules."""
        return _wasm_run._run_wasm_impl(self._params(_wasm_run.run_wasm, wasm, args, **options))

    async def run_wasm_async(
        self, wasm: Any, args: Iterable[str] = (), **options: Any
    ) -> Completed:
        """Run a WebAssembly file of the caller's own, without blocking."""
        params = self._params(_wasm_run.run_wasm_async, wasm, args, **options)
        executor = params.pop("executor")
        return await _wasm_run._run_wasm_async_impl(params, executor)

    def open_session(self, program: str, **options: Any) -> Session:
        """Open a session of a program from this store."""
        return _session.Session._open(self._params(_session.open_session, program, **options))

    def make_snapshot(self, program: str, *args: Any, **options: Any) -> Snapshot:
        """Make a snapshot of a program from this store."""
        return _snapshot._make_snapshot(
            self._params(_snapshot.make_snapshot, program, *args, **options)
        )

    def packages(self, program: str) -> tuple[Package, ...]:
        """List the packages of a program in this store."""
        return _packages._packages(self._params(_packages.packages, program))

    def catalog(self) -> tuple[Program, ...]:
        """List every program, and whether this store holds it."""
        return _artifacts._catalog_of(self._params(_artifacts.catalog))

    def manual(self, name: str) -> str:
        """Return a program's manual."""
        return _artifacts._manual(self._params(_artifacts.manual, name))

    def stats(self) -> dict[str, int]:
        """Return the process's counters."""
        return _runner.stats()
