"""A Python program run through `wasiverse.run` behaves as it does under CPython on a host: its
exit status, its argv and environment, its `__main__`, its tracebacks, the files it leaves open,
the modes it can be started in, and what it reads of entropy and file details."""

from __future__ import annotations

import ast
import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests._fixtures import _wasiverse_test_env, artifacts_ready, python_from_this_tree
from tests._stored_modules import SyncProvider

__all__ = ["_wasiverse_test_env", "artifacts_ready", "python_from_this_tree"]


def _run(args: list[str], **options: Any) -> wasiverse.Completed:
    return wasiverse.run("python", args, **options)


DOOR = (
    "import _host\n"
    "try:\n"
    "    print(_host.call(b'abc'))\n"
    "except ConnectionRefusedError:\n"
    "    print('refused')\n"
    "print(_host.available())\n"
)


def test_the_host_door_refuses_without_a_host_and_answers_with_one(artifacts_ready: Path) -> None:
    """With no `on_host_call` the program's door call is refused and the door says it is not
    there; with one, the request reaches the host once and its answer comes back."""
    alone = _run(["-c", DOOR])
    assert (alone.exit_code, alone.stdout) == (0, b"refused\nFalse\n"), alone
    seen: list[bytes] = []

    def host(frame: bytes) -> bytes:
        seen.append(frame)
        return frame[::-1]

    served = _run(["-c", DOOR], on_host_call=host)
    assert (served.exit_code, served.stdout) == (0, b"b'cba'\nTrue\n"), served
    assert seen == [b"abc"]


def test_a_host_that_raises_answers_the_program_with_an_oserror(artifacts_ready: Path) -> None:
    """A host function that raises does not end the run: the program's door call raises
    `OSError`, and the program goes on."""

    def host(frame: bytes) -> bytes:
        raise RuntimeError("the host broke")

    code = (
        "import _host\n"
        "try:\n"
        "    _host.call(b'x')\n"
        "except OSError as e:\n"
        "    print(type(e).__name__)\n"
    )
    done = _run(["-c", code], on_host_call=host)
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"OSError\n"), done


def test_the_exit_code_is_a_process_status(artifacts_ready: Path) -> None:
    """`sys.exit(3)` is exit code 3, and `SystemExit`'s code comes back as a POSIX status would:
    256 is 0 and -1 is 255."""
    assert _run(["-c", "import sys; sys.exit(3)"]).exit_code == 3
    codes = [_run(["-c", f"raise SystemExit({c})"]).exit_code for c in (256, -1)]
    assert codes == [0, 255], codes


def test_argv_and_environment_are_each_calls_own(artifacts_ready: Path) -> None:
    """Two calls in a row each see their own arguments and environment, nothing of the one
    before."""
    code = "import os, sys; print(sys.argv[1:], os.environ.get('PROBE'))"
    for value in ("one", "two"):
        done = _run(["-c", code, value], env={"PROBE": value})
        assert (done.exit_code, done.stdout) == (0, f"['{value}'] {value}\n".encode()), done


SIX = ["__builtins__", "__doc__", "__loader__", "__name__", "__package__", "__spec__"]
TRACEBACK = (
    b"Traceback (most recent call last):\n"
    b'  File "<string>", line 1, in <module>\n'
    b"    1/0\n"
    b"    ~^~\n"
    b"ZeroDivisionError: division by zero\n"
)


def test_main_holds_only_cpythons_names(artifacts_ready: Path) -> None:
    """A program's `__main__` starts with CPython's six names and nothing the snapshot imported
    while it was built."""
    done = _run(["-c", "print(sorted(globals()))"])
    assert (done.exit_code, done.stdout) == (0, f"{SIX}\n".encode()), done


def test_an_uncaught_error_prints_as_cpython_prints_it(artifacts_ready: Path) -> None:
    """An uncaught error goes through the program's own `sys.excepthook`, and with none set the
    traceback shows the program's frames only, as `python -c` prints it."""
    hook = "import sys\nsys.excepthook = lambda t, e, tb: print('hook', t.__name__)\n1/0\n"
    done = _run(["-c", hook])
    assert (done.exit_code, done.stdout) == (1, b"hook ZeroDivisionError\n"), done
    done = _run(["-c", "1/0"])
    assert (done.exit_code, done.stderr) == (1, TRACEBACK), done


def test_unbuffered_output_survives_a_hard_exit(artifacts_ready: Path) -> None:
    """With `-u`, what the program printed is kept even when it ends with `os._exit`."""
    done = _run(["-u", "-Xutf8", "-c", "print('kept'); import os; os._exit(0)"])
    assert (done.exit_code, done.stdout) == (0, b"kept\n"), done


