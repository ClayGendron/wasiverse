"""A program that tries to hold its host: by waiting, by opening files, by a bad system call.

Each check gives the program the means to keep the host busy or to use up something the host
shares with it (time, descriptors, temporary folders), and holds that the run still ends, the host
is left as it was, and the next run works. Checks that change something the whole process shares
(the descriptor limit, the temporary folder) run in a child process.
"""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Grant, Mount, Stat

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._hostile_programs import returns_within, run_child, wasm_of

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

EMFILE, EFAULT, EINVAL, ENOMEM, EBADF = 33, 21, 28, 48, 8  # as a WASI program numbers them

SLEEPERS = {
    "sleep": "import time\ntime.sleep(10**6)\nprint('woke')\n",
    "select": "import select\nselect.select([], [], [], 10**6)\nprint('woke')\n",
    "sleep(0) loop": "import time\nwhile True:\n    time.sleep(0)\n",
}


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("how", list(SLEEPERS))
def test_a_sleeping_program_ends_at_its_deadline(tmp_path: Path, how: str) -> None:
    """A program that waits for a million seconds, in a sleep, in a select with nothing to wait
    for, or in a loop of zero-length sleeps, is stopped at its deadline of 0.2 s."""
    done = returns_within(
        lambda: wasiverse.run("python", ["-c", SLEEPERS[how]], root=tmp_path, timeout_s=0.2)
    )
    assert (done.exit_code, done.stopped, done.stdout) == (None, "timeout", b""), done


# A program that calls poll_oneoff once with the pointers and count given, and writes four numbers
# to its stdout: the errno the poll returned, the event count it wrote, and the first event's
# error and type.
POLL_IN, POLL_OUT, POLL_NEVENTS, POLL_END = 1024, 8192, 60000, 6 * 65536


def poll_module(setup: str, n: int, in_ptr=POLL_IN, out_ptr=POLL_OUT, nevents=POLL_NEVENTS):
    return wasm_of(f"""
(module
  (import "wasi_snapshot_preview1" "poll_oneoff"
    (func $poll (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 6)
  (func (export "_start") (local $i i32) (local $rc i32)
    {setup}
    (local.set $rc
      (call $poll (i32.const {in_ptr}) (i32.const {out_ptr}) (i32.const {n}) (i32.const {nevents})))
    (i32.store (i32.const 100) (local.get $rc))
    (i32.store (i32.const 104) (i32.load (i32.const {nevents & ~3})))
    (i32.store (i32.const 108) (i32.load16_u (i32.const {out_ptr + 8 if out_ptr < 65536 else 0})))
    (i32.store (i32.const 112) (i32.load8_u (i32.const {out_ptr + 10 if out_ptr < 65536 else 0})))
    (i32.store (i32.const 200) (i32.const 100))
    (i32.store (i32.const 204) (i32.const 16))
    (drop (call $write (i32.const 1) (i32.const 200) (i32.const 1) (i32.const 208)))))
""")


def clock(at: int, timeout: int = 0, flags: int = 0) -> str:
    """A relative wait of `timeout` ns on the monotonic clock, as a subscription at `at`."""
    return (
        f"(i32.store8 (i32.const {at + 8}) (i32.const 0))"
        f"(i32.store (i32.const {at + 16}) (i32.const 1))"
        f"(i64.store (i32.const {at + 24}) (i64.const {timeout}))"
        f"(i32.store16 (i32.const {at + 40}) (i32.const {flags}))"
    )


def descriptor(at: int, fd: int, kind: int) -> str:
    """A wait for descriptor `fd` to read (kind 1) or write (kind 2), as a subscription at `at`."""
    return (
        f"(i32.store8 (i32.const {at + 8}) (i32.const {kind}))"
        f"(i32.store (i32.const {at + 16}) (i32.const {fd}))"
    )


def clocks(count: int) -> str:
    """`count` subscriptions of zero-length clock waits from address 0."""
    return (
        "(block $e (loop $l (br_if $e (i32.ge_u (local.get $i) (i32.const "
        f"{count})))"
        "(i32.store8 (i32.add (i32.mul (local.get $i) (i32.const 48)) (i32.const 8)) (i32.const 0))"
        "(i32.store (i32.add (i32.mul (local.get $i) (i32.const 48)) (i32.const 16)) (i32.const 1))"
        "(local.set $i (i32.add (local.get $i) (i32.const 1))) (br $l)))"
    )


