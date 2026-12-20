"""The folders a call makes for itself, a private root and a fresh HOME, are gone when the call
ends, however deep a tree the program built in them; another process never removes a call's
folders while it runs, nor while a forked copy of the process lives, and a private root left by
a process killed during a call is removed when another process makes a private root; a folder
that only looks like a left root is left alone; and no removal deletes a file the host made
read-only.

The checks that need a process of their own run it as a child with its own temporary folder and
a fail-safe timeout of 120 s, which is not a timing."""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Grant

from tests_wasiverse._fixtures import (
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    artifacts_ready,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def _env(temp: Path) -> dict[str, str]:
    return {
        **os.environ,
        "TMPDIR": str(temp),
        "WASIVERSE_STORE": str(TEST_ARTIFACTS_DIR),
        "WASIVERSE_CACHE": str(TEST_CACHE_DIR),
    }


def _child(temp: Path, script: str, *args: str) -> list[str]:
    out = subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=_env(temp),
    )
    assert out.returncode == 0, (out.returncode, out.stdout[-1500:], out.stderr[-1500:])
    return out.stdout.splitlines()


def _roots(temp: Path) -> list[str]:
    return sorted(p.name for p in temp.iterdir() if p.name.startswith("wasiverse-"))


DEEP = r"""
import json, sys, wasiverse
kind, start, depth = sys.argv[1], sys.argv[2], int(sys.argv[3])
code = f'''
import os
fd = os.open({start}, os.O_RDONLY | os.O_DIRECTORY)
for i in range({depth}):
    os.mkdir("a", dir_fd=fd)
    n = os.open("a", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd); os.close(fd); fd = n
os.close(fd)
print("built", {depth})
'''
root = True if len(sys.argv) < 5 else sys.argv[4]
if kind == "run":
    done = wasiverse.run("python", ["-c", code], root=root)
else:
    with wasiverse.open_session("python", root=root) as session:
        done = session.run(code)
print(json.dumps([done.exit_code, done.stdout.decode(), done.stderr.decode()[-500:]]))
"""


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_deep_tree_in_a_private_root_is_removed(
    artifacts_ready: Path, tmp_path: Path, kind: str
) -> None:
    """A program given `root=True` builds a tree 256 folders deep through `dir_fd`; once the run
    or the session ends, its private root is gone from the temporary folder."""
    temp = tmp_path / "temp"
    temp.mkdir()
    lines = _child(temp, DEEP, kind, '"/"', "256")
    assert json.loads(lines[-1])[:2] == [0, "built 256\n"], lines
    assert _roots(temp) == []


@pytest.mark.parametrize("kind", ["run", "session"])
def test_a_deep_tree_in_home_leaves_nothing_in_the_callers_root(
    artifacts_ready: Path, tmp_path: Path, kind: str
) -> None:
    """A program given a caller's root builds a tree 256 folders deep in its HOME; once the run
    or the session ends, the caller's root holds nothing of it."""
    temp, root = tmp_path / "temp", tmp_path / "root"
    temp.mkdir()
    root.mkdir()
    lines = _child(temp, DEEP, kind, 'os.environ["HOME"]', "256", str(root))
    assert json.loads(lines[-1])[:2] == [0, "built 256\n"], lines
    left = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
    assert left in ([], ["tmp"]), left[:10]
    assert _roots(temp) == []


HELD = r"""
import sys, wasiverse

def host(frame):
    print("held", flush=True)
    sys.stdin.readline()  # until the parent says go, or for ever
    return b""

done = wasiverse.run("python", ["-c", "import _host; _host.call(b'x')"], root=True,
                     on_host_call=host, stdin=b"secret", timeout_s=None)
print("ended", done.exit_code, flush=True)
"""

ONE_CALL = r"""
import wasiverse
print(wasiverse.run("python", ["-c", "print(1)"], root=True).exit_code)
"""


def _held_child(temp: Path) -> subprocess.Popen[str]:
    """A child whose call waits in its door; returns once the call has made its folders."""
    child = subprocess.Popen(
        [sys.executable, "-c", HELD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(temp),
    )
    assert child.stdout is not None
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: lines.put(child.stdout.readline()), daemon=True).start()
    try:
        assert lines.get(timeout=120) == "held\n"  # a fail-safe, not a timing
    except BaseException:
        child.kill()
        child.wait()
        raise
    return child


