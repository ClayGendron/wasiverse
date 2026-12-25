"""What every run of the `python` program starts from: the memory the build saved, in which it ran a
few small programs of its own. A run finds no trace of those, and writes few of the pages it
shares with every other run."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import run_child
from tests._python_program_cases import python, python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


TRACES = """
import builtins, json, linecache, os, re, sys
print(json.dumps({
    "main": sorted(vars(sys.modules["__main__"])),
    "last echoed": hasattr(builtins, "_"),
    "last error": [n for n in ("last_exc", "last_value", "last_traceback") if hasattr(sys, n)],
    "searches": len(re._cache),
    "source lines": sorted(linecache.cache),
    "source texts": sorted({code[0] for code in linecache._interactive_cache}),
    "environment": sorted(os.environ),
    "arguments": sys.argv,
    "tools": ["host.tools" in sys.modules, hasattr(sys.modules["host"], "tools"),
              sys.modules["host._calls"]._next_id, type(sys.modules["_host"].call).__name__],
}))
"""


def test_a_run_finds_no_trace_of_the_programs_the_build_ran(artifacts_ready: Path) -> None:
    assert python_json(TRACES) == {
        "main": [
            *("__builtins__", "__doc__", "__loader__", "__name__", "__package__", "__spec__"),
            *("builtins", "json", "linecache", "os", "re", "sys"),
        ],
        "last echoed": False,
        "last error": [],
        "searches": 0,
        "source lines": [],
        "source texts": ["<string>"],
        "environment": ["HOME", "PYTHONTZPATH", "TMPDIR"],
        "arguments": ["-c"],
        "tools": [False, False, [0], "builtin_function_or_method"],
    }


# The library's archive cannot be read once `zipimport` has lost its reader.
TOOLS_WITH_NO_ARCHIVE = """
import zipimport

def refuse(*args):
    raise RuntimeError("the archive was read")

zipimport._get_data = refuse
from host import tools
print(tools.add(a=1, b=2), tools.__file__)
try:
    import colorsys
except RuntimeError as e:
    print(e)
"""


def test_a_run_reaches_its_callers_tools_with_nothing_read_from_the_library(
    artifacts_ready: Path,
) -> None:
    """Most runs of an application call its tools, so the start holds the module they import."""
    done = python(TOOLS_WITH_NO_ARCHIVE, tools=[add])
    file = "/usr/local/lib/python315.zip/host/tools.pyc"
    assert done.stdout.decode() == f"3 {file}\nthe archive was read\n", done.stderr[-1500:]


LET_GO = """
import logging, weakref

class Handler(logging.Handler):
    pass

handler = Handler()
gone = weakref.ref(handler)
root = logging.getLogger()
root.addHandler(handler)
root.removeHandler(handler)
del handler
print(gone() is None)
"""


# A cache of `typing` that holds a few entries at the start. Once full, it uses the oldest again.
CACHED = """
import gc, typing, weakref

T = typing.TypeVar("T")

class Box(typing.Generic[T]):
    pass

classes = []
for n in range(300):
    made = type(f"C{n}", (), {})
    Box[made]
    classes.append(weakref.ref(made))
del made
for clear in typing._cleanups:
    clear()
gc.collect()
print(all(one() is None for one in classes))
"""


@pytest.mark.parametrize("code", [LET_GO, CACHED], ids=["a list", "a cache"])
def test_what_a_program_puts_into_the_start_and_takes_out_is_freed(
    artifacts_ready: Path, code: str
) -> None:
    """The start's own objects stay for the whole run. A list of them that the program changes and
    then drops, as `logging` drops a logger's list of handlers, does not keep the program's. Nor
    does a cache that the program clears."""
    assert python(code).stdout == b"True\n"


# A process that has run nothing else, since the pages that earlier runs wrote are copied ahead for
# later ones. It says how much of the memory that programs start from it has copies of its own of,
# as the program runs. That memory is a part of the compiled program's file, or of one in memory
# for a program compiled there.
A_SMALL_RUN = r"""
import re
from pathlib import Path
import wasiverse
from wasiverse.tools import tool

@tool
def own_kib() -> int:
    "How much memory is the run's own."
    kib, inside = 0, False
    for line in Path("/proc/self/smaps").read_text("utf-8").splitlines():
        if re.match(r"[0-9a-f]+-[0-9a-f]+ ", line):
            inside = " rw-p " in line and ("wasm-memory-image" in line or ".cwasm" in line)
        elif inside and line.startswith("Anonymous:"):
            kib += int(line.split()[1])
    return kib

code = "import host.tools; print(host.tools.own_kib())"
print(wasiverse.run("python", ["-c", code], tools=[own_kib]).stdout.decode())
"""


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux says which pages were copied")
def test_a_small_run_writes_few_of_the_pages_it_starts_from(artifacts_ready: Path) -> None:
    """Each page a run writes is copied for it first, which is most of what a short run costs."""
    out = run_child(A_SMALL_RUN, timeout=120)
    assert out.returncode == 0, out.stderr[-1500:]
    assert 100 < int(out.stdout) < 1_000