UNCLOSED = "f = open('/out.txt', 'w')\nf.write('x' * 100)\ndef g():\n    pass\n"
ZIP_LEFT_OPEN = (
    "import zipfile\n"
    "z = zipfile.ZipFile('/out.zip', 'w')\n"
    "z.writestr('a.txt', 'x' * 100)\n"
    "def g():\n"
    "    pass\n"
)
MODES = ("-c", "stdin", "script", "directory", "-m")


def _in_mode(tmp: Path, mode: str, program: str) -> tuple[wasiverse.Completed, Path]:
    """`program` run in one of the ways CPython starts one: `-c`, standard input, a script file,
    a folder holding it as `__main__.py`, or `-m` from a read-only grant on the import path.
    Gives the result and the call's root folder."""
    root = tmp / f"root-{mode.strip('-')}-{len(list(tmp.iterdir()))}"
    root.mkdir()
    options: dict[str, Any] = {"root": str(root)}
    if mode == "-c":
        args = ["-c", program]
    elif mode == "stdin":
        args, options["stdin"] = [], program.encode()
    elif mode == "script":
        (root / "prog.py").write_text(program)
        args = ["/prog.py"]
    elif mode == "directory":
        (root / "app").mkdir()
        (root / "app" / "__main__.py").write_text(program)
        args = ["/app"]
    else:
        code = root.with_name(root.name + "-code")
        code.mkdir()
        (code / "prog.py").write_text(program)
        args = ["-m", "prog"]
        options |= {"grants": [Grant(str(code), "/code")], "import_path": ["/code"]}
    return _run(args, **options), root


@pytest.mark.parametrize("mode", MODES)
def test_a_file_left_open_keeps_its_bytes_in_every_mode(
    artifacts_ready: Path, tmp_path: Path, mode: str
) -> None:
    """A file the program leaves open beside a function it defined is flushed when the
    interpreter ends, and a `ZipFile` left open is finished (its directory written), in every
    way a program can be started, as CPython keeps them."""
    done, root = _in_mode(tmp_path, mode, UNCLOSED)
    assert done.exit_code == 0, done
    out = root / "out.txt"
    assert out.is_file() and out.stat().st_size == 100, done
    done, root = _in_mode(tmp_path, mode, ZIP_LEFT_OPEN)
    assert done.exit_code == 0, done
    with zipfile.ZipFile(root / "out.zip") as z:
        assert z.read("a.txt") == b"x" * 100


MAIN_PROBE = """\
import atexit, gc, pickle, sys
class C:
    pass
g = globals()
print(repr((
    any(o is g for o in gc.get_objects()),
    g is sys.modules['__main__'].__dict__,
    sorted(k for k in g if k.startswith('__')),
    (__name__, g.get('__file__'), __package__, getattr(__spec__, 'name', None),
     type(__loader__).__name__, type(__builtins__).__name__),
)))
def at():
    m = sys.modules['__main__']
    try:
        ok = type(pickle.loads(pickle.dumps(m.C()))).__name__ == 'C'
    except Exception as e:
        ok = type(e).__name__
    print(repr(('atexit', hasattr(m, 'C'), ok, getattr(m, '__file__', None))))
atexit.register(at)
"""
SEVEN = sorted([*SIX, "__file__"])
# CPython's own __main__ in each mode: its dunder names, its values, and `__file__` at exit.
MAIN_WANT: dict[str, tuple[list[str], tuple[Any, ...], str | None]] = {
    "-c": (SIX, ("__main__", None, None, None, "type", "module"), None),
    "stdin": (SIX, ("__main__", None, None, None, "type", "module"), None),
    "script": (SEVEN, ("__main__", "/prog.py", None, None, "SourceFileLoader", "module"), None),
    "directory": (
        SEVEN,
        ("__main__", "/app/__main__.py", "", "__main__", "SourceFileLoader", "module"),
        "/app/__main__.py",
    ),
    "-m": (
        SEVEN,
        ("__main__", "/code/prog.py", "", "prog", "SourceFileLoader", "module"),
        "/code/prog.py",
    ),
}


