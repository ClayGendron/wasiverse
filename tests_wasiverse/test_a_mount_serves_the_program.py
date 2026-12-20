"""A read-only mount: the files a caller's provider serves at a sandbox path, as the program
sees them, what each step costs the provider, and the limits and stops a run with a mount keeps.
The provider counts its own calls; a program asks the host door for the counts between its
steps, so each step's calls are counted exactly."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Errno, Grant, Mount, Stat

from tests_wasiverse._embedding_cases import MemoryProvider, counts_host, write_tree
from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

NO_CALLS = dict.fromkeys(("stat", "list", "read", "write", "mkdir", "remove", "rmdir", "rename"), 0)

MOUNT_READS = r"""
import _host, json, os, select, selectors

def calls():
    return json.loads(_host.call(b"calls"))

def step(name, fn):
    before = calls()
    value = fn()
    after = calls()
    moved = {k: after[k] - before[k] for k in after if after[k] != before[k]}
    print(json.dumps([name, value, moved]))

step("read", lambda: open("/work/a.txt").read())
step("listdir", lambda: sorted(os.listdir("/work")))
step("scandir", lambda: sorted((e.name, e.is_dir()) for e in os.scandir("/work/d")))
step("stat", lambda: (os.stat("/work/a.txt").st_size, os.path.isdir("/work/d")))
f = open("/work/b.txt", "rb")
fd = f.fileno()
step("os.read", lambda: os.read(fd, 10).decode())
p = select.poll()
p.register(fd, select.POLLIN)
step("poll", lambda: p.poll(0) == [(fd, select.POLLIN)])
sel = selectors.DefaultSelector()
sel.register(f, selectors.EVENT_READ)
step("selector", lambda: [k.fd == fd for k, _ in sel.select(0)])
step("select", lambda: select.select([f], [], [], 0)[0] == [f])
step("grant", lambda: open("/data/in.csv").read())
"""


def test_a_mount_serves_reads_with_one_provider_call_each(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A read makes one `read`; a listing of the mount, or of a folder in it, one `stat` and one
    `list`; a stat one `stat`. The bytes are the provider's; an open mount file reads with
    `os.read` and is ready to `select.poll`, `selectors` and `select.select`, with no further
    call; a grant beside the mount reads as before and costs the provider nothing; the run's
    file record counts the program's file calls to the mount and the grant alike."""
    (tmp_path / "in.csv").write_text("a,b\n1,2\n")
    provider = MemoryProvider()
    done = wasiverse.run(
        "python",
        ["-c", MOUNT_READS],
        mounts=[Mount(provider, "/work")],
        grants=[Grant(tmp_path, "/data")],
        on_host_call=counts_host(provider),
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done
    steps = [json.loads(line) for line in done.stdout.decode().splitlines()]
    assert steps == [
        ["read", "hello, mount\n", {"read": 1}],
        ["listdir", ["a.txt", "b.txt", "d", "e"], {"stat": 1, "list": 1}],
        ["scandir", [["x.txt", False]], {"stat": 1, "list": 1}],
        ["stat", [13, True], {"stat": 2}],  # os.stat and os.path.isdir: one each
        ["os.read", "b\n", {}],
        ["poll", True, {}],
        ["selector", [True], {}],
        ["select", True, {}],
        ["grant", "a,b\n1,2\n", {}],
    ], done.stdout
    assert provider.calls == NO_CALLS | {"stat": 4, "list": 2, "read": 2}
    assert dict(done.files.calls) == {
        "open": 5,
        "stat_handle": 3,
        "read_at": 5,
        "readdir_page": 2,
        "stat_path": 2,
        "close": 5,
    }
    assert done.files.faults == ()


AS_A_GRANT_ANSWERS = r"""
import _host, json, os, sys

base, out = sys.argv[1], "/out"
rows = []

def row(name, fn):
    before = int(_host.call(b"total"))
    try:
        value = fn()
    except OSError as e:
        value = ["errno", e.errno]
    rows.append([name, [value, int(_host.call(b"total")) - before]])

def opened(path, mode):
    with open(path, mode) as f:
        return "opened"

def seeks():
    with open(base + "/a.txt", "rb") as f:
        return [f.seek(100), f.tell(), f.read(4).hex(), os.pread(f.fileno(), 4, 1000).hex(),
                f.seek(-2, 2), f.read().hex()]

row("missing file", lambda: opened(base + "/missing", "rb"))
row("folder opened as a file", lambda: opened(base + "/d", "rb"))
row("file listed as a folder", lambda: os.listdir(base + "/a.txt"))
row("missing parent", lambda: opened(base + "/missing/x.txt", "rb"))
row("dotdot that escapes", lambda: opened(base + "/../etc/passwd", "rb"))
row("dotdot that climbs and returns", lambda: opened(base + "/d/../../work/b.txt", "rb"))
row("dotdot within", lambda: open(base + "/d/../b.txt").read())
for mode in ("wb", "ab", "xb", "r+b", "w+b"):
    row(f"open {mode}", lambda: opened(base + "/a.txt", mode))
row("create", lambda: opened(base + "/new.txt", "wb"))
row("mkdir", lambda: os.mkdir(base + "/newdir"))
row("remove", lambda: os.remove(base + "/a.txt"))
row("rmdir", lambda: os.rmdir(base + "/e"))
row("rename within", lambda: os.rename(base + "/a.txt", base + "/c.txt"))
row("rename to a writable grant", lambda: os.rename(base + "/a.txt", out + "/c.txt"))
row("rename from a writable grant", lambda: os.rename(out + "/w.txt", base + "/c.txt"))
row("link", lambda: os.link(base + "/a.txt", base + "/c.txt"))
row("symlink", lambda: os.symlink("a.txt", base + "/l"))
row("utime", lambda: os.utime(base + "/a.txt", (1, 1)))
row("truncate", lambda: os.truncate(base + "/a.txt", 0))
row("readlink of a file", lambda: os.readlink(base + "/a.txt"))
row("seek, tell and pread past the end", seeks)
row("trailing slash on a file", lambda: opened(base + "/a.txt/", "rb"))
row("trailing slash-dot on a file", lambda: opened(base + "/a.txt/.", "rb"))
row("a component over 255 bytes", lambda: opened(base + "/" + "x" * 256, "rb"))
row("stat of a file", lambda: [os.path.isfile(base + "/a.txt"), os.stat(base + "/a.txt").st_size])
row("stat of a folder", lambda: [os.path.isdir(base + "/d"), os.path.isdir(base + "/a.txt")])
row("sorted listing", lambda: sorted(os.listdir(base)))
row("walk", lambda: sorted((p, sorted(d), sorted(f)) for p, d, f in os.walk(base)))
print(json.dumps(rows))
"""
WRITE_ROWS = (
    "open wb", "open ab", "open xb", "open r+b", "open w+b", "create", "mkdir", "remove", "rmdir",
    "rename within", "rename to a writable grant", "rename from a writable grant", "link",
    "symlink", "utime", "truncate",
)  # fmt: skip


def _read_only_rows(tmp_path: Path) -> dict[str, dict[str, list[object]]]:
    """AS_A_GRANT_ANSWERS's rows over the same tree, once as a read-only grant on disk and once as a
    read-only mount: each row's answer, and how many provider calls it made."""
    tree = write_tree(tmp_path / "tree")
    results = {}
    for side in ("grant", "mount"):
        out = tmp_path / f"out-{side}"
        out.mkdir()
        (out / "w.txt").write_text("w")
        provider = MemoryProvider()
        grants = [Grant(out, "/out", writable=True)]
        if side == "grant":
            grants.append(Grant(tree, "/work"))
        done = wasiverse.run(
            "python",
            ["-c", AS_A_GRANT_ANSWERS, "/work"],
            grants=grants,
            mounts=[Mount(provider, "/work")] if side == "mount" else [],
            on_host_call=lambda frame, p=provider: str(p.total()).encode(),
        )
        assert (done.exit_code, done.stderr) == (0, b""), done
        results[side] = dict(json.loads(done.stdout))
        assert sorted(p.name for p in out.iterdir()) == ["w.txt"]
    assert sorted(p.name for p in tree.iterdir()) == ["a.txt", "b.txt", "d", "e"]
    return results


def test_a_read_only_mount_answers_as_a_read_only_grant_does(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """The same tree as an in-memory mount and as a read-only grant on disk gives the same
    result or errno for every row; every write is EPERM on both, and on the mount it makes no
    provider call."""
    rows = _read_only_rows(tmp_path)
    grant = {name: value for name, (value, _) in rows["grant"].items()}
    mount = {name: value for name, (value, _) in rows["mount"].items()}
    assert {name: rows["mount"][name][1] for name in WRITE_ROWS} == dict.fromkeys(WRITE_ROWS, 0)
    for name in WRITE_ROWS:
        assert grant[name] == mount[name] == ["errno", 63], (name, grant[name], mount[name])
    assert {k: (grant[k], mount[k]) for k in grant if grant[k] != mount[k]} == {}


def test_a_file_followed_by_slash_dot_is_not_a_folder(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """`open("a.txt/.")` names a folder inside a file, which a file does not have: CPython on a
    POSIX host raises NotADirectoryError (ENOTDIR), as it does for `open("a.txt/")`. A grant and
    a mount give the program the same answer."""
    rows = _read_only_rows(tmp_path)
    answers = {side: rows[side]["trailing slash-dot on a file"][0] for side in rows}
    assert answers == {"grant": ["errno", 54], "mount": ["errno", 54]}, answers


ROOT_MOUNT = r"""
import os, json, numpy, pandas
rows = {"abs": open("/a.txt").read(), "rel": open("a.txt").read()}
try:
    open("/usr/./local/lib/x")
    rows["nested"] = "opened"
except OSError as e:
    rows["nested"] = e.errno
home = os.environ.get("HOME", "")
try:
    open(home + "/x", "w")
    rows["home"] = "writable"
except OSError as e:
    rows["home"] = [os.listdir(home), e.errno]
rows["numpy"] = numpy.__name__ in __import__("sys").modules
print(json.dumps(rows))
"""


def test_a_mount_at_the_root_is_the_whole_filesystem(artifacts_ready: Path, tmp_path: Path) -> None:
    """A mount at / is the program's whole filesystem but for what Python's own files own: an
    absolute and a relative path read the provider's file, numpy and pandas import from the
    runtime, a path into the runtime's folder spelled past its prefix is EPERM and never asks the
    provider, and HOME is an empty folder the program cannot write, not the provider's.
    `-c pass` asks the provider nothing; a root with a mount at / is refused."""
    provider = MemoryProvider()
    done = wasiverse.run("python", ["-c", ROOT_MOUNT], mounts=[Mount(provider, "/")])
    assert (done.exit_code, done.stderr) == (0, b""), done
    assert json.loads(done.stdout) == {
        "abs": "hello, mount\n",
        "rel": "hello, mount\n",
        "nested": 63,
        "home": [[], 63],
        "numpy": True,
    }
    assert not any(p.startswith("/usr/local/lib") for _, p in provider.paths), provider.paths
    quiet = MemoryProvider()
    done = wasiverse.run("python", ["-c", "pass"], mounts=[Mount(quiet, "/")])
    assert (done.exit_code, quiet.total()) == (0, 0), quiet.paths
    for root in (True, tmp_path):
        with pytest.raises(ValueError, match="whole filesystem"):
            wasiverse.run("python", ["-c", "pass"], root=root, mounts=[Mount(quiet, "/")])


def test_a_mount_at_tmp_makes_no_home_in_the_root(artifacts_ready: Path, tmp_path: Path) -> None:
    """A mount at /tmp hides a root's own tmp, so a run with a root, private or given, makes
    nothing in that tmp and asks the provider for no HOME: HOME is an empty folder the program
    cannot write."""
    code = (
        "import os\nh = os.environ['HOME']\n"
        "try:\n    open(h + '/x', 'w')\n    print('writable')\n"
        "except OSError as e:\n    print(os.listdir(h), e.errno)\n"
    )
    root = tmp_path / "root"
    for given in (True, root):
        provider = MemoryProvider({})
        done = wasiverse.run("python", ["-c", code], root=given, mounts=[Mount(provider, "/tmp")])
        assert (done.exit_code, done.stdout) == (0, b"[] 63\n"), (given, done)
        assert provider.log == [], provider.log
    assert not (root / "tmp").exists() or list((root / "tmp").iterdir()) == []


STAT_LOOP = (
    "import os\n"
    "for i in range({n}):\n"
    "    try:\n"
    "        os.stat('/work/a.txt')\n"
    "    except OSError:\n"
    "        pass\n"
    "print('after the loop')\n"
)


def test_the_file_call_limit_stops_the_run(artifacts_ready: Path) -> None:
    """At `max_file_calls` the run stops, named "out of file calls", with no exit code, after
    exactly that many provider calls, which the record counts, and before the line after the
    loop; the same with a `cancel` never set. With no limit named, the run stops after 10,000
    calls."""
    for cancel in (None, threading.Event()):
        provider = MemoryProvider()
        done = wasiverse.run(
            "python",
            ["-c", STAT_LOOP.format(n=10**6)],
            mounts=[Mount(provider, "/work")],
            max_file_calls=5,
            max_fuel=10**12,
            cancel=cancel,
        )
        assert (done.exit_code, done.stopped, done.stdout) == (None, "out of file calls", b"")
        assert provider.calls == NO_CALLS | {"stat": 5}, (cancel, provider.calls)
        assert dict(done.files.calls) == {"stat_path": 5}
    provider = MemoryProvider()
    done = wasiverse.run(
        "python", ["-c", STAT_LOOP.format(n=10_001)], mounts=[Mount(provider, "/work")]
    )
    assert (done.stopped, done.stdout, provider.total()) == ("out of file calls", b"", 10_000)


STAT_FOREVER = """
import os
while True:
    try:
        os.stat('/work/x')
    except OSError:
        pass
"""


class _Stops:
    """A provider whose third `stat` calls `at_third`, counting every call."""

    def __init__(self, at_third: object) -> None:
        self.calls = 0
        self.at_third = at_third

    def stat(self, path: str) -> Stat:
        self.calls += 1
        if self.calls == 3:
            self.at_third()  # type: ignore[operator]
        return Stat("file")

    def list(self, path: str) -> Errno:
        return Errno.ENOTDIR

    def read(self, path: str) -> bytes:
        return b""


def test_a_cancel_set_in_a_provider_call_ends_the_run_after_that_call(
    artifacts_ready: Path,
) -> None:
    """A provider that sets the run's `cancel` in its third call ends the run "cancelled" with
    no exit code, after exactly three calls: once the caller has asked to stop, the provider is
    asked for nothing more."""
    event = threading.Event()
    provider = _Stops(event.set)
    done = wasiverse.run(
        "python",
        ["-c", STAT_FOREVER],
        mounts=[Mount(provider, "/work")],
        cancel=event,
        timeout_s=None,
    )
    assert (done.stopped, done.exit_code, provider.calls) == ("cancelled", None, 3), done


def test_a_deadline_passed_in_a_provider_call_ends_the_run_after_that_call(
    artifacts_ready: Path,
) -> None:
    """A provider whose third call outlasts the run's deadline ends the run "timeout" with no
    exit code and no call after it. The call holds a second longer than the whole deadline, so the
    deadline has passed when it returns however long Python took to start; this test takes about
    five seconds."""
    deadline_s = 3.0
    provider = _Stops(lambda: time.sleep(deadline_s + 1.0))
    done = wasiverse.run(
        "python", ["-c", STAT_FOREVER], mounts=[Mount(provider, "/work")], timeout_s=deadline_s
    )
    assert (done.stopped, done.exit_code, provider.calls) == ("timeout", None, 3), done


def test_a_cancel_while_the_program_prints_with_a_mount_is_named(artifacts_ready: Path) -> None:
    """A cancel set while a program with a mount prints in a loop ends the run "cancelled",
    never a raw error, and the provider was never asked anything."""
    event = threading.Event()
    provider = _Stops(lambda: None)
    started = threading.Event()

    def chunk(_: object) -> None:
        if not started.is_set():
            started.set()
            event.set()

    done = wasiverse.run(
        "python",
        ["-c", "while True:\n    print('x' * 100)\n"],
        mounts=[Mount(provider, "/work")],
        cancel=event,
        timeout_s=None,
        max_output_bytes=1000,
        on_output=chunk,
    )
    assert (done.stopped, done.exit_code, provider.calls) == ("cancelled", None, 0), done


def test_a_mounted_run_out_of_fuel_counts_the_cap(artifacts_ready: Path, tmp_path: Path) -> None:
    """With a fuel cap too small to finish, a run that reads a mount ends "out of fuel" with
    `fuel_used` equal to the cap, as the same run reading a grant does."""
    tree = write_tree(tmp_path / "tree")
    code = "while True:\n    print(open('/work/a.txt').read(), end='', flush=True)\n"
    cap = 100_000_000  # past Python's start, and spent long before the file-call limit
    for places in (
        {"grants": [Grant(tree, "/work")]},
        {"mounts": [Mount(MemoryProvider(), "/work")]},
    ):
        done = wasiverse.run("python", ["-c", code], max_fuel=cap, max_output_bytes=1000, **places)
        assert (done.exit_code, done.stopped, done.fuel_used) == (None, "out of fuel", cap), done
        assert done.stdout.startswith(b"hello, mount\n"), done


OPEN_FILES = r"""
import errno, os

def fill(where, limit):
    held = []
    try:
        while len(held) < limit:
            held.append(os.open(where % (len(held) % 20), os.O_RDONLY))
    except OSError as e:
        return held, e.errno == errno.EMFILE
    return held, None

def refused(path):
    try:
        os.close(os.open(path, os.O_RDONLY))
        return "opened"
    except OSError as e:
        return "EMFILE" if e.errno == errno.EMFILE else e.errno

held, why = fill("/w/f%d", 20)
seen = [len(held), why]
os.close(held.pop())
held.append(os.open("/w/f0", os.O_RDONLY))
seen.append(refused("/w/f1"))
for fd in held:
    os.close(fd)
mount = [os.open("/m/f%d" % i, os.O_RDONLY) for i in range(4)]
grant = [os.open("/w/f%d" % i, os.O_RDONLY) for i in range(4)]
seen += [refused("/m/f9"), refused("/w/f9")]
os.close(mount.pop())
grant.append(os.open("/w/f5", os.O_RDONLY))
seen.append(len(mount) + len(grant))
print(*seen)
"""


class _TwentyFiles:
    """A provider of twenty one-byte files, /f0 to /f19, counting its reads."""

    def __init__(self) -> None:
        self.reads = 0

    def stat(self, path: str) -> Stat | Errno:
        if path == "/":
            return Stat("dir")
        return Stat("file", 1) if path[2:].isdigit() else Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]]:
        return [(f"f{i}", "file") for i in range(20)]

    def read(self, path: str) -> bytes | Errno:
        if path == "/":
            return Errno.EISDIR
        self.reads += 1
        return b"x"


def test_the_open_file_cap_holds(artifacts_ready: Path, tmp_path: Path) -> None:
    """Under `max_open_files=8` the program opens exactly 8 files, then gets EMFILE and runs on;
    a close frees one slot; mount files count with grant files, and a refused mount open makes
    no provider call and no file call in the record. With no cap named, 20 files open;
    `run_async` keeps its own cap."""
    import asyncio

    for i in range(20):
        (tmp_path / f"f{i}").write_bytes(b"x")
    grants = [Grant(tmp_path, "/w")]
    provider = _TwentyFiles()
    done = wasiverse.run(
        "python",
        ["-c", OPEN_FILES],
        grants=grants,
        mounts=[Mount(provider, "/m")],
        max_open_files=8,
    )
    assert (done.exit_code, done.stopped) == (0, None), done
    assert done.stdout == b"8 True EMFILE EMFILE EMFILE 8\n", done
    assert provider.reads == 4
    assert dict(done.files.calls) == {"open": 18, "close": 10}

    first = "import os\nprint(len([os.open('/w/f%d' % i, os.O_RDONLY) for i in range(20)]))\n"
    done = wasiverse.run("python", ["-c", first], grants=grants)
    assert (done.exit_code, done.stdout) == (0, b"20\n"), done

    code = (
        OPEN_FILES.split("def refused")[0]
        + "held, why = fill('/w/f%d', 20)\nprint(len(held), why)\n"
    )
    done = asyncio.run(wasiverse.run_async("python", ["-c", code], grants=grants, max_open_files=2))
    assert (done.exit_code, done.stdout) == (0, b"2 True\n"), done
