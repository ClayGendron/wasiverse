"""A writable mount: the provider's write half, called at open, at close, at fsync and at the
run's end, what it costs the provider, what a refusal records, and how the program's files land
whatever ends the run. The provider counts its own calls and logs every write-half call whole;
a program asks the host door for the counts between its steps."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Errno, Grant, Mount, RefusedWrite, Stat

from tests._embedding_cases import MemoryProvider, counts_host, write_tree
from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

WRITES = r"""
import _host, json, os

def calls():
    return json.loads(_host.call(b"calls"))

def step(name, fn):
    before = calls()
    value = fn()
    after = calls()
    moved = {k: after[k] - before[k] for k in after if after[k] != before[k]}
    print(json.dumps([name, value, moved]))

def w():
    f = open("/work/a.txt", "w")
    f.write("new")
    f.close()

held = {}

def x_open():
    held["x"] = open("/work/n.txt", "x")

def append():
    with open("/work/b.txt", "a") as f:
        f.write("more")

def read_plus():
    with open("/work/b.txt", "r+") as f:
        return f.read()

def fsynced():
    f = open("/work/s.txt", "w")
    f.write("s")
    f.flush()
    os.fsync(f.fileno())
    f.close()

def pandas_round_trip():
    import pandas as pd
    pd.DataFrame({"a": [1, 2], "b": ["x", "y"]}).to_csv("/work/p.csv", index=False)
    return pd.read_csv("/work/p.csv").to_dict("list")

step("w, a write and a close", w)
step("w then close", lambda: open("/work/c.txt", "w").close())
step("x", x_open)
step("exists while open", lambda: os.path.exists("/work/n.txt"))
step("close the x", lambda: held.pop("x").close())
step("a on an existing file", append)
step("r+ with no write", read_plus)
step("a write, an fsync and a close", fsynced)
step("mkdir", lambda: os.mkdir("/work/m"))
step("remove", lambda: os.remove("/work/c.txt"))
step("rmdir", lambda: os.rmdir("/work/m"))
step("rename", lambda: os.rename("/work/b.txt", "/work/b2.txt"))
step("pandas", pandas_round_trip)
"""


def test_a_writable_mount_serves_writes(artifacts_ready: Path) -> None:
    """`"w"`, a write and a close make one `stat` and two `write`s (`b""` at open, the bytes at
    close); `open(p, "w").close()` one `stat` and one `write`; `"x"` one `stat` and one
    `write(b"")`, and the file exists while it is open; `"a"` one `read` and one `write` of the
    old bytes then the new; `"r+"` with no write one `read`; a write, an `fsync` and a close one
    content `write`; `mkdir`, `remove`, `rmdir` and `rename` one call each, after the `stat` of
    each path and the `list` of the folder `rmdir` empties, which find nothing Linux refuses;
    pandas round-trips a CSV with two writes; the record counts the program's file calls, and
    nothing is refused."""
    provider = MemoryProvider()
    done = wasiverse.run(
        "python",
        ["-c", WRITES],
        mounts=[Mount(provider, "/work", writable=True)],
        on_host_call=counts_host(provider),
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done
    steps = [json.loads(line) for line in done.stdout.decode().splitlines()]
    assert steps[:-1] == [
        ["w, a write and a close", None, {"stat": 1, "write": 2}],
        ["w then close", None, {"stat": 1, "write": 1}],
        ["x", None, {"stat": 1, "write": 1}],
        ["exists while open", True, {"stat": 1}],
        ["close the x", None, {}],
        ["a on an existing file", None, {"read": 1, "write": 1}],
        ["r+ with no write", "b\nmore", {"read": 1}],
        ["a write, an fsync and a close", None, {"stat": 1, "write": 2}],
        ["mkdir", None, {"stat": 1, "mkdir": 1}],
        ["remove", None, {"stat": 1, "remove": 1}],
        ["rmdir", None, {"stat": 1, "list": 1, "rmdir": 1}],
        ["rename", None, {"stat": 2, "rename": 1}],
    ], done.stdout
    assert steps[-1][:2] == ["pandas", {"a": [1, 2], "b": ["x", "y"]}], steps[-1]
    assert steps[-1][2].get("write") == 2, steps[-1]  # b"" at open, the CSV at close
    assert [e for e in provider.log if e[1] != "/p.csv"] == [
        ("write", "/a.txt", b""),
        ("write", "/a.txt", b"new"),
        ("write", "/c.txt", b""),
        ("write", "/n.txt", b""),
        ("write", "/b.txt", b"b\nmore"),
        ("write", "/s.txt", b""),
        ("write", "/s.txt", b"s"),
        ("mkdir", "/m"),
        ("remove", "/c.txt"),
        ("rmdir", "/m"),
        ("rename", "/b.txt", "/b2.txt"),
    ]
    assert provider.tree["/b2.txt"] == b"b\nmore" and "/b.txt" not in provider.tree
    assert provider.tree["/p.csv"] == b"a,b\n1,x\n2,y\n"
    assert dict(done.files.calls) == {
        "open": 8,
        "stat_handle": 9,
        "read_at": 5,
        "write": 4,
        "sync": 1,
        "close": 8,
        "stat_path": 2,
        "mkdir": 1,
        "remove": 1,
        "rmdir": 1,
        "rename": 1,
    }
    assert (done.files.refused, done.files.refused_total) == ((), 0)


REFUSALS = r"""
import json, os
out = {}

