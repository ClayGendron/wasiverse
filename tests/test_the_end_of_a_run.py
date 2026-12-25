"""The end of a run: exit handlers, finalizers, flushes, and warnings, in CPython's order.

A program can leave work for its own end: files open and unflushed, finalizers that write,
atexit handlers, generators suspended in a try, a database mid-transaction. Each of those happens
as it would natively, and the run never traps at its end, even with the memory limit filled to its
last bytes. The finalizers run on the objects where they are, wherever they are held, and nothing is
taken apart before them. An object is finalized before those it reaches, so a file writes its last
bytes to one that is still open.
"""

from __future__ import annotations

import bz2
import gzip
import lzma
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

KIB = 1024
MIB = 1024 * KIB
LIMIT = 64 * MIB  # the memory limit of the checks that fill the heap


def _filled(room: int, code: str) -> str:
    """`code`, then the heap filled to its last bytes under the memory limit, `room` bytes of it
    given back as one block. The filler is a global, so the end of the run frees it."""
    return (
        code + "_hold = []\n"
        "def _fill(room):\n"
        "    spare = bytearray(room) if room else None\n"
        "    size = 1 << 20\n"
        "    while size >= 16:\n"
        "        try:\n"
        "            while True:\n"
        "                _hold.append(bytearray(size))\n"
        "        except MemoryError:\n"
        "            size //= 4\n"
        "    return spare\n"
        f"_spare = _fill({room})\n"
        "del _spare\n"
    )


# A finalizer drops a 10 MiB block, then asks for 4 MiB with 1 MiB of room: Pillow's image
# memory comes from the C library's allocator, outside Python's domains, and numpy's data
# from Python's raw domain: either must find room at the end.
LATE = (
    "import os\n"
    "class N:\n"
    "    def __init__(self, make):\n"
    "        self.big = [bytes(10 << 20)]\n"
    "        self.make = make\n"
    "    def __del__(self, write=os.write):\n"
    "        self.big.clear()\n"
    "        write(1, b'%d\\n' % self.make())\n"
)
PILLOW_LATE = (
    LATE + "from PIL import Image\n"
    "Image.new('L', (1, 1), 1).getpixel((0, 0))\n"  # what Pillow imports on first use, imported
    "n = N(lambda: Image.new('L', (2048, 2048), 1).getpixel((2047, 2047)))\n"
)
NUMPY_LATE = LATE + "import numpy\nn = N(lambda: int(numpy.ones(4 << 20, dtype=numpy.uint8)[-1]))\n"
CHURN = (
    "import os\n"
    "class F:\n"
    "    def __del__(self, write=os.write):\n"
    "        for _ in range(100):\n"
    "            b = bytearray(64 << 10)\n"
    "            del b\n"
    "        write(1, b'churned\\n')\n"
    "f = F()\n"
)
RENDERER = (
    "import os\n"
    "from matplotlib.backends.backend_agg import RendererAgg\n"
    "class R:\n"
    "    def __del__(self, make=RendererAgg, write=os.write):\n"
    "        r = make(256, 256, 72)\n"
    "        write(1, b'renderer %d\\n' % r.width)\n"
)
SQLITE = (
    "import sqlite3\n"
    "c = sqlite3.connect('t.db')\n"
    "c.execute('create table t(x)')\n"
    "c.execute('insert into t values (0)')\n"
    "c.commit()\n"
    "c.executemany('insert into t values (?)', [(i,) for i in range(1, 1001)])\n"
)
ROOMS = {
    # name: (room, program, its lines)
    "room 0": (0, "print('start')\n", "filled\nstart\n"),  # os.write's line, then print's
    "a NULL before the budget": (512 * KIB, CHURN, "churned\n"),
    "Pillow's allocator, outside the domains": (MIB, PILLOW_LATE, "1\n"),
    "numpy's data, in the raw domain": (MIB, NUMPY_LATE, "1\n"),
    "C++ new": (2 * MIB, RENDERER + "r = R()\n", "renderer 256\n"),
    "a sqlite rollback": (2 * MIB, SQLITE, ""),
}


