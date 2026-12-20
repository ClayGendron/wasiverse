"""Regression checks for default disk caching, embedded catalog resolution, and >1 GiB memory."""

from __future__ import annotations

import asyncio
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _artifacts, _native
from wasiverse._process import process
from wasiverse.tools import tool

from tests._fixtures import (
    _skip_or_fail,
    _wasiverse_test_env,
    artifacts_ready,
    release_tag,
    require_built_guest,
)
from tests._stored_modules import run_wasm_both
from tests.test_grants_and_mounts import _RenamingHandles

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

REPO_ROOT = Path(__file__).resolve().parent.parent
GUESTS_DIR = REPO_ROOT / "build" / "guests"


def _skip_without_python() -> None:
    if not {p.name: p.downloaded for p in wasiverse.catalog()}.get("python"):
        _skip_or_fail("Python guest artifacts not staged")


def _minimal_wasm_with_initial_pages(pages: int) -> bytes:
    """Encode a minimal valid WASI command module requesting `pages` initial 64 KiB memory pages."""

    def uleb(n: int) -> bytes:
        out = bytearray()
        while True:
            byte = n & 0x7F
            n >>= 7
            if n:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                return bytes(out)

    def section(sec_id: int, payload: bytes) -> bytes:
        return bytes([sec_id]) + uleb(len(payload)) + payload

    # Type section: () -> ()
    type_sec = section(1, bytes([1, 0x60, 0x00, 0x00]))
    # Function section: 1 function of type 0
    func_sec = section(3, bytes([1, 0]))
    # Memory section: 1 memory with min=pages (no max)
    mem_sec = section(5, bytes([1, 0x00]) + uleb(pages))
    # Export section: export "memory" (mem 0) and "_start" (func 0)
    exp_mem = bytes([6]) + b"memory" + bytes([0x02, 0x00])
    exp_start = bytes([6]) + b"_start" + bytes([0x00, 0x00])
    export_sec = section(7, bytes([2]) + exp_mem + exp_start)
    # Code section: 1 empty body (0 locals, end)
    code_sec = section(10, bytes([1, 2, 0x00, 0x0B]))
    return b"\x00asm\x01\x00\x00\x00" + type_sec + func_sec + mem_sec + export_sec + code_sec


def test_default_disk_cache_enabled_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """When WASIVERSE_CACHE and WASI_PYTHON_CACHE are unset, a call keeps the disk cache on, in
    the platform's default folder; `cache_dir=False` turns it off."""
    monkeypatch.delenv("WASIVERSE_CACHE", raising=False)
    monkeypatch.delenv("WASI_PYTHON_CACHE", raising=False)
    explicit_dir, disable_cache = _artifacts.resolve_cache_dir(None)
    assert explicit_dir is None
    assert disable_cache is False
    resolved = _native.native_default_cache_dir()
    assert resolved is not None and len(resolved) > 0
    assert _artifacts.resolve_cache_dir(False) == (None, True)