def attempt(name, fn):
    try:
        fn()
        out[name] = "ok"
    except OSError as e:
        out[name] = e.errno

def denied():
    with open("/work/denied.txt", "w") as f:
        f.write("x")

attempt("close", denied)
held = open("/work/sync.txt", "w")
held.write("y")
held.flush()
attempt("fsync", lambda: os.fsync(held.fileno()))
attempt("close after the fsync", held.close)
attempt("create", lambda: open("/work/create.txt", "w"))
attempt("a refused stat at a writing open", lambda: open("/work/stat.txt", "x"))
attempt("mkdir", lambda: os.mkdir("/work/nomk"))
attempt("rename", lambda: os.rename("/work/a.txt", "/work/norename"))
print(json.dumps(out))
"""


def test_refused_writes_are_recorded_and_the_program_exits_0(artifacts_ready: Path) -> None:
    """A provider that refuses a content `write` with EACCES: the program's `with` block raises
    PermissionError at its close, the program exits 0, and the record names the refusal at
    "close"; a refused fsync is recorded at "sync" and again at the close; a refused create
    fails the open and is recorded at the call; a refused `stat` at a writing open fails that
    open, which is recorded at the call too; a refused `mkdir` and `rename` are recorded at
    "call". Each names the file call and the paths in the sandbox. `refused_total` counts each."""
    provider = MemoryProvider()

    def content_refused(path: str, data: bytes) -> Errno | None:
        return Errno.EACCES if data else None

    provider.answers.update(
        {
            ("write", "/denied.txt"): content_refused,
            ("write", "/sync.txt"): content_refused,
            ("write", "/create.txt"): Errno.EACCES,
            ("stat", "/stat.txt"): Errno.EACCES,
            ("mkdir", "/nomk"): Errno.EACCES,
            ("rename", "/a.txt"): Errno.EACCES,
        }
    )
    done = wasiverse.run(
        "python", ["-c", REFUSALS], mounts=[Mount(provider, "/work", writable=True)]
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done
    assert json.loads(done.stdout) == {
        "close": 2,
        "fsync": 2,
        "close after the fsync": 2,
        "create": 2,
        "a refused stat at a writing open": 2,
        "mkdir": 2,
        "rename": 2,
    }
    a = Errno.EACCES
    assert done.files.refused == (
        RefusedWrite("/work", "close", ("/work/denied.txt",), a, "close", "denied"),
        RefusedWrite("/work", "sync", ("/work/sync.txt",), a, "sync", "denied"),
        RefusedWrite("/work", "close", ("/work/sync.txt",), a, "close", "denied"),
        RefusedWrite("/work", "open", ("/work/create.txt",), a, "call", "denied"),
        RefusedWrite("/work", "open", ("/work/stat.txt",), a, "call", "denied"),
        RefusedWrite("/work", "mkdir", ("/work/nomk",), a, "call", "denied"),
        RefusedWrite("/work", "rename", ("/work/a.txt", "/work/norename"), a, "call", "denied"),
    ), done.files.refused
    assert done.files.refused_total == len(done.files.refused)
    assert done.files.faults == ()


FOLLOW = r"""
import _host, json, os, tempfile
out = {}

def mark(name):
    _host.call(b"mark:" + name.encode())

def calls():
    return sum(json.loads(_host.call(b"calls")).values())