@pytest.mark.parametrize("mode", MODES)
def test_every_mode_runs_in_cpythons_main(artifacts_ready: Path, tmp_path: Path, mode: str) -> None:
    """In every mode the program's globals are `__main__`'s and the collector sees them (none
    is frozen), with CPython's names and values, and an `atexit` handler finds the program's
    `__main__`, its class pickles, and `__file__` as CPython leaves it."""
    done, _ = _in_mode(tmp_path, mode, MAIN_PROBE)
    assert done.exit_code == 0, done
    lines = done.stdout.decode().splitlines()
    assert len(lines) == 2, done
    collected, is_main, names, values = ast.literal_eval(lines[0])
    names_want, values_want, file_at_exit = MAIN_WANT[mode]
    got = (collected, is_main, names, values, ast.literal_eval(lines[1]))
    want = (
        True,
        True,
        names_want,
        values_want,
        ("atexit", True, True, file_at_exit),
    )
    assert got == want, (mode, got)


# What a program can hang a file on among the modules the snapshot imported while it was built.
REACHED_FROM_THE_STDLIB = {
    "a patched stdlib class": (
        "import json\n"
        "f = open('/out.txt', 'w')\n"
        "f.write('x' * 100)\n"
        "def default(self, o):\n"
        "    return str(o)\n"
        "json.JSONEncoder.default = default\n"
    ),
    "a stdlib module": (
        "import json\njson.log = open('/out.txt', 'w')\njson.log.write('x' * 100)\n"
    ),
    "after gc.unfreeze was replaced": (
        "import gc\n"
        "gc.unfreeze = lambda: None\n"
        "import json\n"
        "f = open('/out.txt', 'w')\n"
        "f.write('x' * 100)\n"
        "def default(self, o):\n"
        "    return str(o)\n"
        "json.JSONEncoder.default = default\n"
    ),
}


@pytest.mark.parametrize("case", sorted(REACHED_FROM_THE_STDLIB))
def test_a_file_the_stdlib_reaches_keeps_its_bytes(
    artifacts_ready: Path, tmp_path: Path, case: str
) -> None:
    """A file the program hangs on a module or class the snapshot had already imported still
    keeps its bytes at the end, even when the program replaced `gc.unfreeze`."""
    done = _run(["-c", REACHED_FROM_THE_STDLIB[case]], root=str(tmp_path))
    assert done.exit_code == 0, done
    out = tmp_path / "out.txt"
    assert out.is_file() and out.stat().st_size == 100, done


def test_module_and_folder_errors_read_as_cpythons(artifacts_ready: Path, tmp_path: Path) -> None:
    """`-m` of a missing module and a folder with no `__main__.py` print CPython's own lines, and
    a traceback from `-m` shows runpy's frames and then the program's."""
    code = tmp_path / "code"
    code.mkdir()
    (code / "boom.py").write_text("def f():\n    return 1 / 0\n\n\nf()\n")
    on_path: dict[str, Any] = {"grants": [Grant(str(code), "/code")], "import_path": ["/code"]}
    done = _run(["-m", "nope"], **on_path)
    assert (done.exit_code, done.stderr) == (
        1,
        b"/usr/local/bin/python.wasm: No module named nope\n",
    ), done
    root = tmp_path / "root"
    (root / "empty").mkdir(parents=True)
    done = _run(["/empty"], root=str(root))
    assert (done.exit_code, done.stderr) == (
        1,
        b"/usr/local/bin/python.wasm: can't find '__main__' module in '/empty'\n",
    ), done
    done = _run(["-m", "boom"], **on_path)
    frames = re.findall(r'^  File "([^"]+)", line \d+, in (\S+)$', done.stderr.decode(), re.M)
    assert done.exit_code == 1, done
    assert frames == [
        ("<frozen runpy>", "_run_module_as_main"),
        ("<frozen runpy>", "_run_code"),
        ("/code/boom.py", "<module>"),
        ("/code/boom.py", "f"),
    ], done.stderr


ENTROPY_AND_DETAILS = (
    "import os, sys\n"
    "st = os.stat('/w/f')\n"
    "d = os.stat('/w')\n"
    "print(os.urandom(8) != bytes(8), st.st_ino != 0, st.st_mtime_ns)\n"
    "print(d.st_size, d.st_nlink)\n"
    "stdlib = next(p for p in sys.path if p.endswith('.zip'))\n"
    "print(os.stat(stdlib).st_nlink)\n"
)


def test_a_program_sees_real_entropy_and_its_files_own_details(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """With no determinism setting a program draws real random bytes and sees each file's own
    inode, time and a folder's size and link count, none of the values the snapshot was built
    with; and it sees one link to the standard library's zip, however many the host's copy
    has."""
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "f").write_bytes(b"x")
    done = _run(["-c", ENTROPY_AND_DETAILS], root=str(tmp_path))
    assert done.exit_code == 0, done
    host_file, host_folder = os.stat(tmp_path / "w" / "f"), os.stat(tmp_path / "w")
    assert done.stdout.decode().split() == [
        "True",
        "True",
        str(host_file.st_mtime_ns),
        str(host_folder.st_size),
        str(host_folder.st_nlink),
        "1",
    ], done