def test_embedded_catalog_resolves_aliases_artifact_store_layout_and_refuses_tamper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Non-Python catalog programs resolve from embedded manifest, aliases, and pinned SHA-256."""
    awk_src = GUESTS_DIR / "awk.wasm"
    utils_src = GUESTS_DIR / "wasiverse-utils.wasm"
    js_src = GUESTS_DIR / "js.wasm"
    for guest, src in (("awk", awk_src), ("utils", utils_src), ("js", js_src)):
        require_built_guest(guest, (src.name,), GUESTS_DIR)

    # Stage an ArtifactStore layout (<root>/<release tag>/<local_path>) with zero repo fallback.
    store_root = tmp_path / "store"
    for rel, src in (
        (f"{release_tag('awk')}/awk/awk.wasm", awk_src),
        (f"{release_tag('utils')}/utils/wasiverse-utils.wasm", utils_src),
        (f"{release_tag('js')}/js/js.wasm", js_src),
    ):
        dest = store_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

    monkeypatch.setenv("WASIVERSE_STORE", str(store_root))

    program_of = {alias: p.name for p in wasiverse.catalog() for alias in p.aliases}
    assert program_of["python3"] == "python"
    assert program_of["node"] == "js"
    assert program_of["jaq"] == "jq"
    assert program_of["diff"] == "utils"

    # Run canonical name ("awk"), multicall alias ("base64" -> utils), and host-door ("node").
    r_awk = wasiverse.run("awk", ["BEGIN { print 6 * 7 }"])
    assert r_awk.exit_code == 0 and r_awk.stdout == b"42\n"

    r_b64 = wasiverse.run("base64", [], stdin=b"hello")
    assert r_b64.exit_code == 0 and r_b64.stdout.strip() == b"aGVsbG8="

    r_node = wasiverse.run("node", ["-e", "console.log(21 * 2)"])
    assert r_node.exit_code == 0 and r_node.stdout.strip() == b"42"

    # Tampering a staged guest binary must fail pinned SHA-256 verification cleanly.
    tampered_awk = store_root / release_tag("awk") / "awk" / "awk.wasm"
    data = bytearray(tampered_awk.read_bytes())
    data[-1] ^= 0xFF
    tampered_awk.write_bytes(bytes(data))
    with pytest.raises(wasiverse.NotDownloaded):
        wasiverse.run("awk", ["BEGIN { print 1 }"])


def test_perl_program_mounts_stdlib_and_runs_from_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run of perl uses perl-reactor.wasm and verifies + mounts perl-lib.zip."""
    perl_rx = GUESTS_DIR / "perl-reactor.wasm"
    perl_lib = GUESTS_DIR / "perl-lib.zip"
    require_built_guest("perl", (perl_rx.name, perl_lib.name), GUESTS_DIR)

    store_root = tmp_path / "perl-store"
    for rel, src in (
        (f"{release_tag('perl')}/perl/perl-reactor.wasm", perl_rx),
        (f"{release_tag('perl')}/perl/perl-lib.zip", perl_lib),
    ):
        dest = store_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

    monkeypatch.setenv("WASIVERSE_STORE", str(store_root))

    r = wasiverse.run("perl", ["-e", "use Cpanel::JSON::XS; print encode_json([6*7]);"])
    assert r.exit_code == 0 and not r.stopped and r.stdout == b"[42]"


def test_run_wasm_above_one_gib_routes_to_on_demand_engine() -> None:
    """Explicit max_memory_bytes between 1 GiB and 4 GiB (or None) bypasses the 1 GiB pooling
    cap."""
    # 16385 pages = 1,073,807,360 bytes (just above the 1 GiB pooling ceiling of 16384 pages).
    wasm_above_1gib = _minimal_wasm_with_initial_pages(16385)

    r_2gib = run_wasm_both(wasm_above_1gib, max_memory_bytes=2 * 1024**3)
    assert r_2gib.exit_code == 0 and r_2gib.stopped is None

    r_uncapped = run_wasm_both(wasm_above_1gib, max_memory_bytes=None)
    assert r_uncapped.exit_code == 0 and r_uncapped.stopped is None


def test_sync_sleep_enforces_deadline() -> None:
    """Synchronous wasiverse.run() bounds HostRequest::Sleep by timeout_s and reports deadline."""
    _skip_without_python()
    res = wasiverse.run(
        "python",
        ["-c", "from time import sleep as _guest_sleep; _guest_sleep(10)"],
        timeout_s=0.15,
    )
    assert res.exit_code is None
    assert res.stopped == "timeout"