D = "class D:\n    def __init__(s, n): s.n = n\n    def __del__(s): print('del', s.n)\n"
IMPORTS = (
    "class E:\n    def __del__(s):\n        try:\n"
    "            import fractions; print('import ok')\n"
    "        except Exception as x: print('import failed', type(x).__name__)\n"
)
SCANDIR = (
    "import os, json, warnings\nwarnings.simplefilter('always')\n"
    "for n in 'xy': open(n + '.txt', 'w').close()\n"
)
FILE = "f = open('a.txt', 'w'); f.write('x' * 100)\ndef g(): pass\n"
PROBES = {
    "unclosed file": ("f = open('a.txt', 'w'); f.write('x' * 100)", "", 0, "", "a.txt:100"),
    "gzip left open and a def": (
        "import gzip\ng = gzip.open('a.gz', 'wb'); g.write(b'x' * 1000)\ndef h(): pass",
        "",
        0,
        "",
        "a.gz:ok",  # where CPython's own end leaves a broken one
    ),
    "atexit order": (
        "import atexit\nfor c in 'abc': atexit.register(print, c)",
        "c/b/a",
        0,
        "",
        "",
    ),
    "an atexit handler raises": (
        "import atexit\natexit.register(print, 'after')\natexit.register(lambda: 1/0)",
        "after",
        0,
        "Exception ignored,ZeroDivisionError,Error",
        "",
    ),
    "__del__ in __main__, in order": (D + "a = D(1); b = D(2)", "del 1/del 2", 0, "", ""),
    "__del__ of cyclic garbage": (
        D + "x = D('cycle'); x.me = x; del x",
        "del cycle",
        0,
        "",
        "",
    ),
    "a weakref callback": (
        "import weakref\nclass C: pass\nc = C()\nr = weakref.ref(c, lambda r: print('cb'))",
        "",
        0,
        "",
        "",
    ),
    "weakref.finalize": (
        "import weakref\nclass C: pass\nc = C()\nweakref.finalize(c, print, 'fin')",
        "fin",
        0,
        "",
        "",
    ),
    "a suspended generator's finally": (
        "def gen():\n    try:\n        yield 1\n    finally:\n        print('gen closed')\n"
        "g = gen(); next(g)",
        "gen closed",
        0,
        "",
        "",
    ),
    "__del__ hung on a pre-imported module": (
        D + "import json\njson.hung = D('json-hung')",
        "del json-hung",
        0,
        "",
        "",
    ),
    "a ZipFile hung on a pre-imported module": (
        "import json, zipfile\njson.z = zipfile.ZipFile('a.zip', 'w')\n"
        "json.z.writestr('m', 'x' * 10)",
        "",
        0,
        "",
        "a.zip:ok",
    ),
    "__del__ hung on a module imported later": (
        D + "import fractions\nfractions.hung = D('fractions-hung')",
        "del fractions-hung",
        0,
        "",
        "",
    ),
    "a weakref callback on a pre-imported class": (
        "import weakref, json\nclass K(json.JSONEncoder): pass\n"
        "r = weakref.ref(K, lambda r: print('cb class'))\njson.keep = r",
        "",
        0,
        "",
        "",
    ),
    "streams without a newline": (
        "import sys\nsys.stdout.write('out no newline'); sys.stderr.write('err no newline')",
        "out no newline",
        0,
        "err no newline",
        "",
    ),
    "stdout replaced by a file": (
        "import sys\nsys.stdout = open('out.txt', 'w')\nprint('hi')",
        "",
        0,
        "",
        "out.txt:3",
    ),
    "stdout wrapped again": (
        "import sys, io\nsys.stdout = io.TextIOWrapper(sys.stdout.detach(), encoding='utf-8')\n"
        "print('hi')",
        "hi",
        0,
        "",
        "",
    ),
    "stdout and stderr given to a codec": (
        "import sys, codecs\nw = codecs.getwriter('utf-8')\n"
        "sys.stdout, sys.stderr = w(sys.stdout.detach()), w(sys.stderr.detach())\n"
        "print('hi'); print('Error', file=sys.stderr)",
        "hi",
        0,
        "Error",
        "",
    ),
    "stdout left detached": (
        "import sys\nkept = sys.stdout.detach()",
        "",
        120,
        "Exception ignored,Error",
        "",
    ),
    "a last write that fails": (
        "import io\nclass R(io.RawIOBase):\n    def writable(s): return True\n"
        "    def write(s, b): raise OSError('no room')\nf = io.BufferedWriter(R()); f.write(b'x')",
        "",
        0,
        "Exception ignored,OSError,Error",
        "",
    ),
    "a finalizer opens a file and hangs it on a module": (
        "import json\nclass E:\n    def __del__(s):\n"
        "        json.f = open('a.txt', 'w'); json.f.write('x' * 100)\ne = E()",
        "",
        0,
        "",
        "a.txt:100",
    ),
    "a finalizer writes to a file opened before": (
        "log = open('a.txt', 'w')\nclass E:\n    def __del__(s): log.write('x' * 100)\ne = E()",
        "",
        0,
        "",
        "a.txt:100",  # where CPython closes the file first
    ),
    "__main__ renamed, and its function on a module": (
        D + "import json\n__name__ = 'other'\ndef g(): pass\njson.g = g\nd = D('main')",
        "del main",
        0,
        "",
        "",
    ),
    "a function threading was given": (
        "import threading\nthreading._register_atexit(print, 'threading')\n"
        "import atexit\natexit.register(print, 'atexit')",
        "threading/atexit",
        0,
        "",
        "",
    ),
    "SystemExit('bye')": ("raise SystemExit('bye')", "", 1, "bye", ""),
    "a stdout whose flush fails": (
        "import sys\nclass W:\n    def write(s, x): return len(x)\n"
        "    def flush(s): raise OSError('no')\nsys.stdout = W()",
        "",
        120,
        "Exception ignored,OSError,Error",
        "",
    ),
    "a logging MemoryHandler": (
        "import logging, logging.handlers\n"
        "h = logging.handlers.MemoryHandler(100, target=logging.FileHandler('log.txt'))\n"
        "logging.getLogger().addHandler(h)\nlogging.warning('w')",
        "",
        0,
        "",
        "log.txt:2",
    ),
    "a NamedTemporaryFile left open": (
        "import tempfile\nt = tempfile.NamedTemporaryFile(dir='.', prefix='tmp')",
        "",
        0,
        "",
        "",
    ),
    "a TemporaryDirectory left": (
        "import tempfile\nd = tempfile.TemporaryDirectory(dir='.', prefix='tmpd')",
        "",
        0,
        "",
        "",
    ),
    "an uncommitted sqlite3 insert": (
        "import sqlite3\nc = sqlite3.connect('t.db')\nc.execute('create table t(x)'); c.commit()\n"
        "c.execute('insert into t values (1)')",
        "",
        0,
        "",
        "t.db:rows=0",
    ),
    "an audit hook holds a file": (
        "import sys\ndef make():\n    f = open('a.txt', 'w'); f.write('x' * 100)\n"
        "    return lambda *a: f\nsys.addaudithook(make())",
        "",
        0,
        "",
        "a.txt:100",
    ),
    "__del__ sees sys.modules": (
        "import sys\nclass E:\n"
        "    def __del__(s): print('json is', type(sys.modules.get('json')).__name__)\ne = E()",
        "json is module",
        0,
        "",
        "",
    ),
    "__del__ imports": (IMPORTS + "e = E()", "import ok", 0, "", ""),
    "__del__ of a cycle that imports": (
        IMPORTS + "e = E(); e.me = e; del e",
        "import ok",
        0,
        "",
        "",
    ),
    "atexit, then __del__": (
        D + "import atexit\natexit.register(print, 'atexit')\nd = D('main')",
        "atexit/del main",
        0,
        "",
        "",
    ),
    "__del__ sees a global module": (
        "import os\nclass E:\n    def __del__(s): print('sep', repr(os.sep))\ne = E()",
        "sep '/'",
        0,
        "",
        "",
    ),
    "an audit hook sees teardown": (
        "import sys\n"
        "sys.addaudithook(lambda e, a: print(e) if e.startswith('cpython._PySys') else None)",
        "",
        0,
        "",
        "",
    ),
    "gc.callbacks": (
        "import gc\n"
        "gc.callbacks.append(lambda phase, info: print('gc', phase) if phase == 'stop' else None)",
        "gc stop",
        0,
        "",
        "",
    ),
    "a profiler set": (
        "import sys\nn = []\nsys.setprofile(lambda f, e, a: n.append(e))\n"
        "atexit = __import__('atexit')\natexit.register(lambda: print('calls so far', len(n) > 0))",
        "calls so far True",
        0,
        "",
        "",
    ),
    "__stdout__ written, stdout replaced": (
        "import sys\nsys.__stdout__.write('dunder no newline')\nsys.stdout = sys.stderr",
        "dunder no newline",
        0,
        "",
        "",
    ),
    "__del__ on an untracked instance": (
        "import gc\nclass E:\n    __slots__ = ()\n    def __del__(s): print('del slots')\ne = E()\n"
        "import sys; print('tracked', gc.is_tracked(e), file=sys.stderr)",
        "del slots",
        0,
        "",
        "",
    ),
    "a profiler watches teardown": (
        "import sys\nsys.setprofile(lambda f, e, a: sys.__stderr__.write('P') "
        "if e == 'call' and f.f_code.co_name == '__del__' else None)\n"
        "class E:\n    def __del__(s): pass\ne = E()",
        "",
        0,
        "",
        "",
    ),
    "a StringIO and a closed file left": (
        "import io\ns = io.StringIO('x')\nf = open('a.txt', 'w'); f.write('y'); f.close()\n"
        "print('ok')",
        "ok",
        0,
        "",
        "a.txt:1",
    ),
    "a sys.monitoring tool": (
        "import sys\nm = sys.monitoring\nm.use_tool_id(3, 'probe')\n"
        "m.register_callback(3, m.events.PY_START, lambda code, off: print('start', code.co_name)"
        " if code.co_name == '_remove' else None)\nm.set_events(3, m.events.PY_START)",
        "",
        0,
        "",
        "",
    ),
    "scandir left open, warnings on": (
        SCANDIR + "it = os.scandir('.')\nnext(it, None)\nprint('ok')",
        "ok",
        0,
        "ResourceWarning",
        "x.txt:0 y.txt:0",
    ),
    "scandir hung on a pre-imported module": (
        SCANDIR + "json.it = os.scandir('.')\nnext(json.it, None)\nprint('ok')",
        "ok",
        0,
        "",  # where CPython warns of it: no collector tracks the iterator, and none finds it here
        "x.txt:0 y.txt:0",
    ),
    "tracemalloc tracing at the end": (
        "import tracemalloc\ntracemalloc.start()\n" + FILE + "print('tracing', "
        "tracemalloc.is_tracing())",
        "tracing True",
        0,
        "",
        "a.txt:100",
    ),
    "tracemalloc stopped by an atexit handler": (
        "import atexit, tracemalloc\ntracemalloc.start()\natexit.register(tracemalloc.stop)\n"
        + FILE
        + "print('tracing', tracemalloc.is_tracing())",
        "tracing True",
        0,
        "",
        "a.txt:100",
    ),
    "tracemalloc started in teardown": (
        "import tracemalloc\nclass E:\n    def __del__(s, t=tracemalloc):\n        t.start()\n"
        "        x = [bytes(100) for _ in range(1000)]\n"
        "        print('traced', t.get_traced_memory()[0] > 0)\ne = E()\n" + FILE,
        "traced True",
        0,
        "",
        "a.txt:100",
    ),
}