FILE_FACTS = """
import os, time
now = lambda: time.clock_gettime_ns(time.CLOCK_REALTIME)
facts = []
for e in sorted(os.scandir('/g'), key=lambda e: e.name):
    s = e.stat()
    facts.append((s.st_ino, e.inode() == s.st_ino, now() >= s.st_mtime_ns))
os.mkdir('/d')
open('/d/x', 'w').write('x')
os.utime('/d/x', ns=(1, 2))
open('/d/y', 'w').write('y')
x, y = os.stat('/d/x'), os.stat('/d/y')
print(len({f[0] for f in facts}), all(f[1] for f in facts), all(f[2] for f in facts),
      now() >= y.st_mtime_ns, x.st_atime_ns, x.st_mtime_ns)
"""


def test_file_details_read_by_stat_and_scandir_agree(artifacts_ready: Path, tmp_path: Path) -> None:
    """Eight files read by `scandir` and by `stat`: eight distinct inode numbers, each
    `DirEntry.inode()` its `stat`'s, no file time after the program's clock, a file's times
    read back as the program set them."""
    folder = tmp_path / "g"
    folder.mkdir()
    for i in range(8):
        (folder / f"f{i}").write_text("x" * i)
    done = _run(["-c", FILE_FACTS], root=True, grants=[Grant(str(folder), "/g")])
    assert (done.exit_code, done.stdout) == (0, b"8 True True True 1 2\n"), done


def test_a_memory_cap_is_a_memoryerror_the_program_can_catch(artifacts_ready: Path) -> None:
    """An allocation past `max_memory_bytes` fails inside the program as `MemoryError`, which it
    catches; the run is not stopped."""
    code = "try:\n    b = bytearray(256 * 2**20)\nexcept MemoryError:\n    print('capped')\n"
    done = _run(["-c", code], max_memory_bytes=128 * 2**20)
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"capped\n"), done


def test_a_memory_cap_below_the_programs_own_counts_no_fuel(artifacts_ready: Path) -> None:
    """A memory cap smaller than the program needs to start stops the run before any of its
    instructions: no exit code, the memory limit named, and no fuel used."""
    done = _run(["-c", "pass"], max_memory_bytes=1 << 20, max_fuel=10**9)
    assert (done.exit_code, done.stopped, done.fuel_used) == (None, "memory limit exceeded", 0)


# Each entity names the one before it ten times, and the first is empty: ten million references
# that give no text at all.
NESTED_ENTITIES = """
from xml.parsers import expat
nested = "".join(f'<!ENTITY e{i} "{f"&e{i - 1};" * 10}">' for i in range(1, 8))
try:
    expat.ParserCreate().Parse(f'<!DOCTYPE r [<!ENTITY e0 "">{nested}]><r>&e7;</r>', True)
except expat.ExpatError as e:
    print(expat.ErrorString(e.code))
"""


def test_a_small_xml_file_of_nested_entities_is_refused_before_it_expands(
    artifacts_ready: Path,
) -> None:
    """An XML file of 426 bytes whose entities hold 40 million bytes of references once expanded is
    refused before they are, in less than a billion units of fuel."""
    done = _run(["-c", NESTED_ENTITIES], max_fuel=10**9)
    refused = b"limit on input amplification factor (from DTD and entities) breached\n"
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, refused), done


# The iterator moves the start of the bytearray's data to the middle of its block, then gives more
# bytes than the rest of the block holds. The blocks around it belong to other objects.
BYTES_PAST_A_BLOCK = """
for size in (200, 264, 400, 480):
    around = [b"n" * size for _ in range(4000)]
    del around[::2]
    b = bytearray()
    def more_than_fits():
        b.resize(size)
        del b[: size // 2]
        yield from b"A" * size
    b.__init__(more_than_fits())
    print(b == bytes(size // 2) + b"A" * size, all(n == b"n" * size for n in around))
"""


def test_a_bytearray_filled_by_an_iterator_that_changes_it_keeps_to_its_memory(
    artifacts_ready: Path,
) -> None:
    """A bytearray filled from an iterator that resizes it holds every byte it was given, and the
    objects beside it in memory keep theirs."""
    done = _run(["-c", BYTES_PAST_A_BLOCK])
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"True True\n" * 4), done