mark("temporary")
with tempfile.TemporaryFile(dir="/tmp") as f:
    f.write(b"hello")
    f.seek(0)
    out["temporary"] = f.read().decode()
mark("named")
with tempfile.NamedTemporaryFile("wb", dir="/tmp", delete=False) as f:
    out["named"] = f.name
    f.write(b"x")
    f.flush()
    os.replace(f.name, "/tmp/final.bin")
mark("renamed while open")
f = open("/tmp/old.txt", "w")
os.rename("/tmp/old.txt", "/tmp/new.txt")
f.write("moved")
f.close()
mark("replaced while open")
f = open("/tmp/held.txt", "w")
open("/tmp/other.txt", "w").close()
os.rename("/tmp/other.txt", "/tmp/held.txt")
f.write("lost")
f.close()
mark("a folder renamed while open")
os.mkdir("/tmp/dir1")
with open("/tmp/dir1/x.txt", "w") as f:
    f.write("x")
fd = os.open("/tmp/dir1", os.O_RDONLY | os.O_DIRECTORY)
os.rename("/tmp/dir1", "/tmp/dir2")
relative = os.open("x.txt", os.O_RDONLY, dir_fd=fd)
out["a relative open after the rename"] = os.read(relative, 5).decode()
mark("a folder removed while open")
os.mkdir("/tmp/gone")
g = os.open("/tmp/gone", os.O_RDONLY | os.O_DIRECTORY)
os.rmdir("/tmp/gone")
os.mkdir("/tmp/gone")
with open("/tmp/gone/y", "w"):
    pass
before = calls()
for name, fn in [
    ("a relative open", lambda: os.open("y", os.O_RDONLY, dir_fd=g)),
    ("a relative stat", lambda: os.stat("y", dir_fd=g)),
]:
    try:
        fn()
        out[name] = "found"
    except OSError as e:
        out[name] = e.errno
