"""The end of a run: every finalizer, atexit handler, flush and warning runs, in CPython's order.

A program can leave work for its own end: files open and unflushed, finalizers that write,
atexit handlers, generators suspended in a try, a database mid-transaction. A run ends Python as
CPython ends it, so each of those happens as it would natively, and the run never traps at its
end, even with the memory limit filled to its last bytes.
"""

from __future__ import annotations

import gzip
import sqlite3
import zipfile
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Grant

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

KIB = 1024
MIB = 1024 * KIB
LIMIT = 64 * MIB  # the memory limit of the checks that fill the heap


def _filled(room: int, code: str) -> str:
    """`code`, then the heap filled to its last bytes under the memory limit, `room` bytes of it
    given back as one block. The filler is a global, so teardown frees it."""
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
    "unclosed file": ("c", "f = open('a.txt', 'w'); f.write('x' * 100)", "", 0, "", "a.txt:100"),
    "unclosed file and a def": ("c", FILE, "", 0, "", "a.txt:100"),
    "ZipFile left open and a def": (
        "c",
        "import zipfile\nz = zipfile.ZipFile('a.zip', 'w'); z.writestr('m', 'x' * 10)\n"
        "def g(): pass",
        "",
        0,
        "",
        "a.zip:ok",
    ),
    "a script: unclosed file and a def": ("script", FILE, "", 0, "", "a.txt:100"),
    "-m: unclosed file and a def": ("m", FILE, "", 0, "", "a.txt:100"),
    "gzip left open and a def": (
        "c",
        "import gzip\ng = gzip.open('a.gz', 'wb'); g.write(b'x' * 1000)\ndef h(): pass",
        "",
        0,
        "Exception ignored,Error",
        "a.gz:BAD",
    ),
    "atexit order": (
        "c",
        "import atexit\nfor c in 'abc': atexit.register(print, c)",
        "c/b/a",
        0,
        "",
        "",
    ),  # fmt: skip
    "an atexit handler raises": (
        "c",
        "import atexit\natexit.register(print, 'after')\natexit.register(lambda: 1/0)",
        "after",
        0,
        "Exception ignored,ZeroDivisionError,Error",
        "",
    ),
    "__del__ in __main__, in order": ("c", D + "a = D(1); b = D(2)", "del 1/del 2", 0, "", ""),
    "__del__ of cyclic garbage": (
        "c",
        D + "x = D('cycle'); x.me = x; del x",
        "del cycle",
        0,
        "",
        "",
    ),  # fmt: skip
    "a weakref callback": (
        "c",
        "import weakref\nclass C: pass\nc = C()\nr = weakref.ref(c, lambda r: print('cb'))",
        "",
        0,
        "",
        "",
    ),
    "weakref.finalize": (
        "c",
        "import weakref\nclass C: pass\nc = C()\nweakref.finalize(c, print, 'fin')",
        "fin",
        0,
        "",
        "",
    ),
    "a suspended generator's finally": (
        "c",
        "def gen():\n    try:\n        yield 1\n    finally:\n        print('gen closed')\n"
        "g = gen(); next(g)",
        "gen closed",
        0,
        "",
        "",
    ),
    "__del__ hung on a pre-imported module": (
        "c",
        D + "import json\njson.hung = D('json-hung')",
        "del json-hung",
        0,
        "",
        "",
    ),
    "a file hung on a pre-imported module": (
        "c",
        "import json\njson.log = open('a.txt', 'w'); json.log.write('x' * 100)",
        "",
        0,
        "",
        "a.txt:100",
    ),
    "a ZipFile hung on a pre-imported module": (
        "c",
        "import json, zipfile\njson.z = zipfile.ZipFile('a.zip', 'w')\n"
        "json.z.writestr('m', 'x' * 10)",
        "",
        0,
        "",
        "a.zip:ok",
    ),
    "a pre-imported class patched": (
        "c",
        "import json\nf = open('a.txt', 'w'); f.write('x' * 100)\n"
        "def default(self, o): return str(o)\njson.JSONEncoder.default = default",
        "",
        0,
        "",
        "a.txt:100",
    ),
    "__del__ hung on a module imported later": (
        "c",
        D + "import fractions\nfractions.hung = D('fractions-hung')",
        "del fractions-hung",
        0,
        "",
        "",
    ),  # fmt: skip
    "a weakref callback on a pre-imported class": (
        "c",
        "import weakref, json\nclass K(json.JSONEncoder): pass\n"
        "r = weakref.ref(K, lambda r: print('cb class'))\njson.keep = r",
        "",
        0,
        "",
        "",
    ),
    "streams without a newline": (
        "c",
        "import sys\nsys.stdout.write('out no newline'); sys.stderr.write('err no newline')",
        "out no newline",
        0,
        "err no newline",
        "",
    ),
    "stdout replaced by a file": (
        "c",
        "import sys\nsys.stdout = open('out.txt', 'w')\nprint('hi')",
        "",
        0,
        "",
        "out.txt:3",
    ),
    "sys.exit(3)": ("c", "import sys\nsys.exit(3)", "", 3, "", ""),
    "SystemExit('bye')": ("c", "raise SystemExit('bye')", "", 1, "bye", ""),
    "an uncaught exception": ("c", "1/0", "", 1, "ZeroDivisionError,Error", ""),
    "a stdout whose flush fails": (
        "c",
        "import sys\nclass W:\n    def write(s, x): return len(x)\n"
        "    def flush(s): raise OSError('no')\nsys.stdout = W()",
        "",
        120,
        "Exception ignored,OSError,Error",
        "",
    ),
    "a logging MemoryHandler": (
        "c",
        "import logging, logging.handlers\n"
        "h = logging.handlers.MemoryHandler(100, target=logging.FileHandler('log.txt'))\n"
        "logging.getLogger().addHandler(h)\nlogging.warning('w')",
        "",
        0,
        "",
        "log.txt:2",
    ),
    "a NamedTemporaryFile left open": (
        "c",
        "import tempfile\nt = tempfile.NamedTemporaryFile(dir='.', prefix='tmp')",
        "",
        0,
        "",
        "",
    ),  # fmt: skip
    "a TemporaryDirectory left": (
        "c",
        "import tempfile\nd = tempfile.TemporaryDirectory(dir='.', prefix='tmpd')",
        "",
        0,
        "",
        "",
    ),  # fmt: skip
    "an uncommitted sqlite3 insert": (
        "c",
        "import sqlite3\nc = sqlite3.connect('t.db')\nc.execute('create table t(x)'); c.commit()\n"
        "c.execute('insert into t values (1)')",
        "",
        0,
        "",
        "t.db:rows=0",
    ),
    "an audit hook holds a file": (
        "c",
        "import sys\ndef make():\n    f = open('a.txt', 'w'); f.write('x' * 100)\n"
        "    return lambda *a: f\nsys.addaudithook(make())",
        "",
        0,
        "",
        "a.txt:100",
    ),
    "__del__ sees sys.modules": (
        "c",
        "import sys\nclass E:\n"
        "    def __del__(s): print('json is', type(sys.modules.get('json')).__name__)\ne = E()",
        "json is NoneType",
        0,
        "",
        "",
    ),
    "__del__ imports": ("c", IMPORTS + "e = E()", "import failed ImportError", 0, "", ""),
    "__del__ of a cycle that imports": (
        "c",
        IMPORTS + "e = E(); e.me = e; del e",
        "import ok",
        0,
        "",
        "",
    ),
    "atexit, then __del__": (
        "c",
        D + "import atexit\natexit.register(print, 'atexit')\nd = D('main')",
        "atexit/del main",
        0,
        "",
        "",
    ),  # fmt: skip
    "__del__ sees a global module": (
        "c",
        "import os\nclass E:\n    def __del__(s): print('sep', repr(os.sep))\ne = E()",
        "sep '/'",
        0,
        "",
        "",
    ),  # fmt: skip
    "an audit hook sees teardown": (
        "c",
        "import sys\n"
        "sys.addaudithook(lambda e, a: print(e) if e.startswith('cpython._PySys') else None)",
        "",
        0,
        "",
        "",
    ),
    "gc.callbacks": (
        "c",
        "import gc\n"
        "gc.callbacks.append(lambda phase, info: print('gc', phase) if phase == 'stop' else None)",
        "gc stop",
        0,
        "",
        "",
    ),
    "a profiler set": (
        "c",
        "import sys\nn = []\nsys.setprofile(lambda f, e, a: n.append(e))\n"
        "atexit = __import__('atexit')\natexit.register(lambda: print('calls so far', len(n) > 0))",
        "calls so far True",
        0,
        "",
        "",
    ),
    "__stdout__ written, stdout replaced": (
        "c",
        "import sys\nsys.__stdout__.write('dunder no newline')\nsys.stdout = sys.stderr",
        "dunder no newline",
        0,
        "",
        "",
    ),
    "__del__ on an untracked instance": (
        "c",
        "import gc\nclass E:\n    __slots__ = ()\n    def __del__(s): print('del slots')\ne = E()\n"
        "import sys; print('tracked', gc.is_tracked(e), file=sys.stderr)",
        "del slots",
        0,
        "",
        "",
    ),
    "a profiler watches teardown": (
        "c",
        "import sys\nsys.setprofile(lambda f, e, a: sys.__stderr__.write('P') "
        "if e == 'call' and f.f_code.co_name == '__del__' else None)\n"
        "class E:\n    def __del__(s): pass\ne = E()",
        "",
        0,
        "",
        "",
    ),
    "a StringIO and a closed file left": (
        "c",
        "import io\ns = io.StringIO('x')\nf = open('a.txt', 'w'); f.write('y'); f.close()\n"
        "print('ok')",
        "ok",
        0,
        "",
        "a.txt:1",
    ),
    "a sys.monitoring tool": (
        "c",
        "import sys\nm = sys.monitoring\nm.use_tool_id(3, 'probe')\n"
        "m.register_callback(3, m.events.PY_START, lambda code, off: print('start', code.co_name)"
        " if code.co_name == '_remove' else None)\nm.set_events(3, m.events.PY_START)",
        "",
        0,
        "",
        "",
    ),
    "scandir left open, warnings on": (
        "c",
        SCANDIR + "it = os.scandir('.')\nnext(it, None)\nprint('ok')",
        "ok",
        0,
        "ResourceWarning",
        "x.txt:0 y.txt:0",
    ),  # fmt: skip
    "scandir hung on a pre-imported module": (
        "c",
        SCANDIR + "json.it = os.scandir('.')\nnext(json.it, None)\nprint('ok')",
        "ok",
        0,
        "ResourceWarning",
        "x.txt:0 y.txt:0",
    ),  # fmt: skip
    "tracemalloc tracing at the end": (
        "c",
        "import tracemalloc\ntracemalloc.start()\n" + FILE + "print('tracing', "
        "tracemalloc.is_tracing())",
        "tracing True",
        0,
        "",
        "a.txt:100",
    ),
    "tracemalloc stopped by an atexit handler": (
        "c",
        "import atexit, tracemalloc\ntracemalloc.start()\natexit.register(tracemalloc.stop)\n"
        + FILE
        + "print('tracing', tracemalloc.is_tracing())",
        "tracing True",
        0,
        "",
        "a.txt:100",
    ),
    "tracemalloc started in teardown": (
        "c",
        "import tracemalloc\nclass E:\n    def __del__(s, t=tracemalloc):\n        t.start()\n"
        "        x = [bytes(100) for _ in range(1000)]\n"
        "        print('traced', t.get_traced_memory()[0] > 0)\ne = E()\n" + FILE,
        "traced True",
        0,
        "",
        "a.txt:100",
    ),
}
STDERR_KINDS = (
    "Exception ignored",
    "ZeroDivisionError",
    "bye",
    "OSError",
    "err no newline",
    "ResourceWarning",
    "Error",
)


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
        if n in ("prog.py", "__pycache__", "usr", "tmp"):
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
    """Every finalizer, atexit handler, flush and warning of a program's end runs, in CPython's
    order, whether the program is given with -c, as a script, or as a module with -m: its stdout,
    exit code, the kinds of thing stderr says, and the files it leaves are native CPython's."""
    how, code, stdout, rc, kinds, files = PROBES[probe]
    root = tmp_path / "root"
    root.mkdir()
    options: dict = {"root": root}
    if how == "c":
        args = ["-c", code]
    elif how == "script":
        (root / "prog.py").write_text(code)
        args = ["/prog.py"]
    else:
        modules = tmp_path / "code"
        modules.mkdir()
        (modules / "prog.py").write_text(code)
        args = ["-m", "prog"]
        options |= {"grants": [Grant(modules, "/code")], "import_path": ["/code"]}
    done = wasiverse.run("python", args, **options)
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
    session ends Python as the same code's native end does: three files kept, written whole, and
    the finalizer's open gone with the builtins it ran after."""
    session = wasiverse.open_session("python", root=tmp_path)
    for code in SESSION:
        assert session.run(code).exit_code == 0
    assert session.close() is None
    assert session.ended_reason == "closed"
    left = {p.name: p.stat().st_size for p in tmp_path.iterdir() if p.suffix == ".txt"}
    assert left == {"a.txt": 100, "b.txt": 6, "e.txt": 50}, left