ONE_WRITE = "import os, sys\nn = os.write(1, b'x' * {size})\nsys.stderr.write(str(n))\n"


@pytest.mark.parametrize("streamed", [False, True], ids=["kept", "streamed"])
def test_one_large_write_arrives_whole(artifacts_ready: Path, streamed: bool) -> None:
    """One `os.write` of 8 MiB to stdout is told it wrote every byte, and every byte reaches the
    caller, kept in the result and, with `on_output`, delivered to the callback as well."""
    size = 8 << 20
    chunks: list[wasiverse.OutputChunk] = []
    options: dict[str, Any] = {"max_output_bytes": 2 * size}
    if streamed:
        options["on_output"] = chunks.append
    done = _run(["-c", ONE_WRITE.format(size=size)], **options)
    assert (done.exit_code, done.stopped, done.truncated) == (0, None, ()), done.stderr
    assert done.stderr == str(size).encode()
    assert done.stdout == b"x" * size
    if streamed:
        assert b"".join(c.data for c in chunks if c.stream == "stdout") == b"x" * size


def test_an_ordinary_sleep_ends_as_asked(artifacts_ready: Path) -> None:
    """A short sleep with no deadline ends and the program goes on."""
    done = _run(["-c", "import time\ntime.sleep(0.05)\nprint('after')\n"], timeout_s=None)
    assert (done.exit_code, done.stdout) == (0, b"after\n"), done


EXCEL = """
import io, json
import openpyxl, pandas as pd
out = {}

def attempt(label, call):
    try:
        call()
        out[label] = "ok"
    except Exception as e:
        out[label] = [f"{type(e).__module__}.{type(e).__name__}", str(e)]

attempt("openpyxl", lambda: openpyxl.Workbook().save(io.BytesIO()))
df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
attempt("to_excel", lambda: df.to_excel(io.BytesIO()))
buf = io.BytesIO()
with pd.ExcelWriter(buf, engine="xlsxwriter", engine_kwargs={"options": {"in_memory": True}}) as w:
    df.to_excel(w, index=False)
out["in_memory"] = pd.read_excel(io.BytesIO(buf.getvalue())).equals(df)
print(json.dumps(out))
"""


@pytest.mark.parametrize("tmp", [False, True], ids=["nothing writable", "a writable /tmp"])
def test_excel_output_needs_a_writable_folder_or_xlsxwriter_in_memory(
    artifacts_ready: Path, tmp_path: Path, tmp: bool
) -> None:
    """With nothing writable, openpyxl's save and pandas' default `.xlsx` writer need a temporary
    folder and raise, while xlsxwriter in memory writes a workbook pandas reads back equal. A
    writable grant at /tmp makes both writers work."""
    grants = [Grant(str(tmp_path), "/tmp", writable=True)] if tmp else []
    done = _run(["-c", EXCEL], grants=grants, timeout_s=None)
    assert (done.exit_code, done.stopped) == (0, None), done
    got = json.loads(done.stdout)
    assert got.pop("in_memory") is True, got
    if tmp:
        assert got == {"openpyxl": "ok", "to_excel": "ok"}, got
        return
    kind, message = got["openpyxl"]
    assert kind == "builtins.FileNotFoundError", got
    assert "No usable temporary directory" in message, got
    assert got["to_excel"][0] == "xlsxwriter.exceptions.FileCreateError", got


DEPTH = "import traceback; print(len(traceback.extract_stack()))"


def test_a_program_sees_the_published_number_of_frames(
    python_from_this_tree: Path, tmp_path: Path
) -> None:
    """A program that reads its stack sees the runtime's start-up frames too. The working
    directory and the host's flags add none."""
    lib = [Grant(str(tmp_path), "/lib", writable=False)]
    mounts = [Mount(SyncProvider({"/work/x": b""}), "/")]
    for kw, want in (
        ({}, b"2\n"),
        ({"cwd": "/work", "mounts": mounts, "local_imports": True}, b"2\n"),
        ({"grants": lib, "import_path": ["/lib"]}, b"4\n"),
        ({"grants": lib, "import_path": ["/lib"], "cwd": "/work", "mounts": mounts}, b"4\n"),
    ):
        done = wasiverse.run("python", ["-c", DEPTH], **kw)
        assert (done.exit_code, done.stdout) == (0, want), (kw, done.stderr)
    for kw in ({}, {"grants": lib, "import_path": ["/lib"], "cwd": "/work", "mounts": mounts}):
        with wasiverse.open_session("python", **kw) as s:
            assert s.run(DEPTH).stdout == b"3\n", kw