out["provider calls through the removed folder"] = calls() - before
print(json.dumps(out))
"""


def test_open_files_follow_the_programs_renames_and_removals(artifacts_ready: Path) -> None:
    """In a writable mount at /tmp: `TemporaryFile` writes, reads back and closes with one
    `write(b"")` at open and one `remove`, leaving nothing; `NamedTemporaryFile` with
    `os.replace` inside its `with` lands the bytes at the final name only; a file renamed while
    open is written back to its new name only; a file replaced while open is never written back;
    a folder renamed while open resolves later relative opens under its new name; a folder
    removed and made again answers a relative open and stat through the old descriptor ENOENT,
    with no provider call."""
    provider = MemoryProvider({})

    def host(frame: bytes) -> bytes:
        if frame.startswith(b"mark:"):
            provider.log.append(("mark", frame[5:].decode()))
            return b""
        return json.dumps(provider.calls).encode()

    done = wasiverse.run(
        "python",
        ["-c", FOLLOW],
        mounts=[Mount(provider, "/tmp", writable=True)],
        on_host_call=host,
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done
    out = json.loads(done.stdout)
    named = out.pop("named")[len("/tmp") :]
    assert out == {
        "temporary": "hello",
        "a relative open after the rename": "x",
        "a relative open": 44,
        "a relative stat": 44,
        "provider calls through the removed folder": 0,
    }, out
    parts: dict[str, list[tuple[object, ...]]] = {}
    for entry in provider.log:
        if entry[0] == "mark":
            parts[entry[1]] = []
        else:
            list(parts.values())[-1].append(entry)
    temporary = parts["temporary"]
    name = temporary[0][1]
    assert temporary == [("write", name, b""), ("remove", name)], temporary
    assert parts["named"] == [
        ("write", named, b""),
        ("rename", named, "/final.bin"),
        ("write", "/final.bin", b"x"),
    ], parts["named"]
    assert parts["renamed while open"] == [
        ("write", "/old.txt", b""),
        ("rename", "/old.txt", "/new.txt"),
        ("write", "/new.txt", b"moved"),
    ]
    assert parts["replaced while open"] == [
        ("write", "/held.txt", b""),
        ("write", "/other.txt", b""),
        ("rename", "/other.txt", "/held.txt"),
    ]
    tree = provider.tree
    assert (tree["/final.bin"], tree["/new.txt"], tree["/held.txt"]) == (b"x", b"moved", b"")
    assert {name, named, "/old.txt", "/other.txt", "/dir1"}.isdisjoint(tree), sorted(tree)
    assert tree["/dir2/x.txt"] == b"x" and tree["/gone"] is None


# A file written with `os.write` and never closed: no Python object closes it at the end.
LEFT_OPEN = r"""
import _host, os, sys
ending = sys.argv[1]
fd = os.open("/work/f.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
os.write(fd, b"data")
_host.call(b"written")
if ending == "os._exit":
    os._exit(3)
elif ending == "an uncaught exception":
    raise ValueError("uncaught")
elif ending in ("out of fuel", "timeout", "cancelled"):
    while True:
        pass
elif ending == "out of file calls":
    while True:
        os.stat("/work/f.txt")
"""


def _end_with(ending: str, places: dict[str, object]) -> tuple[wasiverse.Completed, bool]:
    """LEFT_OPEN, ended as `ending` asks; and whether the program wrote before it ended."""
    cancel = threading.Event()
    written = threading.Event()

    def host(frame: bytes) -> bytes:
        written.set()
        if ending == "cancelled":
            cancel.set()
        return b""

    done = wasiverse.run(
        "python",
        ["-c", LEFT_OPEN, ending],
        on_host_call=host,
        cancel=cancel,
        timeout_s=3.0 if ending == "timeout" else 600,
        max_fuel=100_000_000 if ending == "out of fuel" else 10**12,
        **places,  # type: ignore[arg-type]
    )
    return done, written.is_set()


EXITS = {"exit 0": 0, "os._exit": 3, "an uncaught exception": 1}


@pytest.mark.parametrize("ending", list(EXITS))
def test_a_file_left_open_is_written_back_when_the_program_exits(
    artifacts_ready: Path, tmp_path: Path, ending: str
) -> None:
    """A file written with `os.write` and never closed is written back once when the program
    exits, whether it returns, calls `os._exit(3)` or raises: one create at open, then the bytes,
    as the same program's file in a writable grant holds them, and the exit is counted in fuel."""
    provider = MemoryProvider({})
    done, written = _end_with(ending, {"mounts": [Mount(provider, "/work", writable=True)]})
    assert written and (done.exit_code, done.stopped) == (EXITS[ending], None), done
    assert done.fuel_used is not None
    assert provider.log == [("write", "/f.txt", b""), ("write", "/f.txt", b"data")]
    assert done.files is not None and (done.files.refused, done.files.refused_total) == ((), 0)
    granted, _ = _end_with(ending, {"grants": [Grant(tmp_path, "/work", writable=True)]})
    assert (granted.exit_code, granted.stopped) == (done.exit_code, done.stopped), granted
    assert (tmp_path / "f.txt").read_bytes() == b"data"


@pytest.mark.parametrize("ending", ["out of fuel", "timeout", "cancelled"])
def test_a_file_left_open_is_thrown_away_when_the_run_is_stopped(
    artifacts_ready: Path, tmp_path: Path, ending: str
) -> None:
    """A mount holds the writes to a file the program has open, and a run stopped from outside,
    by its fuel limit, its deadline or a cancel, throws them away: the provider got the create
    at open and is called no more. A writable grant is a real folder, so the same file there
    keeps its bytes. The deadline case takes about three seconds."""
    provider = MemoryProvider({})
    done, written = _end_with(ending, {"mounts": [Mount(provider, "/work", writable=True)]})
    assert written and (done.exit_code, done.stopped) == (None, ending), done
    assert provider.log == [("write", "/f.txt", b"")]
    granted, _ = _end_with(ending, {"grants": [Grant(tmp_path, "/work", writable=True)]})
    assert (granted.exit_code, granted.stopped) == (None, ending), granted
    assert (tmp_path / "f.txt").read_bytes() == b"data"


def test_a_file_left_open_at_the_file_call_limit_is_thrown_away(artifacts_ready: Path) -> None:
    """A run stopped at its file-call limit is stopped at a limit like any other: the bytes of
    a file left open are not written back, and the provider is called no more."""
    provider = MemoryProvider({})
    done = wasiverse.run(
        "python",
        ["-c", LEFT_OPEN, "out of file calls"],
        mounts=[Mount(provider, "/work", writable=True)],
        on_host_call=lambda frame: b"",
        max_file_calls=5,
    )
    assert (done.exit_code, done.stopped) == (None, "out of file calls"), done
    assert provider.log == [("write", "/f.txt", b"")]


THREE_LEFT_OPEN = r"""
import os
fds = [os.open(f"/work/{n}.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC) for n in (1, 2, 3)]
for fd in fds:
    os.write(fd, b"bytes of %d" % fd)
print(fds == sorted(fds))
"""


def test_a_failed_write_back_at_the_ending_is_recorded(artifacts_ready: Path) -> None:
    """Three files left open at the ending; the provider refuses the first (EIO), raises
    ValueError for the second and takes the third: `run` raises nothing; the record holds the
    first ("denied") and the second ("fault", EIO, at "end") and names the fault; the third is
    written; the write-back made exactly three writes, in the order the files were opened."""
    provider = MemoryProvider({})

    def refused(path: str, data: bytes) -> Errno | None:
        return Errno.EIO if data else None

    def raises(path: str, data: bytes) -> None:
        if data:
            raise ValueError("the store broke")

    provider.answers.update({("write", "/1.txt"): refused, ("write", "/2.txt"): raises})
    done = wasiverse.run(
        "python", ["-c", THREE_LEFT_OPEN], mounts=[Mount(provider, "/work", writable=True)]
    )
    assert (done.exit_code, done.stdout) == (0, b"True\n"), done
    assert [e[1] for e in provider.log if e[0] == "write" and e[2]] == [
        "/1.txt",
        "/2.txt",
        "/3.txt",
    ]
    assert (provider.tree["/3.txt"] or b"").startswith(b"bytes of ")
    assert done.files.refused == (
        RefusedWrite("/work", "close", ("/work/1.txt",), Errno.EIO, "end", "denied"),
        RefusedWrite("/work", "close", ("/work/2.txt",), Errno.EIO, "end", "fault"),
    )
    assert [(f.method, f.path, f.error) for f in done.files.faults] == [
        ("close", "/work/2.txt", "write: ValueError: the store broke")
    ]


WRITE_ROWS = r"""
import json, os, shutil, sys, tempfile
B = sys.argv[1]
rows = []

def tree():
    out = []
    for path, folders, names in os.walk(B):
        rel = os.path.relpath(path, B)
        out += [os.path.normpath(os.path.join(rel, d)) + "/" for d in folders]
        for n in names:
            with open(os.path.join(path, n), "rb") as f:
                out.append(os.path.normpath(os.path.join(rel, n)) + "=" + f.read().hex())
    return sorted(out)

def row(name, fn):
    try:
        value = fn()
    except OSError as e:
        value = ["errno", e.errno]
    rows.append([name, value, tree()])

def put(path, data, mode="w"):
    with open(path, mode) as f:
        return f.write(data)

def with_fd(path, flags, fn):
    fd = os.open(path, flags)
    try:
        return fn(fd)
    finally:
        os.close(fd)

def second_x():
    held = open(B + "/x.txt", "x")
    try:
        return open(B + "/x.txt", "x")
    finally:
        held.close()

def temporary():
    with tempfile.TemporaryFile(dir=B) as f:
        f.write(b"hello")
        f.seek(0)
        return f.read().decode()

def named():
    with tempfile.NamedTemporaryFile("wb", dir=B, delete=False) as f:
        f.write(b"x")
        f.flush()
        os.replace(f.name, B + "/final.bin")
    with open(B + "/final.bin", "rb") as f:
        return f.read().decode()

def save():
    put(B + "/save.tmp", "saved")
    os.replace(B + "/save.tmp", B + "/save.txt")

def rmtree():
    os.makedirs(B + "/t/u")
    put(B + "/t/u/f", "f")
    shutil.rmtree(B + "/t")

W, R, A = os.O_RDWR, os.O_RDONLY, os.O_WRONLY | os.O_APPEND
row("create", lambda: put(B + "/new.txt", "n"))
row("x on an existing file", lambda: open(B + "/a.txt", "x"))
row("a second x of a name just created", second_x)
row("create under a missing parent", lambda: put(B + "/missing/x", "n"))
row("create under a file", lambda: put(B + "/a.txt/x", "n"))
row("open a folder for writing", lambda: open(B + "/d", "w"))
row("O_CREAT | O_RDONLY, then a write", lambda: with_fd(B + "/cr.txt", os.O_CREAT | R,
                                                       lambda fd: os.write(fd, b"q")))
row("append", lambda: put(B + "/a.txt", "++", "a"))
row("truncate by w", lambda: put(B + "/b.txt", ""))
row("os.truncate", lambda: os.truncate(B + "/a.txt", 3))
row("pwrite past the end", lambda: with_fd(B + "/a.txt", W, lambda fd: os.pwrite(fd, b"z", 10)))
row("a seek past the end, then a write", lambda: with_fd(
    B + "/a.txt", W, lambda fd: (os.lseek(fd, 20, 0), os.write(fd, b"s"))))
row("a write on a read-only descriptor", lambda: with_fd(B + "/a.txt", R,
                                                        lambda fd: os.write(fd, b"x")))
row("pwrite on an append descriptor", lambda: with_fd(B + "/b.txt", A,
                                                     lambda fd: os.pwrite(fd, b"P", 0)))
row("fstat size after a write", lambda: with_fd(
    B + "/new.txt", W, lambda fd: (os.write(fd, b"12345"), os.fstat(fd).st_size)))
row("mkdir of an existing path", lambda: os.mkdir(B + "/d"))
row("mkdir under a missing parent", lambda: os.mkdir(B + "/missing/x"))
row("rmdir of a non-empty folder", lambda: os.rmdir(B + "/d"))
row("rmdir of a file", lambda: os.rmdir(B + "/a.txt"))
row("remove of a folder", lambda: os.remove(B + "/e"))
row("remove of a missing file", lambda: os.remove(B + "/missing.txt"))
row("rename a file to a new name", lambda: os.rename(B + "/new.txt", B + "/new2.txt"))
row("rename a file over a file", lambda: os.rename(B + "/new2.txt", B + "/b.txt"))
row("rename a folder over an empty folder", lambda: (os.mkdir(B + "/g"),
                                                    os.rename(B + "/d", B + "/g")))
row("rename a folder over a non-empty folder", lambda: (os.mkdir(B + "/h"), put(B + "/h/k", "k"),
                                                       os.rename(B + "/e", B + "/h")))
row("rename a file over a folder", lambda: os.rename(B + "/a.txt", B + "/e"))
row("rename a folder over a file", lambda: os.rename(B + "/e", B + "/a.txt"))
row("rename a folder into its own subfolder", lambda: os.rename(B + "/g", B + "/g/sub"))
row("rename a path onto itself", lambda: os.rename(B + "/a.txt", B + "/a.txt"))
row("rename to a read-only grant", lambda: os.rename(B + "/a.txt", "/ro/a.txt"))
row("link to a read-only grant", lambda: os.link(B + "/a.txt", "/ro/a.txt"))
row("TemporaryFile", temporary)
row("NamedTemporaryFile and os.replace", named)
row("shutil.copyfile", lambda: shutil.copyfile(B + "/a.txt", B + "/copy.txt"))
row("shutil.copy2", lambda: shutil.copy2(B + "/b.txt", B + "/copy2.txt"))
row("os.replace, an atomic save", save)
row("shutil.rmtree", rmtree)
row("shutil.move to another writable folder", lambda: (put(B + "/mv.txt", "m"),
                                                      shutil.move(B + "/mv.txt", "/w2/mv.txt")))
row("rename to another writable folder", lambda: os.rename(B + "/save.txt", "/w2/save.txt"))
row("sorted listing", lambda: sorted(os.listdir(B)))

# Where a mount answers otherwise than a grant on purpose, asserted for each.
f = open(B + "/u.txt", "w")
f.write("u")
f.flush()
row("unflushed writes", lambda: os.stat(B + "/u.txt").st_size)
f.close()
one, two = open(B + "/two.txt", "w"), open(B + "/two.txt", "r+")
one.write("1111")
one.flush()
two.write("22")
two.flush()
two.close()
one.close()
row("two descriptors, one path", lambda: open(B + "/two.txt").read())
row("link within", lambda: os.link(B + "/a.txt", B + "/l.txt"))
row("symlink within", lambda: os.symlink("a.txt", B + "/s"))
row("utime", lambda: (os.utime(B + "/a.txt", (1, 2)), os.stat(B + "/a.txt").st_mtime_ns))
print(json.dumps(rows))
"""
# Each row the mount answers otherwise on purpose: (the grant's answer, the mount's). A mount
# writes a file back to the provider at its close, keeps one copy per open, and has no links
# and no times of its own.
MOUNT_DIFFERS = {
    "unflushed writes": (1, 0),
    "two descriptors, one path": ("2211", "1111"),
    "link within": (None, ["errno", 58]),
    "symlink within": (None, ["errno", 58]),
    "utime": ([None, 2000000000], [None, 0]),
}


@pytest.mark.skipif(os.name != "posix", reason="a grant's answers are the host's: POSIX's here")
def test_a_writable_mount_answers_as_a_writable_grant_does(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """The same tree as an in-memory writable mount and as a writable grant on disk: each row
    gives the same result or errno and leaves the same tree, read by the program after each
    change, but for the rows where a mount answers otherwise on purpose, each asserted as
    decided. A rename or a move to another writable folder is EXDEV on both and `shutil.move`
    copies across; a mount's refusals are recorded, with no fault."""
    results = {}
    for side in ("grant", "mount"):
        tree = write_tree(tmp_path / f"tree-{side}")
        ro, w2 = tmp_path / f"ro-{side}", tmp_path / f"w2-{side}"
        ro.mkdir()
        w2.mkdir()
        grants = [Grant(ro, "/ro"), Grant(w2, "/w2", writable=True)]
        provider = MemoryProvider()
        if side == "grant":
            grants.append(Grant(tree, "/work", writable=True))
        mounts = [Mount(provider, "/work", writable=True)] if side == "mount" else []
        done = wasiverse.run("python", ["-c", WRITE_ROWS, "/work"], grants=grants, mounts=mounts)
        assert (done.exit_code, done.stderr) == (0, b""), done
        results[side] = {name: (value, listing) for name, value, listing in json.loads(done.stdout)}
        if side == "mount":
            assert done.files.faults == ()
            assert {r.at for r in done.files.refused} <= {"call"}
            assert sorted(p.name for p in tree.iterdir()) == ["a.txt", "b.txt", "d", "e"]
        assert list(ro.iterdir()) == []
        assert sorted(p.name for p in w2.iterdir()) == ["mv.txt"]
    grant, mount = results["grant"], results["mount"]
    assert len(grant) == len(mount) == 45, len(grant)
    for name, (want_grant, want_mount) in MOUNT_DIFFERS.items():
        assert (grant[name][0], mount[name][0]) == (want_grant, want_mount), name
    assert grant["rename to another writable folder"][0] == ["errno", 75]
    differ = {}
    before_the_differences = True
    for name in grant:
        if name == "unflushed writes":
            before_the_differences = False  # from here on the trees differ by those rows
        if name in MOUNT_DIFFERS:
            continue
        if grant[name][0] != mount[name][0]:
            differ[name] = (grant[name][0], mount[name][0])
        if before_the_differences and grant[name][1] != mount[name][1]:
            differ[name + " (tree)"] = (grant[name][1], mount[name][1])
    assert differ == {}, differ
    if sys.platform == "linux":
        assert grant["remove of a folder"][0] == ["errno", 31]
    assert mount["remove of a folder"][0] == ["errno", 31]
    assert mount["rename a folder over a file"][0] == ["errno", 54]


LINKS_AND_TIMES = r"""
import _host, json, os, shutil
out = {}

def row(name, fn):
    before = int(_host.call(b"total"))
    try:
        value = fn()
    except OSError as e:
        value = ["errno", e.errno]
    out[name] = [value, int(_host.call(b"total")) - before]

row("link within", lambda: os.link("/work/a.txt", "/work/l.txt"))
row("symlink within", lambda: os.symlink("a.txt", "/work/s"))
row("link to a writable grant", lambda: os.link("/work/a.txt", "/w2/l.txt"))
row("link to a read-only grant", lambda: os.link("/work/a.txt", "/ro/l.txt"))
row("utime of a file", lambda: os.utime("/work/a.txt", (1, 2)))
row("utime of the mount", lambda: os.utime("/work", (1, 2)))
out["stat after"] = os.stat("/work/a.txt").st_mtime_ns
row("shutil.copy2 within", lambda: shutil.copy2("/work/a.txt", "/work/c.txt"))
print(json.dumps(out))
"""


def test_links_and_times_in_a_writable_mount(artifacts_ready: Path, tmp_path: Path) -> None:
    """`os.link` and `os.symlink` within a writable mount are ENOTSUP, `os.link` to a writable
    grant EXDEV and to a read-only grant EPERM, each with no provider call; `os.utime` of a file
    succeeds after one `stat`, which finds it as a grant would, and of the mount's own path with
    no call; `os.stat` then shows the provider's `mtime_ns`; `shutil.copy2` within the mount
    succeeds."""

    class Timed(MemoryProvider):
        def stat(self, path: str) -> Stat | Errno:
            answer = super().stat(path)
            return Stat(answer.kind, answer.size, 7) if isinstance(answer, Stat) else answer

    provider = Timed()
    ro, w2 = tmp_path / "ro", tmp_path / "w2"
    ro.mkdir()
    w2.mkdir()
    done = wasiverse.run(
        "python",
        ["-c", LINKS_AND_TIMES],
        mounts=[Mount(provider, "/work", writable=True)],
        grants=[Grant(ro, "/ro"), Grant(w2, "/w2", writable=True)],
        on_host_call=lambda frame: str(provider.total()).encode(),
    )
    assert (done.exit_code, done.stderr) == (0, b""), done
    out = json.loads(done.stdout)
    copy2 = out.pop("shutil.copy2 within")
    assert out == {
        "link within": [["errno", 58], 0],
        "symlink within": [["errno", 58], 0],
        "link to a writable grant": [["errno", 75], 0],
        "link to a read-only grant": [["errno", 63], 0],
        "utime of a file": [None, 1],
        "utime of the mount": [None, 0],
        "stat after": 7,
    }, out
    assert copy2[0] == "/work/c.txt" and provider.tree["/c.txt"] == provider.tree["/a.txt"]
    assert (list(ro.iterdir()), list(w2.iterdir())) == ([], [])


UNLINKED_AT_THE_ENDING = r"""
import _host, os, sys
held = os.open("/w/a.txt", os.O_WRONLY)
os.write(held, b"stale")
os.replace("/w/b.txt", "/w/a.txt")  # the held file is replaced while open
temp = os.open("/w/t", os.O_RDWR | os.O_CREAT | os.O_EXCL)
os.write(temp, b"temp")
os.remove("/w/t")  # removed while open, as TemporaryFile does
if sys.argv[1] == "os._exit":
    os._exit(0)
_host.call(b"cancel")
while True:
    pass
"""


@pytest.mark.parametrize(("ending", "stopped"), [("os._exit", None), ("cancel", "cancelled")])
def test_unlinked_files_are_not_written_back_at_the_ending(
    artifacts_ready: Path, ending: str, stopped: str | None
) -> None:
    """A file replaced by a rename while open and a file removed while open, both left open at
    an ending that is not their close (`os._exit`, a cancel): neither is written back, so the
    provider holds the replacement's bytes and no temporary name, and the only `write` is the
    create at open."""
    provider, event = MemoryProvider(), threading.Event()
    done = wasiverse.run(
        "python",
        ["-c", UNLINKED_AT_THE_ENDING, ending],
        mounts=[Mount(provider, "/w", writable=True)],
        on_host_call=lambda frame: (event.set(), b"")[1],
        cancel=event,
    )
    assert (done.stopped, done.stderr) == (stopped, b""), done
    assert provider.log == [
        ("rename", "/b.txt", "/a.txt"),
        ("write", "/t", b""),
        ("remove", "/t"),
    ], provider.log
    assert provider.tree["/a.txt"] == b"b\n" and "/t" not in provider.tree
    assert done.files is not None and (done.files.refused, done.files.refused_total) == ((), 0)


SET_TIMES = r"""
import _host, errno, json, os, sys
out = {}
for where in sys.argv[1:]:
    before = int(_host.call(b"total"))
    try:
        os.utime(where + "/missing.txt", (1, 2))
        value = None
    except OSError as e:
        value = [type(e).__name__, errno.errorcode[e.errno]]
    out[where] = [value, int(_host.call(b"total")) - before]
print(json.dumps(out))
"""


def test_set_times_of_a_missing_path_on_a_mount_answers_as_a_grant(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    provider = MemoryProvider()
    tree = dict(provider.tree)
    done = wasiverse.run(
        "python",
        ["-c", SET_TIMES, "/work", "/granted"],
        mounts=[Mount(provider, "/work", writable=True)],
        grants=[Grant(tmp_path, "/granted", writable=True)],
        on_host_call=lambda frame: str(provider.total()).encode(),
    )
    assert (done.exit_code, done.stderr) == (0, b""), done
    assert json.loads(done.stdout) == {
        "/work": [["FileNotFoundError", "ENOENT"], 1],
        "/granted": [["FileNotFoundError", "ENOENT"], 0],
    }
    assert provider.tree == tree
    assert list(tmp_path.iterdir()) == []