SESSION = (
    "f = open('a.txt', 'w'); f.write('x' * 100)\ndef g(): pass\nimport atexit\n"
    "atexit.register(lambda: open('b.txt', 'w').write('atexit'))\n",
    "class D:\n    def __del__(s): open('c.txt', 'w').write('del')\nd = D()\nimport json\n"
    "json.keep = open('e.txt', 'w'); json.keep.write('y' * 50)\n",
)

STDERR_KINDS = (
    "Exception ignored",
    "ZeroDivisionError",
    "bye",
    "OSError",
    "err no newline",
    "ResourceWarning",
    "Error",
)


def _stderr_kinds(err: str) -> str:
    kinds: list[str] = []
    for line in err.splitlines():
        kinds += [k for k in STDERR_KINDS if k in line and k not in kinds]
    return ",".join(kinds)


def _left(root: Path) -> str:
    """The files a program left in its root, each with what matters of it. The sandbox's own
    /tmp is not the program's, and is left out."""
    out = []
    for p in sorted(root.iterdir()):
        n = p.name
        if n in ("__pycache__", "usr", "tmp"):
            continue
        if n.startswith("tmp"):
            out.append("tmp*")
        elif n.endswith(".zip"):
            try:
                out.append(n + (":ok" if zipfile.ZipFile(p).read("m") else ":BAD"))
            except Exception:
                out.append(n + ":BAD")
        elif n.endswith(".gz"):
            try:
                out.append(n + (":ok" if len(gzip.open(p).read()) == 1000 else ":short"))
            except Exception:
                out.append(n + ":BAD")
        elif n == "t.db":
            rows = sqlite3.connect(p).execute("select count(*) from t").fetchone()[0]
            out.append(f"{n}:rows={rows}")
        else:
            out.append(f"{n}:{p.stat().st_size}")
    return " ".join(out)