def test_a_live_calls_folders_are_never_removed_by_another_process(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """While one process's call waits in its door, another process's call leaves the first
    call's private root alone; the first call removes it itself when it ends."""
    temp = tmp_path / "temp"
    temp.mkdir()
    child = _held_child(temp)
    try:
        held = _roots(temp)
        assert len(held) >= 1, held
        assert _child(temp, ONE_CALL) == ["0"]
        assert _roots(temp) == held
        out, _ = child.communicate("go\n", timeout=120)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert out.split() == ["ended", "0"], out
    assert _roots(temp) == []


def test_a_killed_processes_root_is_removed_by_a_later_call(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A process killed while its call waits in the door cannot remove its private root, which
    may hold what the program wrote. Its lock went with it, so the next call elsewhere that makes
    a private root removes the left one, and its own when it ends. Should that process end
    before its removal does, a later call finishes it."""
    temp = tmp_path / "temp"
    temp.mkdir()
    child = _held_child(temp)
    child.kill()
    child.wait()
    assert _roots(temp) != []
    _swept(temp)


def _swept(temp: Path) -> None:
    """Make calls that make a private root, each in a process of its own, until no root is left
    in `temp`. A call hands what it removes to a thread of its own, and a process that ends
    first cuts that removal short, so a later call finishes it; a fail-safe of 10 calls, not a
    timing."""
    for _ in range(10):
        assert _child(temp, ONE_CALL) == ["0"]
        if _roots(temp) == []:
            return
    raise AssertionError(f"roots left after 10 calls: {_roots(temp)}")


LOOKALIKES = {
    "no lock": "wasiverse-root-1-0123456789abcdef-0",
    "a link": "wasiverse-root-2-0123456789abcdef-0",
}


@pytest.mark.skipif(os.name != "posix", reason="makes a symbolic link")
def test_a_folder_that_only_looks_like_a_left_root_is_left_alone(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A folder with a private root's name, its mode, and a `root` in it, but no lock, and a link
    with a private root's name to a left root elsewhere, are both left as they are by a call that
    makes a private root, and so is what the link leads to."""
    temp, elsewhere = tmp_path / "temp", tmp_path / "elsewhere"
    temp.mkdir()
    elsewhere.mkdir()
    no_lock = temp / LOOKALIKES["no lock"]
    (no_lock / "root" / "tmp").mkdir(parents=True)
    (no_lock / "root" / "tmp" / "kept").write_text("kept")
    no_lock.chmod(0o700)
    child = _held_child(elsewhere)
    child.kill()
    child.wait()
    (left,) = _roots(elsewhere)
    (temp / LOOKALIKES["a link"]).symlink_to(elsewhere / left)
    before = _roots(temp)
    assert _child(temp, ONE_CALL) == ["0"]
    assert _roots(temp) == before
    assert (no_lock / "root" / "tmp" / "kept").read_text() == "kept"
    assert _roots(elsewhere) == [left]


FORKED = r"""
import os, signal, sys, wasiverse
session = wasiverse.open_session("python", root=True)
session.run("open('/kept.txt', 'w').write('kept')")
pid = os.fork()
if pid == 0:
    signal.pause()
    os._exit(0)
print(pid, flush=True)
sys.stdin.readline()
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_root_stays_while_a_forked_copy_of_its_process_lives(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A process with a session's private root forks, and is killed. The forked copy holds the
    root's lock, so a call elsewhere that makes a private root leaves the session's root and
    what it holds. Once the copy ends too, the next such call removes it."""
    temp = tmp_path / "temp"
    temp.mkdir()
    parent = subprocess.Popen(
        [sys.executable, "-c", FORKED],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(temp),
    )
    assert parent.stdout is not None
    lines: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: lines.put(parent.stdout.readline()), daemon=True).start()
    copy = 0
    try:
        copy = int(lines.get(timeout=120))  # a fail-safe, not a timing
        parent.kill()
        parent.wait()
        (held,) = _roots(temp)
        assert _child(temp, ONE_CALL) == ["0"]
        assert _roots(temp) == [held]
        assert (temp / held / "root" / "kept.txt").read_text() == "kept"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if copy:
            os.kill(copy, signal.SIGKILL)
    (held,) = _roots(temp)
    _wait_unlocked(temp / held / "lock")
    _swept(temp)


def _wait_unlocked(lock: Path) -> None:
    """Wait until no process holds the lock file `lock`, as a killed process's lock is let go
    once the kernel has ended it; a fail-safe of 120 s, not a timing."""
    import fcntl  # POSIX alone, as is the fork this waits after

    with open(lock) as f:
        for _ in range(12_000):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                threading.Event().wait(0.01)
                continue
            fcntl.flock(f, fcntl.LOCK_UN)
            return
    raise AssertionError(f"{lock} stayed locked")


def _read_only(path: Path, on: bool) -> None:
    os.chmod(path, 0o500 if on else 0o700)


MOVE_INTO_HOME = """
import os
try:
    os.unlink("/data/ro/secret")
    print("unlinked")
except OSError as e:
    print("refused", type(e).__name__)
os.rename("/data", os.environ["HOME"] + "/data")
print("moved")
"""


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a mode that binds")
def test_the_end_of_a_call_never_deletes_a_file_the_host_made_read_only(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A program moves a folder that holds a file in a read-only folder into its HOME, which is
    removed when the call ends. The program itself cannot delete the file, and the removal
    does not either: the file is still on the host, with its bytes."""
    host = tmp_path / "host"
    (host / "data" / "ro").mkdir(parents=True)
    (host / "data" / "ro" / "secret").write_bytes(b"precious")
    _read_only(host / "data" / "ro", True)
    try:
        done = wasiverse.run("python", ["-c", MOVE_INTO_HOME], root=str(host))
        assert done.stdout.startswith(b"refused PermissionError\n"), done
        found = [p for p in host.rglob("secret") if p.parent.name == "ro"]
        assert [p.read_bytes() for p in found] == [b"precious"], (found, done)
    finally:
        for ro in host.rglob("ro"):
            _read_only(ro, False)


def test_a_grants_folder_cannot_be_moved_into_a_private_root(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A writable grant's folder cannot be moved into the program's private root, which is
    removed at the end: the rename is refused across the two, and the grant's files stay."""
    grant = tmp_path / "grant"
    (grant / "data").mkdir(parents=True)
    (grant / "data" / "keep").write_bytes(b"precious")
    code = (
        "import os\ntry:\n    os.rename('/w/data', '/data')\n    print('moved')\n"
        "except OSError as e:\n    print('refused', e.errno)\n"
    )
    done = wasiverse.run(
        "python", ["-c", code], root=True, grants=[Grant(str(grant), "/w", writable=True)]
    )
    assert (done.exit_code, done.stdout) == (0, b"refused 75\n"), done
    assert (grant / "data" / "keep").read_bytes() == b"precious"


NO_ROOT = (
    "import os, json\n"
    "try:\n    os.listdir('/')\n    print('root')\nexcept OSError:\n    print('no root')\n"
    "print(os.environ.get('HOME', '')[:11], json.dumps([1]))\n"
)


def test_a_program_with_no_root_and_no_grants_runs(artifacts_ready: Path) -> None:
    """With `root=False` and no grants a program still runs on the standard library alone: there
    is no `/` to list, and its HOME is the runtime's own folder under /tmp."""
    done = wasiverse.run("python", ["-c", NO_ROOT], root=False)
    assert (done.exit_code, done.stdout) == (0, b"no root\n/tmp/.home- [1]\n"), done


GRANTS_PROGRAM = r"""
import os
seen = {}
for g in ("/data", "/data/out", "/work", "/ref", "/tmp"):
    seen[g] = sorted(n for n in os.listdir(g) if not n.startswith(".home-"))
for g in ("/data", "/data/out", "/work", "/ref", "/tmp"):
    try:
        open(g + "/written", "w").write("x")
        seen[g].append("writable")
    except PermissionError:
        seen[g].append("read-only")
print(seen)
"""


def test_grants_reach_the_program_in_any_order(artifacts_ready: Path, tmp_path: Path) -> None:
    """Each grant reaches its path with its own mode, nested or not, in whatever order the
    caller lists them: three orders from a fixed seed."""
    import random

    modes = {"data": False, "out": True, "work": True, "ref": False, "tmp": True}
    for name in modes:
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name}.txt").write_text(name)
    at = {"data": "/data", "out": "/data/out", "work": "/work", "ref": "/ref", "tmp": "/tmp"}
    grants = [Grant(str(tmp_path / n), at[n], writable=modes[n]) for n in modes]
    want = {
        "/data": ["data.txt", "read-only"],
        "/data/out": ["out.txt", "writable"],
        "/work": ["work.txt", "writable"],
        "/ref": ["ref.txt", "read-only"],
        "/tmp": ["tmp.txt", "writable"],
    }
    order = random.Random(17)
    for _ in range(3):
        order.shuffle(grants)
        for name in ("out", "work", "tmp"):
            (tmp_path / name / "written").unlink(missing_ok=True)
        done = wasiverse.run("python", ["-c", GRANTS_PROGRAM], root=False, grants=grants)
        assert (done.exit_code, done.stdout.decode().strip()) == (0, repr(want)), (grants, done)
        assert not (tmp_path / "data" / "written").exists()
        assert not (tmp_path / "ref" / "written").exists()