def test_readonly_grant_and_mount_raise_eperm_and_colon_allowed_on_posix(tmp_path: Path) -> None:
    """Read-only grants/mounts return EPERM; virtual mounts refuse ':', POSIX grants allow ':'."""
    _skip_without_python()
    import os

    ro_dir = tmp_path / "ro"
    rw_dir = tmp_path / "rw"
    ro_dir.mkdir()
    rw_dir.mkdir()
    (ro_dir / "note.txt").write_text("hi", encoding="utf-8")

    class _RoProvider:
        def stat(self, p: str) -> wasiverse.Stat | wasiverse.Errno:
            if p == "/":
                return wasiverse.Stat("dir", 0, 0)
            if p == "/ok.txt":
                return wasiverse.Stat("file", 2, 0)
            return wasiverse.Errno.ENOENT

        def list(self, _p: str) -> list[tuple[str, str]]:
            return [("ok.txt", "file")]

        def read(self, p: str) -> bytes | wasiverse.Errno:
            return b"ok" if p == "/ok.txt" else wasiverse.Errno.ENOENT

    code = (
        "import errno\n"
        "for path in ('/ro/out.txt', '/virt/out.txt'):\n"
        "    try:\n"
        "        open(path, 'w').write('x')\n"
        "        raise SystemExit(10)\n"
        "    except PermissionError as e:\n"
        "        assert e.errno == errno.EPERM, (path, e.errno)\n"
        "assert open('/virt/ok.txt').read() == 'ok'\n"
        "try:\n"
        "    open('/virt/C:x')\n"
        "    raise SystemExit(11)\n"
        "except OSError as e:\n"
        "    assert e.errno == errno.EINVAL, e.errno\n"
    )
    if os.name != "nt":
        code += (
            "open('/rw/f:1.txt', 'w').write('yes')\nassert open('/rw/f:1.txt').read() == 'yes'\n"
        )
    res = wasiverse.run(
        "python",
        ["-c", code],
        grants=[
            wasiverse.Grant(ro_dir, "/ro", writable=False),
            wasiverse.Grant(rw_dir, "/rw", writable=True),
        ],
        mounts=[wasiverse.Mount(_RoProvider(), "/virt", writable=False)],
    )
    assert res.exit_code == 0, res.stderr


def test_builtin_stdlib_mounts_excluded_from_max_file_calls(tmp_path: Path) -> None:
    """Built-in Python stdlib mounts do not consume the caller's max_file_calls budget."""
    _skip_without_python()
    data = tmp_path / "data"
    data.mkdir()
    (data / "f.txt").write_text("42", encoding="utf-8")

    # Importing stdlib modules and reading one granted file must fit within a small call budget.
    ok = wasiverse.run(
        "python",
        ["-c", "import json; print(json.loads(open('/data/f.txt').read()))"],
        grants=[wasiverse.Grant(data, "/data", writable=False)],
        max_file_calls=10,
    )
    assert ok.exit_code == 0 and ok.stdout.strip() == b"42", ok.stderr

    # Exceeding max_file_calls on the user grant must still trap.
    trapped = wasiverse.run(
        "python",
        ["-c", "for _ in range(20): open('/data/f.txt').read()"],
        grants=[wasiverse.Grant(data, "/data", writable=False)],
        max_file_calls=5,
    )
    assert trapped.exit_code is None
    assert trapped.stopped == "out of file calls"


def test_unclosed_session_cleans_up_private_root_on_gc() -> None:
    """An abandoned open_session("python", root=True) removes its temporary root directory on GC."""
    _skip_without_python()
    import gc

    sess = wasiverse.open_session("python", root=True)
    assert sess._private_root is not None
    root_path = sess._private_root.path
    assert root_path.is_dir()
    # Unregister from process session table so GC can collect the abandoned reference cleanly.
    process().unregister_session(sess)
    del sess
    gc.collect()
    assert not root_path.exists()


def test_session_turn_none_overrides_and_lifetime_cap() -> None:
    """Explicit None on Session.run() lifts session defaults while lifetime_s still caps turns."""
    _skip_without_python()

    with wasiverse.open_session("python", timeout_s=0.15) as sess:
        # Default turn inherits session timeout_s=0.15 and traps.
        bounded = sess.run("from time import sleep as _s; _s(5)")
        assert bounded.exit_code is None
        assert bounded.stopped == "timeout"

    with wasiverse.open_session("python", timeout_s=0.15) as sess:
        # Explicit timeout_s=None lifts the session's 0.15s default so a 0.25s sleep completes.
        lifted = sess.run("from time import sleep as _s; _s(0.25); print('lifted')", timeout_s=None)
        assert lifted.exit_code == 0, lifted.stderr
        assert lifted.stdout.strip() == b"lifted"

    with wasiverse.open_session("python", lifetime_s=0.25, timeout_s=5.0) as sess:
        # Even with explicit timeout_s=None, remaining session lifetime_s still bounds the turn.
        capped = sess.run("from time import sleep as _s; _s(5)", timeout_s=None)
        assert capped.exit_code is None
        assert capped.stopped == "timeout"

    with wasiverse.open_session("python", max_fuel=50_000) as sess:
        trapped = sess.run("sum(range(50_000))")
        assert trapped.exit_code is None
        assert trapped.stopped == "out of fuel"

    with wasiverse.open_session("python", max_fuel=50_000) as sess:
        uncapped = sess.run("print(sum(range(50_000)))", max_fuel=None)
        assert uncapped.exit_code == 0, uncapped.stderr
        assert uncapped.stdout.strip() == b"1249975000"