@pytest.mark.parametrize("probe", list(PROBES))
def test_a_program_ends_as_cpython_ends(tmp_path: Path, probe: str) -> None:
    """What a program leaves to its end happens in CPython's order: its stdout, exit code, the
    kinds of thing stderr says, and the files it leaves are native CPython's, but for what a module
    still holds."""
    code, stdout, rc, kinds, files = PROBES[probe]
    root = tmp_path / "root"
    root.mkdir()
    done = wasiverse.run("python", ["-c", code], root=root)
    assert done.stopped is None, done
    got = (
        done.stdout.decode().strip().replace("\n", "/"),
        done.exit_code,
        _stderr_kinds(done.stderr.decode(errors="replace")),
        _left(root),
    )
    assert got == (stdout, rc, kinds, files), got


@pytest.mark.parametrize("case", list(ROOMS))
def test_a_programs_end_with_the_heap_full_never_traps(tmp_path: Path, case: str) -> None:
    """Under a 64 MiB memory limit, a program fills the heap and gives back a little room. Its
    end runs as native's does, with its lines, exit 0 and no exception ignored, and never traps,
    whether what runs at the end asks Python, the C library, C++ or sqlite for memory."""
    room, code, lines = ROOMS[case]
    program = _filled(room, code)
    if case == "room 0":
        program = "import os\n" + program + "os.write(1, b'filled\\n')\n"
    done = wasiverse.run("python", ["-c", program], root=tmp_path, max_memory_bytes=LIMIT)
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-1500:]
    assert done.stdout.decode() == lines
    err = done.stderr.decode(errors="replace")
    if case == "room 0":  # a heap full to its last bytes: CPython's own end may find no room
        assert all(
            "MemoryError" in line or "Exception ignored" in line
            for line in err.splitlines()
            if line.strip()
        ), err
    else:
        assert "Exception ignored" not in err and "Error" not in err, err[-400:]
    if case == "a sqlite rollback":
        db = tmp_path / "t.db"
        assert sqlite3.connect(db).execute("select count(*) from t").fetchone() == (1,)


