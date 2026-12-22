"""Sessions, snapshots, and `run_wasm`: what they refuse, and what they hold while a tool or a
callback is still running."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
import wasiverse
import wasmtime
from wasiverse._process import process
from wasiverse.tools import tool

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._stored_modules import raises_both, run_wasm_both

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def test_a_failed_save_is_an_oserror_in_the_systems_words(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """No words of the engine's come before the system's own."""
    snapshot = wasiverse.make_snapshot("python", "x = 1\n")
    with pytest.raises(OSError) as too_long:
        snapshot.save(tmp_path / ("n" * 300))
    assert "os error" in str(too_long.value)
    assert not str(too_long.value).startswith("I/O error")


def test_a_session_awaits_an_async_tool(artifacts_ready: Path) -> None:
    @tool
    async def double(n: int) -> int:
        """Double n asynchronously."""
        await asyncio.sleep(0)
        return n * 2

    with wasiverse.open_session("python", tools=[double]) as sess:
        turn = asyncio.run(sess.run_async("from host import tools; print(tools.double(n=21))\n"))
    assert turn.exit_code == 0 and turn.stdout.strip() == b"42"


def test_a_turn_sets_fuel_in_a_session_opened_without_it(artifacts_ready: Path) -> None:
    """A session opened with no fuel limit takes one for a turn: the turn that loops forever
    stops out of fuel, and a turn before it with no limit runs to its end."""
    with wasiverse.open_session("python") as sess:
        first = sess.run("print(sum(range(10)))\n")
        assert (first.exit_code, first.stdout) == (0, b"45\n")
        stopped = sess.run("while True:\n    pass\n", max_fuel=1_000_000)
        assert stopped.stopped == "out of fuel"
        assert stopped.fuel_used is None or stopped.fuel_used <= 1_000_000


def test_a_snapshot_whose_code_ends_the_program_says_it_exited(artifacts_ready: Path) -> None:
    """Code that ends the program outright did not stop at a limit: the refusal says it exited,
    with its status, as it does for code that raises."""
    with pytest.raises(wasiverse.SnapshotFailed) as refused:
        wasiverse.make_snapshot("python", "import os\nos._exit(3)\n")
    assert refused.value.reason == "exit"
    assert str(refused.value) == "snapshot failed (exit): the code exited with status 3"
    done = refused.value.completed
    assert done is not None
    assert (done.exit_code, done.stopped) == (3, None)


def test_make_snapshot_from_code_and_from_packages(artifacts_ready: Path, tmp_path: Path) -> None:
    snap = wasiverse.make_snapshot("python", "PRELUDE_N = 77\n")
    assert snap.origin.made_from == "code"
    assert snap.origin.code_fuel_used is not None and snap.origin.code_fuel_used > 0

    out = wasiverse.run("python", ["-c", "print(PRELUDE_N)"], snapshot=snap)
    assert out.exit_code == 0 and out.stdout.strip() == b"77"
    assert out.snapshot_memory_sha256 == snap.origin.memory_sha256

    # Corrupt file must raise SnapshotMismatch.
    bad = tmp_path / "bad.wpsnap"
    bad.write_bytes(b"not a snapshot\n")
    bad.chmod(0o600)
    with pytest.raises(wasiverse.SnapshotMismatch):
        wasiverse.Snapshot.load(bad)

    # A snapshot of a fast pure-Python package.
    pkg_snap = wasiverse.make_snapshot("python", packages=["json"])
    out2 = wasiverse.run("python", ["-c", "print(json.dumps([1, 2]))"], snapshot=pkg_snap)
    assert out2.exit_code == 0 and out2.stdout.strip() == b"[1, 2]"


def test_run_wasm_runs_a_binary_and_refuses_an_import_from_outside_wasi(tmp_path: Path) -> None:
    exits_7 = wasmtime.wat2wasm(
        """(module
          (import "wasi_snapshot_preview1" "proc_exit" (func $exit (param i32)))
          (memory (export "memory") 1)
          (func (export "_start") i32.const 7 call $exit))"""
    )
    done = run_wasm_both(bytes(exits_7))
    assert done.exit_code == 7
    assert done.stopped is None

    outside = wasmtime.wat2wasm(
        '(module (import "env" "evil" (func $e)) (export "_start" (func $e)))'
    )
    raises_both(RuntimeError, "disallowed import", bytes(outside))


def test_a_snapshot_over_the_memory_limit_is_a_value_error(artifacts_ready: Path) -> None:
    # A snapshot over the memory limit is a limit passed, not another program's snapshot.
    snap = wasiverse.make_snapshot("python", "M = 1\n")
    with pytest.raises(ValueError, match="exceeds the memory limit") as over:
        wasiverse.run("python", ["-c", "print(M)"], snapshot=snap, max_memory_bytes=1024 * 1024)
    assert not isinstance(over.value, wasiverse.SnapshotMismatch)
    with pytest.raises(ValueError, match="exceeds the memory limit") as over:
        wasiverse.open_session("python", snapshot=snap, max_memory_bytes=1024 * 1024)
    assert not isinstance(over.value, wasiverse.SnapshotMismatch)


def test_session_mid_turn_close_returns_and_the_root_goes_once_the_turn_lets_go(
    artifacts_ready: Path,
) -> None:
    """A close from another thread while the turn waits on the caller's callback ends the session
    at once. The private root stays while the turn still holds the session, and goes with it."""
    in_cb = threading.Event()
    release_cb = threading.Event()
    observed: dict[str, object] = {}

    def _host(req: bytes) -> bytes:
        in_cb.set()
        release_cb.wait(30.0)
        return b"ok"

    sess = wasiverse.open_session("python", root=True, on_host_call=_host)
    priv_path = sess._private_root.path if sess._private_root is not None else None
    assert priv_path is not None and priv_path.is_dir()

    def _run_turn() -> None:
        # Only the words are kept: an exception would hold the turn's frames, and the session.
        try:
            observed["res"] = sess.run("import _host; _host.call(b'hi')\n").stopped
        except wasiverse.SessionEnded as e:
            observed["res"] = str(e)

    turn_t = threading.Thread(target=_run_turn)
    turn_t.start()
    assert in_cb.wait(30.0)

    close_t = threading.Thread(target=sess.close)
    close_t.start()
    close_t.join(30.0)
    # The close returned while the callback still waits, and the session ended then.
    assert not close_t.is_alive()
    assert not release_cb.is_set()
    assert sess.ended_reason == "closed"
    # The turn still holds the session, so its private root is still there.
    assert priv_path.is_dir()

    release_cb.set()
    turn_t.join(timeout=30.0)
    assert not turn_t.is_alive()
    assert observed["res"] == "the session has ended: closed"
    assert not priv_path.exists()
    assert sess.ended_reason == "closed"


def test_session_abandoned_tool_limit_holds_across_turns(artifacts_ready: Path) -> None:
    fake_now = [200.0]
    release = threading.Event()
    entered_count = [0]

    def _clock() -> float:
        if entered_count[0] > 0:
            fake_now[0] += 15.0
        return fake_now[0]

    process().clock = _clock

    @tool(timeout_s=10.0)
    def stuck() -> str:
        """Signal entry so injectable clock advances past timeout_s, then block until released."""
        entered_count[0] += 1
        release.wait(5.0)
        return "done"

    try:
        with wasiverse.open_session(
            "python", tools=[stuck], idle_timeout_s=None, lifetime_s=None, timeout_s=None
        ) as sess:
            for _ in range(4):
                r = sess.run(
                    "from host import tools\n"
                    "try:\n"
                    "    tools.stuck()\n"
                    "except Exception as e:\n"
                    "    print(e)\n"
                )
                assert r.exit_code == 0
                assert b"timed out" in r.stdout
            fifth = sess.run(
                "from host import tools\n"
                "try:\n"
                "    tools.stuck()\n"
                "except Exception as e:\n"
                "    print(e)\n"
            )
            assert fifth.exit_code == 0
            assert b"4 earlier tool calls are still running" in fifth.stdout
            assert entered_count[0] == 4
    finally:
        release.set()


def test_calls_left_running_free_their_places_when_they_end(artifacts_ready: Path) -> None:
    """Four tool calls time out in a session and are left running. Once their functions finish,
    the front door hears it, and the next turn's tool call is served."""
    fake_now = [300.0]
    release = threading.Event()
    stuck_in = [0]
    ended = threading.Semaphore(0)

    def _clock() -> float:
        if stuck_in[0] > 0 and not release.is_set():
            fake_now[0] += 15.0
        return fake_now[0]

    process().clock = _clock

    @tool(timeout_s=10.0)
    def stuck(n: int) -> str:
        """Block until released when n is zero; answer at once otherwise."""
        if n == 0:
            stuck_in[0] += 1
            try:
                release.wait(30.0)
            finally:
                ended.release()
        return f"served {n}"

    code = (
        "from host import tools\n"
        "try:\n"
        "    print(tools.stuck(n=N))\n"
        "except Exception as e:\n"
        "    print(e)\n"
    )
    try:
        with wasiverse.open_session(
            "python", tools=[stuck], idle_timeout_s=None, lifetime_s=None, timeout_s=None
        ) as sess:
            for _ in range(4):
                r = sess.run(code.replace("N", "0"))
                assert b"timed out" in r.stdout
            release.set()
            for _ in range(4):
                assert ended.acquire(timeout=30.0)
            # Each call's thread says the call ended as the thread ends, just after the function.
            for _ in range(500):
                if wasiverse.stats()["tool_threads_running"] == 0:
                    break
                threading.Event().wait(0.01)
            served = sess.run(code.replace("N", "7"))
            assert served.stdout == b"served 7\n", served.stdout
            assert served.tools is not None and served.tools.outcomes[-1].outcome == "ok"
    finally:
        release.set()