def test_a_sessions_lifetime_ends_a_turns_wait_on_a_tool() -> None:
    """A tool still running when the session's lifetime runs out is given up on there, as one
    running past the turn's deadline is, though the turn and the session name no deadline."""
    _skip_without_python()
    release = threading.Event()
    returned = threading.Event()

    @tool
    def held() -> int:
        """Wait until the test lets go."""
        release.wait(20)
        returned.set()
        return 1

    code = (
        "from host import tools\n"
        "try:\n"
        "    tools.held()\n"
        "except Exception as e:\n"
        "    print(type(e).__name__)\n"
    )
    try:
        with wasiverse.open_session("python", tools=[held], lifetime_s=1.0, timeout_s=None) as sess:
            done = sess.run(code)
            # The turn came back while the tool still waited, so the lifetime ended the wait and
            # the tool's own return did not.
            waited_for_the_tool = returned.is_set()
    finally:
        release.set()
    assert not waited_for_the_tool, (done.stopped, done.stdout)
    # The program is told the call timed out a moment before the lifetime stops it. Whether it
    # prints that before it is stopped is the host's timing, so either ending is right.
    assert done.stdout == b"ToolTimeout\n" or done.stopped == "timeout", (
        done.stopped,
        done.stdout,
        done.stderr,
    )


HELD_CALL = (
    "from host import tools\n"
    "try:\n"
    "    tools.held()\n"
    "except Exception as e:\n"
    "    print(type(e).__name__)\n"
)


@pytest.mark.parametrize("turn", ["sync turn", "async turn, sync tool", "async turn, async tool"])
def test_a_close_from_another_thread_ends_a_turns_wait_on_a_tool(turn: str) -> None:
    """A session closed from a second thread while its turn waits on a tool that has no limit,
    in a turn with no deadline: close returns, the turn ends without the tool's answer, and the
    tool is left to finish."""
    _skip_without_python()
    entered = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def held_sync() -> int:
        """Wait until the test lets go."""
        entered.set()
        release.wait(30)
        returned.set()
        return 1

    async def held_async() -> int:
        """Wait until the test lets go."""
        entered.set()
        for _ in range(3000):  # a backstop of thirty seconds, in slices
            if release.is_set():
                break
            await asyncio.sleep(0.01)
        returned.set()
        return 1

    held = tool(name="held")(held_async if turn.endswith("async tool") else held_sync)
    sess = wasiverse.open_session("python", tools=[held], timeout_s=None)
    closed = threading.Event()

    def close_once_the_tool_waits() -> None:
        if entered.wait(30):
            sess.close()
            closed.set()

    closer = threading.Thread(target=close_once_the_tool_waits, daemon=True)
    closer.start()
    ended: list[object] = []
    try:
        try:
            if turn == "sync turn":
                ended.append(sess.run(HELD_CALL))
            else:
                ended.append(asyncio.run(sess.run_async(HELD_CALL)))
        except wasiverse.SessionEnded as e:
            ended.append(e)
        # The turn came back while the tool still waited: the close ended the wait.
        waited_for_the_tool = returned.is_set()
        closer.join(30)
        closed_before_release = closed.is_set()
    finally:
        release.set()
        closer.join(30)
    assert not waited_for_the_tool, ended
    assert closed_before_release
    assert sess.ended_reason == "closed"
    [answer] = ended
    assert isinstance(answer, wasiverse.SessionEnded) or answer.stopped == "cancelled", answer