def test_a_failed_cpp_new_at_the_end_never_traps(tmp_path: Path) -> None:
    """With 128 KiB of room, a finalizer asks C++ for a 256 KiB pixel buffer at the program's
    end: the allocation fails as it would natively, C++ throws bad_alloc, and the run ends with
    exit 0 and no trap."""
    code = RENDERER + "r = R()\nr.me = r\ndel r\n"
    done = wasiverse.run(
        "python", ["-c", _filled(128 * KIB, code)], root=tmp_path, max_memory_bytes=LIMIT
    )
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-1500:]


def test_a_sessions_end_runs_as_cpythons(tmp_path: Path) -> None:
    """A session's turns leave an unclosed file beside a function, an atexit handler that writes
    a file, a finalizer that writes one, and a file hung on a module imported before. Closing the
    session ends Python as a run ends: all four files are written whole."""
    session = wasiverse.open_session("python", root=tmp_path)
    for code in SESSION:
        assert session.run(code).exit_code == 0
    assert session.close() is None
    assert session.ended_reason == "closed"
    left = {p.name: p.stat().st_size for p in tmp_path.iterdir() if p.suffix == ".txt"}
    assert left == {"a.txt": 100, "b.txt": 6, "c.txt": 3, "e.txt": 50}, left


def test_a_file_the_programs_own_module_holds_is_flushed(tmp_path: Path) -> None:
    """A module beside the program keeps a log open, as many do. Its last lines are written at the
    end of a run and of a session, and the text layer over it is written first."""
    (tmp_path / "mine.py").write_text(
        "log = open('/log.txt', 'a')\ndef say(x): log.write(x + '\\n')\n", encoding="utf-8"
    )
    code = "import sys; sys.path.insert(0, '/'); import mine; mine.say('kept')"
    assert wasiverse.run("python", ["-c", code], root=tmp_path).exit_code == 0
    with wasiverse.open_session("python", root=tmp_path) as session:
        assert session.run(code).exit_code == 0
    assert (tmp_path / "log.txt").read_text(encoding="utf-8") == "kept\nkept\n"