def test_run_wasm_protects_artifacts_and_validates_memory_and_determinism(
    artifacts_ready: Path,
) -> None:
    minimal_wasm = bytes(wasmtime.wat2wasm('(module (func (export "_start")))'))
    raises_both(
        ValueError,
        "overlap",
        minimal_wasm,
        grants=[wasiverse.Grant(artifacts_ready, "/bad", writable=True)],
    )
    raises_both(
        ValueError,
        r"^max_memory_bytes cannot exceed 4 GiB \(4294967296\)$",
        minimal_wasm,
        max_memory_bytes=(4 << 30) + 1,
    )
    raises_both(TypeError, "Determinism", minimal_wasm, determinism="bad")


def test_a_sync_tool_in_an_async_run_that_finished_is_never_called_timed_out(
    artifacts_ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool's thread wakes the loop before it records its outcome. Here the thread holds
    between the two until the loop has decided, which is the order a busy machine sometimes
    gives: the call finished, so its answer is the tool's, not a timeout."""
    from wasiverse import _door_tools

    abandoned = []
    real = _door_tools._Call

    class HeldCall(real):  # type: ignore[misc, valid-type]
        def __init__(self, running: object) -> None:
            super().__init__(running)
            self.decided = threading.Event()

        def start(self, work):  # type: ignore[no-untyped-def]
            def held():  # type: ignore[no-untyped-def]
                out = work()
                self.decided.wait(2.0)
                return out

            super().start(held)

        def abandon(self, run, answer):  # type: ignore[no-untyped-def]
            abandoned.append(answer)
            self.decided.set()
            return bool(super().abandon(run, answer))

    monkeypatch.setattr(_door_tools, "_Call", HeldCall)

    @tool
    def plain(n: int) -> str:
        """Answer at once."""
        return f"served {n}"

    code = "from host import tools\nprint(tools.plain(n=3))\n"
    done = asyncio.run(wasiverse.run_async("python", ["-c", code], tools=[plain], timeout_s=None))
    assert done.stdout == b"served 3\n", done
    assert abandoned == []


def test_an_integer_too_wide_for_python_is_answered_and_the_session_goes_on(
    artifacts_ready: Path,
) -> None:
    """A 5,000-digit integer is past the digits Python's int reads. The call gets an answer,
    never an exception in the host, in a run and in a session that then serves another turn."""
    calls = []

    @tool
    def wide(n: int) -> str:
        """Take any integer."""
        calls.append(n)
        return "took it"

    # The library's own client refuses such an integer, so the program writes the frame itself.
    code = (
        "import importlib, sys\n"
        "sys.set_int_max_str_digits(0)\n"
        "frames = importlib.import_module('host.tools')\n"
        "print(frames._exchange({'op': 'call', 'tool': 'wide', 'args': {'n': int('9' * 5000)}}))\n"
    )
    done = wasiverse.run("python", ["-c", code], tools=[wide])
    assert done.exit_code == 0, done
    assert b"took it" not in done.stdout
    refused = [o.outcome for o in done.tools.outcomes if o.outcome != "ok"]
    assert refused in (["protocol"], ["invalid_arguments"]), done
    with wasiverse.open_session("python", tools=[wide]) as sess:
        r = sess.run(code)
        assert [o.outcome for o in r.tools.outcomes if o.outcome != "ok"] == refused
        assert sess.run("from host import tools\nprint(tools.wide(n=2))\n").stdout == b"took it\n"
    assert calls == [2]