class _HeldClose(_RenamingHandles):
    """A writable mount by open handle whose close of a file waits until the test lets go,
    after it says it was asked. A close's hand-over of a turn closes the files the turn left
    open, on the closer's thread, so this holds the close while it runs the turn."""

    def __init__(self) -> None:
        super().__init__()
        self.asked = threading.Event()
        self.release = threading.Event()

    def close(self, handle: int, **kw: Any) -> None:
        self.asked.set()
        self.release.wait(30)
        super().close(handle, **kw)


@pytest.mark.parametrize("turn", ["sync turn", "async turn, sync tool", "async turn, async tool"])
def test_a_turn_whose_tool_call_a_close_took_over_is_told_the_session_ended(
    turn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close from a second thread takes over a turn that waits on a tool: it answers the call
    itself and runs the turn to its end, held here in its close of a file the turn left open.
    The turn's own wait sees the close only then, so its answer comes while the close runs the
    turn: it is told the session ended, never that a step is in flight, and the call is left to
    finish."""
    _skip_without_python()
    from wasiverse import _door_tools

    entered = threading.Event()
    release = threading.Event()
    mount = _HeldClose()

    def held_sync() -> int:
        """Wait until the test lets go."""
        entered.set()
        release.wait(30)
        return 1

    async def held_async() -> int:
        """Wait until the test lets go."""
        entered.set()
        for _ in range(3000):  # a backstop of thirty seconds, in slices
            if release.is_set():
                break
            await asyncio.sleep(0.01)
        return 1

    seen = _door_tools.DoorTools._is_cancelled
    monkeypatch.setattr(
        _door_tools.DoorTools, "_is_cancelled", lambda self: mount.asked.is_set() and seen(self)
    )
    held = tool(name="held")(held_async if turn.endswith("async tool") else held_sync)
    before = wasiverse.stats()["tool_calls_left_running"]
    sess = wasiverse.open_session(
        "python", tools=[held], mounts=[wasiverse.Mount(mount, "/m", writable=True)], timeout_s=None
    )
    code = "f = open('/m/out', 'w')\n" + HELD_CALL
    closer = threading.Thread(target=lambda: entered.wait(30) and sess.close(), daemon=True)
    closer.start()
    ended: list[object] = []
    try:
        try:
            if turn == "sync turn":
                ended.append(sess.run(code))
            else:
                ended.append(asyncio.run(sess.run_async(code)))
        except wasiverse.SessionEnded as e:
            ended.append(e)
        # The close held the turn in the mount while the turn's own answer came.
        close_held_the_turn = mount.asked.is_set() and closer.is_alive()
        left = wasiverse.stats()["tool_calls_left_running"]
    finally:
        mount.release.set()
        release.set()
        closer.join(30)
    assert close_held_the_turn, ended
    [answer] = ended
    assert isinstance(answer, wasiverse.SessionEnded) and answer.reason == "closed", answer
    # The close answered the call and left it running, and it is counted until it ends.
    # An async tool runs on the turn's own loop, which `asyncio.run` ends with the turn: its call is
    # cancelled there, and has ended already.
    assert left == before + (0 if turn.endswith("async tool") else 1)
    for _ in range(3000):
        if wasiverse.stats()["tool_calls_left_running"] == before:
            break
        threading.Event().wait(0.01)
    assert wasiverse.stats()["tool_calls_left_running"] == before
    assert sess.ended_reason == "closed"


def test_abandoned_session_runs_guest_shutdown_on_gc(tmp_path: Path) -> None:
    """Garbage-collecting an unclosed Session runs guest shutdown so atexit handlers flush."""
    _skip_without_python()
    import gc

    out = tmp_path / "out"
    out.mkdir()
    sess = wasiverse.open_session("python", grants=[wasiverse.Grant(out, "/out", writable=True)])
    res = sess.run(
        "import atexit\n"
        "def _flush():\n"
        "    open('/out/atexit.txt', 'w').write('flushed')\n"
        "atexit.register(_flush)\n"
    )
    assert res.exit_code == 0, res.stderr
    assert not (out / "atexit.txt").exists()
    del sess
    gc.collect()
    assert (out / "atexit.txt").read_text(encoding="utf-8") == "flushed"


def test_a_forked_child_leaves_the_parents_warning_bridge_alone() -> None:
    """A forked child neither installs the warning bridge again nor clears it at its exit. The
    parent's bridge is still in place in the child, and setting it takes a lock that a thread of
    the parent may have held at the fork."""
    import os

    from wasiverse import _process

    if not hasattr(os, "fork"):
        pytest.skip("os.fork not available on this platform")

    native = _process.process().load_native()
    real = native.native_set_warning_callback
    calls: list[object] = []
    native.native_set_warning_callback = calls.append
    try:
        pid = os.fork()
        if pid == 0:
            code = 99
            try:
                state = _process.process()
                state.load_native()
                state.shutdown_all()
                code = len(calls)
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
    finally:
        native.native_set_warning_callback = real
    assert os.WIFEXITED(status), f"child did not exit cleanly: status={status}"
    assert os.WEXITSTATUS(status) == 0, (
        f"the child set the warning bridge {os.WEXITSTATUS(status)} time(s)"
    )


def test_a_forked_child_that_steps_its_parents_run_is_refused_and_the_run_goes_on() -> None:
    """A child forked inside an output callback returns into the loop that drives the run. Its
    step is refused in the front door's words, and nothing of the run is ended there: the
    parent's private root folder stays, and the parent's program finishes."""
    import glob
    import os
    import tempfile

    _skip_without_python()
    if not hasattr(os, "fork"):
        pytest.skip("os.fork not available on this platform")

    parent = os.getpid()

    def roots() -> list[str]:
        return sorted(glob.glob(os.path.join(tempfile.gettempdir(), f"wasiverse-root-{parent}-*")))

    seen: dict[str, object] = {}

    def on_output(_chunk: object) -> None:
        if "before" in seen:
            return
        seen["before"] = roots()
        pid = os.fork()
        if pid == 0:
            return
        _, seen["status"] = os.waitpid(pid, 0)
        seen["after"] = roots()

    code = (
        "print('a', flush=True)\n"
        "open('/f.txt', 'w').write('hi')\n"
        "print(open('/f.txt').read(), flush=True)\n"
    )
    try:
        res = wasiverse.run("python", ["-c", code], root=True, on_output=on_output)
    except BaseException as exc:
        if os.getpid() != parent:
            words = str(exc).lower()
            told = isinstance(exc, RuntimeError) and "fork" in words and "spawn" in words
            os._exit(0 if told else 3)
        raise
    if os.getpid() != parent:
        os._exit(4)

    status = seen["status"]
    assert isinstance(status, int) and os.WIFEXITED(status), f"child status {status}"
    assert os.WEXITSTATUS(status) == 0, f"child left with {os.WEXITSTATUS(status)}"
    assert seen["before"], "the run has no private root folder to watch"
    assert seen["after"] == seen["before"], "the child removed the parent's root folder"
    assert res.exit_code == 0, res.stderr
    assert res.stdout == b"a\nhi\n"


def test_post_fork_refuses_a_run_and_an_inherited_session(tmp_path: Path) -> None:
    """In a forked child on POSIX, a run and a session the parent opened refuse to start, with
    the front door's words: they name the fork and say what to do instead."""
    import os

    if not hasattr(os, "fork"):
        pytest.skip("os.fork not available on this platform")

    wasm = _minimal_wasm_with_initial_pages(1)
    assert wasiverse.run_wasm(wasm).stopped is None

    sess: wasiverse.Session | None = None
    try:
        sess = wasiverse.open_session("python")
    except wasiverse.NotDownloaded:
        sess = None

    def told(exc: BaseException) -> bool:
        words = str(exc).lower()
        return "fork" in words and "spawn" in words

    pid = os.fork()
    if pid == 0:
        code = 0
        try:
            wasiverse.run_wasm(wasm)
            code = 11
        except RuntimeError as exc:
            if not told(exc):
                code = 12
        except BaseException:
            code = 13
        if code == 0 and sess is not None:
            try:
                sess.run("1")
                code = 21
            except RuntimeError as exc:
                if not told(exc):
                    code = 22
            except BaseException:
                code = 23
        os._exit(code)

    try:
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status), f"child did not exit cleanly: status={status}"
        assert os.WEXITSTATUS(status) == 0, f"child failed with code {os.WEXITSTATUS(status)}"
    finally:
        if sess is not None:
            sess.close()