# What a program's own module leaves open, in a file each, with what must be found in it.
MINE = """
import bz2, dbm.dumb, gzip, lzma, shelve, tempfile, zipfile
log = open("log.txt", "w"); log.write("kept")
b = bz2.open("a.bz2", "wt"); b.write("kept")
g = gzip.open("a.gz", "wt"); g.write("kept")
x = lzma.open("a.xz", "wt"); x.write("kept")
z = zipfile.ZipFile("a.zip", "w"); z.writestr("m", "kept")
y = zipfile.ZipFile("b.zip", "w"); part = y.open("m", "w"); part.write(b"kept")
s = shelve.open("a.db", writeback=True); s["a"] = []; s["a"].append("kept")
d = shelve.Shelf(dbm.dumb.open("b"), writeback=True); d["a"] = []; d["a"].append("kept")
t = tempfile.NamedTemporaryFile(dir=".", prefix="gone")
class Rows:
    def __init__(self): self.f = open("rows.txt", "w"); self.rows = ["kept"]
    def __del__(self): self.f.write(self.rows[0]); self.f.close()
rows = Rows()
def steps():
    try: yield
    finally:
        with open("steps.txt", "w") as f: f.write("kept")
running = steps(); next(running)
"""
READ = """
import dbm.dumb, shelve
with shelve.open("a.db", "r") as s, shelve.Shelf(dbm.dumb.open("b", "r")) as d:
    print(s["a"], d["a"])
"""


