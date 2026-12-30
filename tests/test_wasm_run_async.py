"""Tests for `wasiverse.run_wasm_async`, and for the synchronous calls refusing async providers."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Mount, _run, _wasm_run

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._stored_modules import (
    AsyncProvider,
    CountingExecutor,
    SyncProvider,
    cat_module,
    run_wasm_both,
    run_wasm_through_async,
    spin_module,
    with_nonce,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

DATA = {"/data.txt": b"hello world\n"}


def test_an_async_provider_at_root_serves_a_stored_module() -> None:
    provider = AsyncProvider(DATA)
    done = run_wasm_through_async(cat_module(), mounts=[Mount(provider, "/")])
    assert done.exit_code == 0 and done.stopped is None
    assert done.stdout == b"hello world\n"
    assert [c for c in provider.calls if c[0] == "read"] == [("read", "/data.txt")]


@pytest.mark.parametrize(
    ("wasm", "limit", "check"),
    [
        (
            spin_module(),
            {"max_fuel": 10_000},
            lambda d: d.stopped == "out of fuel" and d.fuel_used == 10_000,
        ),
        (spin_module(), {"timeout_s": 0.05}, lambda d: d.stopped == "timeout"),
        (cat_module(), {"max_output_bytes": 4}, lambda d: d.exit_code == 0 and d.stdout == b"hell"),
        (cat_module(), {"max_file_calls": 0}, lambda d: d.stopped == "out of file calls"),
        (
            cat_module(open_twice=True),
            {"max_open_files": 1},
            lambda d: d.exit_code == 1 and d.stdout == b"",
        ),
    ],
    ids=["fuel", "timeout_s", "max_output_bytes", "max_file_calls", "max_open_files"],
)
def test_each_limit_gives_the_same_result_through_both_entries(
    wasm: bytes, limit: dict[str, Any], check: Callable[[wasiverse.Completed], bool]
) -> None:
    done = run_wasm_both(wasm, mounts=[Mount(SyncProvider(DATA), "/")], **limit)
    assert check(done), done


def test_the_read_and_the_compile_run_off_the_loop_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[str, int]] = []
    for name in ("_start_wasm", "_load_wasm_bytes"):
        real = getattr(_wasm_run, name)

        def wrapper(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            seen.append((_name, threading.get_ident()))
            return _real(*args, **kwargs)

        monkeypatch.setattr(_wasm_run, name, wrapper)

    async def _run(wasm: Any) -> int:
        await wasiverse.run_wasm_async(wasm, max_fuel=1_000)
        return threading.get_ident()

    stored = tmp_path / "stored.wasm"
    stored.write_bytes(with_nonce(spin_module()))
    for wasm in (with_nonce(spin_module()), stored, str(stored)):
        seen.clear()
        loop_thread = asyncio.run(_run(wasm))
        assert {name for name, _ in seen} == {"_start_wasm", "_load_wasm_bytes"}
        assert all(ident != loop_thread for _, ident in seen)


async def _async_host(request: bytes) -> bytes:
    return request


@pytest.mark.parametrize(
    ("override", "exc", "on_the_executor"),
    [
        ({"args": 5}, TypeError, 0),
        ({"entrypoint": 5}, TypeError, 0),
        ({"entrypoint": ""}, ValueError, 1),
        ({"wasm": 5}, TypeError, 0),
        ({"allow_host_call": 1}, TypeError, 0),
        ({"host": _async_host}, TypeError, 0),
    ],
    ids=["args", "entrypoint-type", "entrypoint-empty", "wasm", "allow_host_call", "async-host"],
)
def test_a_bad_argument_raises_before_the_executor_gets_work(
    override: dict[str, Any], exc: type[BaseException], on_the_executor: int
) -> None:
    """An argument of the wrong kind is refused on the calling thread, so the executor gets no
    work. An empty entrypoint is a value the front door refuses as the run starts, on the
    executor and before the compile, and its refusal reaches the caller who awaits the run."""
    kwargs: dict[str, Any] = {"wasm": with_nonce(spin_module()), **override}
    wasm = kwargs.pop("wasm")
    pool = CountingExecutor()
    before = wasiverse.stats()["compiled"]
    try:
        with pytest.raises(exc) as refused:
            asyncio.run(wasiverse.run_wasm_async(wasm, executor=pool, **kwargs))
    finally:
        pool.shutdown(wait=True)
    assert len(pool.futures) == on_the_executor
    assert type(refused.value) is exc
    if on_the_executor:
        assert str(refused.value) == "entrypoint must not be empty"
        assert pool.futures[0].exception() is refused.value
    assert wasiverse.stats()["compiled"] == before


@pytest.mark.parametrize(("entrypoint", "exc"), [(5, TypeError), ("", ValueError)])
def test_run_wasm_checks_the_entrypoint_before_the_compile(
    entrypoint: Any, exc: type[BaseException]
) -> None:
    wasm = with_nonce(spin_module())
    before = wasiverse.stats()["compiled"]
    with pytest.raises(exc, match="entrypoint"):
        wasiverse.run_wasm(wasm, entrypoint=entrypoint)
    assert wasiverse.stats()["compiled"] == before


def test_a_missing_file_and_a_missing_export_raise_from_the_executors_work(
    tmp_path: Path,
) -> None:
    for wasm, kwargs, exc in (
        (tmp_path / "absent.wasm", {}, FileNotFoundError),
        (with_nonce(spin_module()), {"entrypoint": "no_such_export"}, RuntimeError),
    ):
        pool = CountingExecutor()
        try:
            with pytest.raises(exc):
                asyncio.run(wasiverse.run_wasm_async(wasm, executor=pool, **kwargs))
        finally:
            pool.shutdown(wait=True)
        # The read fails in the executor's only work; the export is missing from the first slice.
        assert pool.futures and pool.futures[-1].exception() is not None


def test_cancelling_a_running_guest_leaves_nothing_behind() -> None:
    provider = AsyncProvider(DATA)
    unlimited: dict[str, Any] = {"max_file_calls": None, "max_open_files": None}

    async def _cancel_after_output() -> tuple[list[tuple[str, str]], wasiverse.Completed]:
        printed = asyncio.Event()
        task = asyncio.create_task(
            wasiverse.run_wasm_async(
                cat_module(repeat=True),
                mounts=[Mount(provider, "/")],
                on_output=lambda _chunk: printed.set(),
                timeout_s=60.0,
                **unlimited,
            )
        )
        await printed.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        calls_at_cancel = list(provider.calls)
        # More work on the same loop and the same pool: twenty file calls of another run, each a
        # round trip through the executor, give a guest that kept running every chance to call.
        later = await wasiverse.run_wasm_async(
            cat_module(repeat=True),
            mounts=[Mount(AsyncProvider(DATA), "/")],
            max_file_calls=20,
            max_open_files=None,
        )
        return calls_at_cancel, later

    calls_at_cancel, later = asyncio.run(_cancel_after_output())
    assert later.stopped == "out of file calls"
    assert ("read", "/data.txt") in calls_at_cancel
    assert provider.calls == calls_at_cancel
    stats = wasiverse.stats()
    assert stats["sessions_open"] == 0
    assert stats["tool_threads_running"] == 0


def test_a_call_that_asks_for_nothing_crosses_to_a_thread_once() -> None:
    """The run starts in its first step, so its start and its step are one piece of work. Under
    load it then waits once for a thread, and holds no memory as it does."""
    pool = CountingExecutor()

    async def main() -> wasiverse.Completed:
        return await wasiverse.run_wasm_async(spin_module(), executor=pool, max_fuel=1_000)

    try:
        assert asyncio.run(main()).stopped == "out of fuel"
    finally:
        pool.shutdown(wait=True)
    assert len(pool.futures) == 1


class RecordedRun:
    """A run that keeps what each of its steps gave."""

    def __init__(self, run: Any, steps: list[dict[str, Any]]) -> None:
        self._run = run
        self._steps = steps

    def step(self, *args: Any) -> dict[str, Any]:
        event: dict[str, Any] = self._run.step(*args)
        self._steps.append(event)
        return event

    def __getattr__(self, name: str) -> Any:
        return getattr(self._run, name)


@pytest.mark.parametrize("compiles", [True, False], ids=["compile-succeeds", "compile-fails"])
def test_a_cancel_during_the_compile_waits_for_it_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, compiles: bool
) -> None:
    entered = threading.Event()
    release = threading.Event()
    real_start = _wasm_run._start_wasm
    steps: list[dict[str, Any]] = []

    def held_start(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(60.0)
        return RecordedRun(real_start(*args, **kwargs), steps)

    monkeypatch.setattr(_wasm_run, "_start_wasm", held_start)
    # A module importing a function the sandbox does not offer fails its compile.
    wasm = with_nonce(spin_module()) if compiles else with_nonce(_bad_import_module())
    pool = CountingExecutor()

    async def _cancel_during_compile() -> None:
        task = asyncio.create_task(wasiverse.run_wasm_async(wasm, executor=pool, max_fuel=1_000))
        await asyncio.to_thread(entered.wait, 60.0)
        task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pool.futures and all(f.done() for f in pool.futures)

    try:
        asyncio.run(_cancel_during_compile())
    finally:
        release.set()
        pool.shutdown(wait=True)
    # The program would use up its little fuel at once, so none of it ran.
    stops = [step["output"]["stopped"] for step in steps]
    assert stops == (["cancelled"] if compiles else [])


def _bad_import_module() -> bytes:
    return bytes.fromhex(
        "0061736d01000000010401600000020c0103656e76046576696c0000070a01065f73746172740000"
    )


def test_an_output_feed_follows_a_stored_module() -> None:
    async def _follow() -> tuple[list[wasiverse.OutputChunk], wasiverse.Completed]:
        feed = wasiverse.OutputFeed()
        task = asyncio.create_task(
            wasiverse.run_wasm_async(
                cat_module(), mounts=[Mount(AsyncProvider(DATA), "/")], on_output=feed
            )
        )
        chunks = [chunk async for chunk in feed.follow(task)]
        return chunks, await task

    chunks, done = asyncio.run(_follow())
    assert done.exit_code == 0
    assert b"".join(c.data for c in chunks if c.stream == "stdout") == done.stdout
    assert done.stdout == b"hello world\n"


@pytest.mark.parametrize("entry", ["run_wasm_async", "run_async"])
def test_a_reused_output_feed_is_refused_before_any_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    entry: str,
) -> None:
    if entry == "run_async":
        request.getfixturevalue("artifacts_ready")
    # A private root is made by tempfile under its default folder; point that at this test's own.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    feed = wasiverse.OutputFeed()
    pool = CountingExecutor()

    def _call() -> Any:
        if entry == "run_wasm_async":
            return wasiverse.run_wasm_async(
                spin_module(), max_fuel=1_000, root=True, on_output=feed, executor=pool
            )
        return wasiverse.run_async(
            "python", ["-c", "pass"], root=True, on_output=feed, executor=pool
        )

    async def _twice() -> tuple[list[Path], int]:
        await _call()
        roots_after_first = sorted(tmp_path.glob("wasiverse-root-*"))
        work_after_first = len(pool.futures)
        with pytest.raises(TypeError, match="OutputFeed"):
            await _call()
        return roots_after_first, work_after_first

    try:
        roots_after_first, work_after_first = asyncio.run(_twice())
    finally:
        pool.shutdown(wait=True)
    assert len(pool.futures) == work_after_first
    assert sorted(tmp_path.glob("wasiverse-root-*")) == roots_after_first == []


def test_a_failed_call_ends_the_feed_it_claimed() -> None:
    async def _follow_a_failure() -> list[wasiverse.OutputChunk]:
        feed = wasiverse.OutputFeed()
        task = asyncio.create_task(wasiverse.run_wasm_async(_bad_import_module(), on_output=feed))
        chunks = [chunk async for chunk in feed.follow(task)]
        with pytest.raises(RuntimeError, match="disallowed import"):
            await task
        assert feed._ended
        return chunks

    assert asyncio.run(_follow_a_failure()) == []


def test_the_compiled_module_cache_is_shared_by_both_entries() -> None:
    entries: list[Callable[..., wasiverse.Completed]] = [
        wasiverse.run_wasm,
        run_wasm_through_async,
    ]
    for first, second in (entries, entries[::-1]):
        wasm = with_nonce(spin_module())
        first(wasm, max_fuel=1_000)
        before = wasiverse.stats()["compiled"]
        second(wasm, max_fuel=1_000)
        assert wasiverse.stats()["compiled"] == before


class _AsyncReadProvider(SyncProvider):
    async def read(self, path: str) -> Any:  # type: ignore[override]
        return self.do_read(path)


def test_the_sync_calls_refuse_an_async_read_before_any_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _AsyncReadProvider(DATA)
    wasm = with_nonce(cat_module())
    before = wasiverse.stats()["compiled"]
    with pytest.raises(TypeError, match=r"mounts\[0\].*'read'.*run_wasm_async"):
        wasiverse.run_wasm(wasm, mounts=[Mount(provider, "/")])
    assert provider.calls == []
    assert wasiverse.stats()["compiled"] == before

    started: list[int] = []

    def counted_start(call: Any) -> Any:
        started.append(1)
        raise AssertionError("the run started")

    monkeypatch.setattr(_run, "start", counted_start)
    with pytest.raises(TypeError, match=r"mounts\[0\].*'read'.*run_async"):
        wasiverse.run("python", ["-c", "pass"], mounts=[Mount(provider, "/data")])
    assert started == []
    assert provider.calls == []


class _AsyncCallable:
    async def __call__(self, path: str) -> Any:
        return wasiverse.Errno.ENOENT


class _AsyncCallableStatProvider(SyncProvider):
    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.stat = _AsyncCallable()  # type: ignore[method-assign,assignment]


class _AsyncWriteHalfProvider(SyncProvider):
    async def write(self, path: str, data: bytes) -> Any:
        return None

    async def mkdir(self, path: str) -> Any:
        return None

    async def remove(self, path: str) -> Any:
        return None

    async def rmdir(self, path: str) -> Any:
        return None

    async def rename(self, src: str, dst: str) -> Any:
        return None


def test_the_refusal_reads_only_the_methods_a_mount_can_reach() -> None:
    with pytest.raises(TypeError, match="'stat'"):
        wasiverse.run_wasm(cat_module(), mounts=[Mount(_AsyncCallableStatProvider(DATA), "/")])

    read_only = _AsyncWriteHalfProvider(DATA)
    done = wasiverse.run_wasm(cat_module(), mounts=[Mount(read_only, "/")])
    assert done.exit_code == 0 and done.stdout == b"hello world\n"

    with pytest.raises(TypeError, match="'write'"):
        wasiverse.run_wasm(
            cat_module(), mounts=[Mount(_AsyncWriteHalfProvider(DATA), "/", writable=True)]
        )


_HANDLE_ALWAYS = (
    "open",
    "read_at",
    "stat_handle",
    "close",
    "readdir_page",
    "stat_path",
    "set_flags",
)
_HANDLE_WRITE = ("write", "set_size", "sync", "mkdir", "remove", "rmdir", "rename")


def _handle_provider_with_async(name: str) -> Any:
    def sync_method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return wasiverse.Errno.ENOTSUP

    async def async_method(self: Any, *args: Any, **kwargs: Any) -> Any:
        return wasiverse.Errno.ENOTSUP

    methods: dict[str, Any] = {m: sync_method for m in _HANDLE_ALWAYS + _HANDLE_WRITE}
    methods[name] = async_method
    return type("HandleProvider", (), methods)()


@pytest.mark.parametrize("name", _HANDLE_ALWAYS)
def test_a_handle_mount_refuses_an_async_method_it_always_reaches(name: str) -> None:
    mount = Mount(_handle_provider_with_async(name), "/h")
    with pytest.raises(TypeError, match=f"'{name}'.*run_wasm_async"):
        wasiverse.run_wasm(spin_module(), mounts=[mount], max_fuel=1_000)


@pytest.mark.parametrize("name", _HANDLE_WRITE)
def test_a_handle_mount_refuses_an_async_write_method_only_when_writable(name: str) -> None:
    read_only = Mount(_handle_provider_with_async(name), "/h")
    done = wasiverse.run_wasm(spin_module(), mounts=[read_only], max_fuel=1_000)
    assert done.stopped == "out of fuel"
    writable = Mount(_handle_provider_with_async(name), "/h", writable=True)
    with pytest.raises(TypeError, match=f"'{name}'.*run_wasm_async"):
        wasiverse.run_wasm(spin_module(), mounts=[writable], max_fuel=1_000)


class _AwaitableAnswerProvider(SyncProvider):
    """`read` is a plain method that returns an awaitable, which no check can see beforehand."""

    async def _later(self, path: str) -> Any:
        return self.do_read(path)

    def read(self, path: str) -> Any:
        return self._later(path)


def test_what_cannot_be_known_beforehand_keeps_its_recorded_fault() -> None:
    done = wasiverse.run_wasm(cat_module(), mounts=[Mount(_AwaitableAnswerProvider(DATA), "/")])
    assert done.exit_code != 0
    faults = [(f.method, f.error) for f in done.files.faults]
    assert faults == [("open", "read: bad answer: coroutine")]


def test_a_session_over_an_async_provider_runs_async_as_before(artifacts_ready: Path) -> None:
    provider = AsyncProvider(DATA)

    async def _turn() -> wasiverse.Completed:
        with wasiverse.open_session("python", mounts=[Mount(provider, "/data")]) as sess:
            return await sess.run_async("print(open('/data/data.txt').read(), end='')\n")

    done = asyncio.run(_turn())
    assert done.exit_code == 0 and done.stdout == b"hello world\n"
    assert ("read", "/data.txt") in provider.calls