# Each call, and what the program sees: the four numbers, or the run's end with a reason that
# names the pointer.
POLLS = {
    "a zero-length wait": (clock(POLL_IN), 1, {}, (0, 1, 0, 0)),
    "a misaligned in_ptr": (clock(POLL_IN + 4), 1, {"in_ptr": POLL_IN + 4}, "in pointer"),
    "a misaligned out_ptr": (clock(POLL_IN), 1, {"out_ptr": POLL_OUT + 4}, "out pointer"),
    "a misaligned nevents_ptr": (clock(POLL_IN), 1, {"nevents": POLL_NEVENTS + 2}, "nevents"),
    "an in_ptr past memory": ("", 1, {"in_ptr": POLL_END - 40}, (EFAULT, 0, 0, 0)),
    "an out_ptr past memory": (clock(POLL_IN), 1, {"out_ptr": POLL_END - 16}, (EFAULT, 0, 0, 0)),
    "a count past the end of memory": ("", 0x7FFFFFFF, {}, (ENOMEM, 0, 0, 0)),
    "4097 clocks with room for each event": (
        clocks(4097),
        4097,
        {"in_ptr": 0, "out_ptr": 200_000},
        (ENOMEM, 0, 0, 0),
    ),
    "4096 clocks": (clocks(4096), 4096, {"in_ptr": 0, "out_ptr": 200_000}, (0, 4096, 0, 0)),
    "no subscriptions": ("", 0, {}, (EINVAL, 0, 0, 0)),
    "clock flags 0x2": (clock(POLL_IN, flags=2), 1, {}, (EINVAL, 0, 0, 0)),
    "a descriptor never given": (descriptor(POLL_IN, 99, 1), 1, {}, (0, 1, EBADF, 1)),
    "stdout, for writing": (descriptor(POLL_IN, 1, 2), 1, {}, (0, 1, 0, 2)),
}


@pytest.mark.parametrize("case", list(POLLS))
def test_a_hostile_poll_is_an_errno_or_a_clean_stop(case: str) -> None:
    """A poll with a bad pointer, a count past memory or past the cap of 4096, or a subscription
    the program does not hold, answers an errno or ends the run with a reason that names what was
    wrong: it never reads or writes outside the program's memory, and never takes the host with
    it. The run returns within the safeguard, and a good poll is answered."""
    setup, n, pointers, want = POLLS[case]
    module = poll_module(setup, n, **pointers)
    done = returns_within(lambda: wasiverse.run_wasm(module, timeout_s=10))
    if isinstance(want, str):
        assert (done.exit_code, done.stdout) == (None, b""), done
        assert want in done.stopped and "aligned" in done.stopped, done.stopped
    else:
        assert (done.exit_code, done.stopped) == (0, None), done
        assert struct.unpack("<4i", done.stdout) == want


def test_a_metered_run_a_misaligned_poll_ends_reports_its_fuel() -> None:
    """A metered run that a misaligned poll ends reports the instructions its program ran."""
    module = poll_module(clock(POLL_IN + 4), 1, in_ptr=POLL_IN + 4)
    done = wasiverse.run_wasm(module, max_fuel=10**9)
    assert done.exit_code is None and "aligned" in done.stopped, done
    assert isinstance(done.fuel_used, int) and 0 < done.fuel_used < 10**9, done