def _in_a_run(code: str, root: Path) -> None:
    done = wasiverse.run("python", ["-c", code], root=root)
    assert (done.exit_code, done.stderr) == (0, b""), done


def _in_a_session(code: str, root: Path) -> None:
    with wasiverse.open_session("python", root=root) as session:
        done = session.run(code)
    assert (done.exit_code, done.stderr) == (0, b""), done


def _from_a_snapshot(code: str, root: Path) -> None:
    snapshot = wasiverse.make_snapshot("python", "import json")
    done = wasiverse.run("python", ["-c", code], root=root, snapshot=snapshot)
    assert (done.exit_code, done.stderr) == (0, b""), done


@pytest.mark.parametrize("held", ["by a module", "by __main__"])
@pytest.mark.parametrize("way", [_in_a_run, _in_a_session, _from_a_snapshot])
def test_what_a_program_leaves_open_is_finished(tmp_path: Path, way: Any, held: str) -> None:
    """A program, or a module of its own, leaves a compressed file of each kind, an archive, a file
    within an archive, a shelf, an object that writes its rows as it goes, and a generator within
    a try. Each is whole after a run, a session, and a run from a snapshot."""
    code = MINE
    if held == "by a module":
        (tmp_path / "mine.py").write_text(MINE, encoding="utf-8")
        code = "import sys; sys.path.insert(0, '/'); import mine"
    way(code, tmp_path)
    assert bz2.decompress((tmp_path / "a.bz2").read_bytes()) == b"kept"
    assert gzip.decompress((tmp_path / "a.gz").read_bytes()) == b"kept"
    assert lzma.decompress((tmp_path / "a.xz").read_bytes()) == b"kept"
    for name in ("a.zip", "b.zip"):
        assert zipfile.ZipFile(tmp_path / name).read("m") == b"kept", name
    for name in ("log.txt", "rows.txt", "steps.txt"):
        assert (tmp_path / name).read_text(encoding="utf-8") == "kept", name
    assert not list(tmp_path.glob("gone*"))
    read = wasiverse.run("python", ["-c", READ], root=tmp_path)
    assert read.stdout == b"['kept'] ['kept']\n", read


# 300 objects, each with a finalizer, that hold others made before and after them, straight, in a
# list, in a dict, or closed over by a function. An edge to a later object makes no circle: it
# goes from an odd one to an even one, and an even one holds only earlier even ones.
GRAPH = """
import json, os, random
random.seed(7)
class N:
    def __init__(self, n): self.n = n
    def __del__(self, write=os.write): write(1, b"%d " % self.n)
nodes = [N(n) for n in range(300)]
for a in nodes:
    others = nodes if a.n % 2 else nodes[: a.n]
    for b in random.sample(others[::2], min(3, len(others[::2]))):
        way = random.randrange(4)
        if way == 0: setattr(a, f"to{b.n}", b)
        elif way == 1: a.items = [getattr(a, "items", None), b]
        elif way == 2: a.names = {"b": b, "more": getattr(a, "names", None)}
        else: a.call = lambda b=b, old=getattr(a, "call", None): (b, old)
        os.write(2, b"%d %d\\n" % (a.n, b.n))
random.shuffle(nodes)
for n, a in enumerate(nodes[:100]): globals()[f"v{n}"] = a
json.some = nodes[50:150]
del nodes, a, b, others
"""


@pytest.mark.parametrize("full", [False, True])
def test_an_object_is_finalized_once_and_before_those_it_reaches(full: bool) -> None:
    """Objects that hold each other in every way are finalized each before those it holds, and each
    once. With the heap full there is no room to find the order, and each is finalized all the
    same."""
    code = GRAPH + (_filled(0, "") if full else "")
    done = wasiverse.run("python", ["-c", code], max_memory_bytes=LIMIT)
    assert done.stopped is None
    assert done.exit_code == 0, done.stderr[-500:]
    order = [int(n) for n in done.stdout.split()]
    assert sorted(order) == list(range(300))
    if not full:
        turn = {n: at for at, n in enumerate(order)}
        edges = [tuple(map(int, line.split())) for line in done.stderr.splitlines()]
        assert len(edges) > 800
        assert not [(a, b) for a, b in edges if a != b and turn[a] > turn[b]]


@pytest.mark.parametrize("caught", [False, True])
def test_a_heap_full_of_lists_loses_no_open_file(tmp_path: Path, caught: bool) -> None:
    """A program fills its memory with small lists, millions of objects the end of a run looks
    through. Its open file is written, and its own MemoryError is all it tells."""
    code = "f = open('a.txt', 'w'); f.write('hello')\nhold = []\n"
    code += "try:\n    while True: hold.append([])\n" if caught else "while True: hold.append([])\n"
    code += "except MemoryError: pass\n" if caught else ""
    done = wasiverse.run("python", ["-c", code], root=tmp_path, max_memory_bytes=LIMIT)
    assert done.exit_code == (0 if caught else 1), done.stderr[-500:]
    assert done.stderr.count(b"MemoryError") == (0 if caught else 1), done.stderr[-500:]
    assert (tmp_path / "a.txt").read_bytes() == b"hello"


# A paused generator that holds many objects, and then files of each depth. The files are made of
# parts, and the inner part is the oldest.
BUSY = """
import bz2, zipfile
rows = [[i, str(i)] for i in range(30_000)]
def odd(rows):
    for row in rows:
        if row[0] % 2: yield row
left = odd(rows)
out = open("a.txt", "w"); out.write(str(next(left)))
b = bz2.open("a.bz2", "wt"); b.write("kept")
z = zipfile.ZipFile("a.zip", "w"); z.writestr("m", "kept")
"""


@pytest.mark.parametrize("room", [256 * KIB, 1 * MIB, 4 * MIB])
def test_a_heap_with_no_room_for_the_order_loses_no_file(tmp_path: Path, room: int) -> None:
    """A program ends with too little memory left to put all its objects in order. Its files are
    put in order first, so each is whole, or the run says that one is not."""
    done = wasiverse.run(
        "python", ["-c", _filled(room, BUSY)], root=tmp_path, max_memory_bytes=LIMIT
    )
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-500:]
    assert done.stderr == b""
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "[1, '1']"
    assert bz2.decompress((tmp_path / "a.bz2").read_bytes()) == b"kept"
    assert zipfile.ZipFile(tmp_path / "a.zip").read("m") == b"kept"


# Objects that write to a file by its name, one that another object holds, and to each other's.
SHARED = """
import types
class Says:
    def __init__(self, name): self.name = name; self.log = None
    def __del__(self): log.write(self.name)
a = Says("a"); b = Says("b"); log = open("log.txt", "w"); a.log = log
class Writes:
    def __init__(self, to): self.mine = open(f"{to}.txt", "w"); self.to = to
    def __del__(self): peers[1 - self.to].mine.write(f"to {1 - self.to}")
peers = [Writes(0), Writes(1)]
class Part(types.ModuleType):
    def __del__(self): self.out.write("kept")
part = Part("part"); part.out = open("part.txt", "w")
"""


@pytest.mark.parametrize("way", [_in_a_run, _in_a_session, _from_a_snapshot])
def test_a_file_is_open_until_every_other_object_is_finalized(tmp_path: Path, way: Any) -> None:
    """An object can write to a file that only another object holds. Files are finalized after all
    objects they do not reach, so each finds its file open. A module with a finalizer of its own is
    an object like the others."""
    way(SHARED, tmp_path)
    assert sorted((tmp_path / "log.txt").read_text(encoding="utf-8")) == ["a", "b"]
    for name, text in {"0": "to 0", "1": "to 1", "part": "kept"}.items():
        assert (tmp_path / f"{name}.txt").read_text(encoding="utf-8") == text