# A child whose temporary folder is the check's own: a private root is made there.
PRIVATE_ROOT_CHILD = r"""
import json, os, sys
import wasiverse
scratch = sys.argv[1]
out = {}
fds = lambda: len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else 0
write = "open('/left-behind', 'w').write('x'); import os; print(sorted(os.listdir('/')))"
first = wasiverse.run("python", ["-c", write], root=True)
out["first"] = [first.exit_code, first.stdout.decode().strip(), os.listdir(scratch)]
second = wasiverse.run("python", ["-c", "import os; print(os.path.exists('/left-behind'))"],
                       root=True)
out["second"] = [second.exit_code, second.stdout.decode().strip(), os.listdir(scratch)]
before = fds()
for how in ("pass", "__import__('time').sleep(10**6)"):
    done = wasiverse.run("python", ["-c", "open('/x', 'w').write('x')\nwhile True:\n    " + how],
                         root=True, timeout_s=0.5)
    out[how] = [done.stopped, os.listdir(scratch), fds() - before]
session = wasiverse.open_session("python", root=True)
session.run("open('/y', 'w').write('y')")
out["session open"] = [n.startswith("wasiverse-root-") for n in os.listdir(scratch)]
session.close()
out["session closed"] = os.listdir(scratch)
print(json.dumps(out))
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_a_private_root_is_fresh_and_removed_after_every_ending(tmp_path: Path) -> None:
    """A private root (`root=True`) is fresh for every run: what one run wrote, the next does not
    see. It is removed after a run that exits, after a run stopped at its deadline while it
    computed or while it slept, and after a session closes; it holds no descriptor of the host's
    after the run. A session's root lives in the temporary folder while the session is open."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    out = run_child(PRIVATE_ROOT_CHILD, str(scratch), env={"TMPDIR": str(scratch)})
    assert out.returncode == 0, out.stderr[-1500:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got == {
        "first": [0, "['left-behind', 'tmp', 'usr']", []],
        "second": [0, "False", []],
        "pass": ["timeout", [], 0],
        "__import__('time').sleep(10**6)": ["timeout", [], 0],
        "session open": [True],
        "session closed": [],
    }
    assert list(scratch.iterdir()) == []


# A child with 256 descriptors whose program opens one file until it is refused.
DESCRIPTORS_CHILD = r"""
import os, resource, sys
import wasiverse
scratch = sys.argv[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (256, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
program = (
    "import os\nopen('/f', 'w').close()\nfs = []\n"
    "try:\n    while True: fs.append(os.open('/f', os.O_RDONLY))\n"
    "except OSError as e: print('refused', e.errno, len(fs))\n"
)
done = wasiverse.run("python", ["-c", program], root=True, stdin=b"secret input")
print(done.exit_code, done.stopped, done.stdout.decode().strip(), sorted(os.listdir(scratch)))
print("next", wasiverse.run("python", ["-c", "print(1)"]).stdout.decode().strip())
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_a_program_that_uses_up_host_descriptors_cannot_make_run_raise(tmp_path: Path) -> None:
    """In a process with 256 descriptors, a program that opens files until the host refuses gets
    EMFILE, and the run returns its result rather than raising; its root and stdin are not left
    behind, and the next run works."""
    if sys.platform == "win32":
        pytest.skip("this host has no descriptor limit to lower")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    out = run_child(DESCRIPTORS_CHILD, str(scratch), env={"TMPDIR": str(scratch)})
    assert out.returncode == 0, out.stderr[-1500:]
    first, second = out.stdout.strip().splitlines()[-2:]
    exit_code, stopped, refused, errno_, count, left = first.split(" ", 5)
    assert (exit_code, stopped, refused, errno_, left) == ("0", "None", "refused", "33", "[]"), (
        first
    )
    assert int(count) > 100, first
    assert second == "next 1"


# A child with 2048 descriptors: the program opens one file until it is refused, then asks the
# host, through the door, to open a file of its own.
OPEN_FILE_CAP_CHILD = r"""
import json, os, resource, sys
import wasiverse
from wasiverse import Grant
folder = sys.argv[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (2048, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
mine = os.path.join(folder, "f")
open(mine, "wb").close()
def host(frame):
    try:
        open(mine, "rb").close()
        return b"ok"
    except OSError as e:
        return str(e.errno).encode()
fill = (
    "import _host, os\nheld = []\nwhy = None\n"
    "try:\n    while len(held) < 3000:\n        held.append(os.open('/w/f', os.O_RDONLY))\n"
    "except OSError as e:\n    why = e.errno\nprint(len(held), why, _host.call(b'x').decode())\n"
)
done = wasiverse.run("python", ["-c", fill], grants=[Grant(folder, "/w")], on_host_call=host)
free = (
    "import os\nheld = [os.open('/w/f', os.O_RDONLY) for _ in range(1500)]\n"
    "[os.close(fd) for fd in held]\nprint(len(held))\n"
)
unbounded = wasiverse.run("python", ["-c", free], grants=[Grant(folder, "/w")], max_open_files=None)
print(json.dumps([done.exit_code, done.stdout.decode(), unbounded.exit_code,
                  unbounded.stdout.decode()]))
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_a_program_at_the_open_file_cap_leaves_the_host_descriptors(tmp_path: Path) -> None:
    """With the host allowed 2048 descriptors, a program that opens a granted file until it is
    refused stops at the default cap of 1024 with EMFILE, and the host can still open a file of
    its own; with the cap lifted the program holds 1500 at once."""
    if sys.platform == "win32":
        pytest.skip("this host has no descriptor limit to raise")
    out = run_child(OPEN_FILE_CAP_CHILD, str(tmp_path))
    assert out.returncode == 0, out.stderr[-1500:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [
        0,
        f"1024 {EMFILE} ok\n",
        0,
        "1500\n",
    ]


@pytest.mark.usefixtures("artifacts_ready")
def test_a_mount_holds_no_more_open_files_than_the_cap() -> None:
    """A program that opens one file of a mount 1025 times is refused with EMFILE at the default
    cap of 1024, and the provider was asked to read it once for each open it allowed."""

    class Files:
        reads = 0

        def stat(self, path: str) -> Stat:
            return Stat("dir" if path == "/" else "file", 1)

        def list(self, path: str) -> list[tuple[str, str]]:
            return [("a.txt", "file")]

        def read(self, path: str) -> bytes:
            Files.reads += 1
            return b"x"

    program = (
        "import os\nfs = []\n"
        "try:\n    for i in range(1025): fs.append(os.open('/work/a.txt', os.O_RDONLY))\n"
        "    print('opened', len(fs))\n"
        "except OSError as e:\n    print('refused', e.errno, len(fs))\n"
    )
    done = wasiverse.run("python", ["-c", program], mounts=[Mount(Files(), "/work")])
    assert (done.exit_code, done.stdout) == (0, f"refused {EMFILE} 1024\n".encode()), done
    assert Files.reads == 1024


NETWORK = """
import socket
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect(('192.0.2.1', 80))
    print('connected')
except (OSError, AttributeError) as e:
    print('refused', type(e).__name__)
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_a_program_has_no_network() -> None:
    """A program that opens a socket and connects is refused; the address is one reserved for
    documentation, so nothing is sent even if the refusal were to break."""
    done = wasiverse.run("python", ["-c", NETWORK])
    assert done.exit_code == 0, done.stderr
    assert done.stdout.startswith(b"refused"), done.stdout


DUP = """
import errno, os, time, threading
for name, call in [
    ("os.dup(1)", lambda: os.dup(1)),
    ("os.dup2(1, 5)", lambda: os.dup2(1, 5)),
    ("os.dup2(1, 5, inheritable=False)", lambda: os.dup2(1, 5, inheritable=False)),
    ("os.pipe2(0)", lambda: os.pipe2(0)),
    ("time.pthread_getcpuclockid(get_ident())",
     lambda: time.pthread_getcpuclockid(threading.get_ident())),
]:
    try:
        call()
        print(name, "ok")
    except OSError as e:
        print(name, errno.errorcode.get(e.errno, e.errno))
print("os.pipe", "present" if hasattr(os, "pipe") else "absent")
"""


@pytest.mark.usefixtures("artifacts_ready")
def test_a_duplicated_descriptor_or_a_pipe_is_refused_as_not_supported() -> None:
    """A program cannot make a second descriptor for one it holds, a pipe, or a CPU clock for a
    thread: each is refused as not supported, and os.pipe is absent."""
    done = wasiverse.run("python", ["-c", DUP])
    assert done.exit_code == 0, done.stderr
    assert done.stdout.decode().splitlines() == [
        "os.dup(1) ENOTSUP",
        "os.dup2(1, 5) ENOTSUP",
        "os.dup2(1, 5, inheritable=False) ENOTSUP",
        "os.pipe2(0) ENOTSUP",
        "time.pthread_getcpuclockid(get_ident()) ENOTSUP",
        "os.pipe absent",
    ]


@pytest.mark.usefixtures("artifacts_ready")
def test_the_string_hash_cannot_be_flooded() -> None:
    """str and bytes hash with SipHash-1-3 under a 128-bit key, so a program fed keys chosen to
    collide cannot make a dict slow; the hash is 64 bits wide, kept in a 32-bit Py_hash_t."""
    code = "import sys\nh = sys.hash_info\nprint(h.algorithm, h.width, h.hash_bits, h.seed_bits)"
    done = wasiverse.run("python", ["-c", code])
    assert (done.exit_code, done.stdout) == (0, b"siphash13 32 64 128\n"), done.stderr


@pytest.mark.usefixtures("artifacts_ready")
def test_no_module_is_a_shared_library() -> None:
    """Every compiled module of numpy and pandas is built into the program: none is a shared
    library a program could swap for its own."""
    code = (
        "import sys, numpy, pandas\n"
        "mods = [m for n, m in sorted(sys.modules.items())"
        " if n.startswith(('numpy', 'pandas')) and getattr(m, '__spec__', None)"
        " and m.__spec__.origin and not m.__spec__.origin.endswith(('.py', '.pyc'))]\n"
        "print(len(mods), sorted({m.__spec__.origin for m in mods}))\n"
    )
    done = wasiverse.run("python", ["-c", code])
    assert done.exit_code == 0, done.stderr
    count, origins = done.stdout.decode().strip().split(" ", 1)
    assert int(count) > 0 and origins == "['built-in']", done.stdout


@pytest.mark.usefixtures("artifacts_ready")
def test_every_host_shows_a_program_the_same_clock_resolution() -> None:
    """The clocks a program reads report a resolution of one microsecond on every host, the
    sandbox's own answer: a host that would answer one nanosecond does not leak through."""
    code = (
        "import time\n"
        "for c in ('time', 'monotonic', 'perf_counter'):\n"
        "    print(round(time.get_clock_info(c).resolution * 1e9))\n"
    )
    done = wasiverse.run("python", ["-c", code])
    assert (done.exit_code, done.stdout.split()) == (0, [b"1000", b"1000", b"1000"]), done


# What a run from a snapshot sees of its folders: the files of each grant and of the root, a
# read-only grant refused, and only the three standard descriptors open as files.
FOLDERS_ON_A_SNAPSHOT = """
import gc, io, os
print(open('/data/x.txt').read(), open('/mark.txt').read(), open('/other/o.txt').read())
try:
    open('/data/new', 'w')
    print('wrote')
except OSError:
    print('refused')
gc.unfreeze()
fds = set()
for o in gc.get_objects():
    if isinstance(o, io.IOBase) and not o.closed:
        try:
            fds.add(o.fileno())
        except (OSError, ValueError):
            pass
print(sorted(fds))
"""


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("order", ["data first", "other first"])
def test_grants_on_a_run_from_a_snapshot_are_its_own_in_any_order(
    tmp_path: Path, order: str
) -> None:
    """A run and a session from a snapshot see the grants they are given, in either order, over
    the root's own files at the same paths, and a read-only grant refuses a write."""
    data, root, other = tmp_path / "data", tmp_path / "root", tmp_path / "other"
    data.mkdir()
    other.mkdir()
    (root / "data").mkdir(parents=True)
    (data / "x.txt").write_text("data")
    (other / "o.txt").write_text("other")
    (root / "mark.txt").write_text("root")
    (root / "data" / "x.txt").write_text("planted in the root")
    with wasiverse.open_session("python") as session:
        session.run("import json")
        image = session.snapshot()
    grants = [Grant(data, "/data"), Grant(other, "/other")]
    if order == "other first":
        grants.reverse()
    want = b"data root other\nrefused\n[0, 1, 2]\n"
    done = wasiverse.run(
        "python", ["-c", FOLDERS_ON_A_SNAPSHOT], root=root, grants=grants, snapshot=image
    )
    assert (done.exit_code, done.stdout) == (0, want), done.stderr
    with wasiverse.open_session("python", root=root, grants=grants, snapshot=image) as session:
        turn = session.run(FOLDERS_ON_A_SNAPSHOT)
    assert turn.stdout == want, turn.stderr
